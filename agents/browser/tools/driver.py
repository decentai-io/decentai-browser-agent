"""The hand and the eyes: Playwright driving Chromium.

One page at a time in one browser context, with tabs. ``snapshot``
gives the model the page as an outline of the whole document, in its
order: headings, words, and every control it could act on, each with a
number that stays the same for as long as the page does — so "clicked
[12] 'Add to basket'" still means that button three steps later. A
picture is taken only when one is asked for: the outline is what the
model reads. ``frame`` is the plain picture for the run's screen, and
``dispatch`` feeds what a member does on the screen to the page.

After an action the driver waits for what the action causes, not for a
fixed time: a new page to load when one is on its way, then the page to
stop changing (QUIET_JS), never longer than a short cap. A page whose
analytics never fall silent is not waited on for seconds.

Nothing here talks to the runtime; the tool does that.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from standard import Tunnel, TunnelRefused

from .inspector import Inspector
from .policy import AddressPolicy

#: The Chromium the package carries beside its code, at /app/chromium (publish/chromium.sh): its build, the libraries
#: the base lacks, and fonts. A start command sets no environment, so they are set here, before Chromium starts. Not
#: there in a checkout, where Playwright's own install serves.
CARRIED = Path(__file__).resolve().parents[3] / "chromium"
if CARRIED.is_dir():
    os.environ.update(PLAYWRIGHT_BROWSERS_PATH=str(CARRIED / "browsers"), LD_LIBRARY_PATH=str(CARRIED / "lib"),
                      FONTCONFIG_FILE=str(CARRIED / "fonts.conf"))

VIEWPORT = (1280, 800)
#: What is read of the page's words, and of one element.
TEXT_CHARS = 40000
READ_CHARS = 40000
#: The outline's limits: controls numbered, and characters in all. Past
#: either, the outline says how much more there is and how to read it.
CONTROLS_MAX = 400
OUTLINE_CHARS = 24000
#: Reads of a page before it is shown as unreadable: one being replaced
#: by the next (a redirect after a form) is waited for and read again.
READ_ATTEMPTS = 3
#: How long a page may keep changing after an action before it is read
#: anyway, and how long a new page may take to load, in milliseconds.
QUIET_MS = 700
LOAD_MS = 10000

#: The whole page as an outline, in document order. Each control keeps
#: its number (``data-dai-mark``) for as long as the document lives; a
#: new document numbers from 1 again. Returns the controls as data, the
#: outline as text, the visible frames (for a human check) and where the
#: page is scrolled.
OUTLINE_JS = Path(__file__).with_name("outline.js").read_text(encoding="utf-8")

#: Resolves once the page's content has not changed for 120 ms, or after
#: ``max`` milliseconds, whichever comes first: how long it took. Changes
#: to attributes alone are not waited on: an ad's animation or a
#: carousel's class turns over for ever and moves nothing a model reads.
QUIET_JS = r"""
(max) => new Promise((resolve) => {
  const start = performance.now();
  let last = start;
  const watch = new MutationObserver(() => { last = performance.now(); });
  watch.observe(document, {subtree: true, childList: true, characterData: true});
  const tick = () => {
    const now = performance.now();
    if (now - last >= 120 || now - start >= max) { watch.disconnect(); resolve(Math.round(now - start)); }
    else setTimeout(tick, 30);
  };
  setTimeout(tick, 40);
})
"""

#: A control's number, as an outline line begins with it.
LINE_MARK = re.compile(r"^\[\d+\] ")


@dataclass
class Snapshot:
    url: str
    title: str
    elements: List[Dict[str, Any]]
    #: the page as the model reads it: headings, words and numbered controls
    outline: str
    #: the page's plain words, for reading and verifying
    text: str
    frames: List[str]
    image: bytes
    width: int
    height: int
    scroll: Tuple[int, int, int] = (0, 0, 0)
    tabs: List[str] = field(default_factory=list)
    #: controls past CONTROLS_MAX, not numbered
    more: int = 0
    #: whether the outline stopped at OUTLINE_CHARS
    cut: bool = False

    @property
    def signature(self) -> str:
        """What 'the page did not change' is judged by: its address and
        its outline, with values. Not where it is scrolled: scrolling a
        page that holds no more is no change."""
        digest = hashlib.sha1()
        digest.update(self.url.encode("utf-8"))
        digest.update(self.outline.encode("utf-8"))
        return digest.hexdigest()

    def element(self, n: int) -> Optional[Dict[str, Any]]:
        return next((e for e in self.elements if int(e.get("n") or 0) == int(n)), None)

    def lines(self) -> List[str]:
        return [line for line in self.outline.splitlines() if line.strip()]


def changes(before: Optional[Snapshot], after: Snapshot) -> Dict[str, Any]:
    """What an action changed, as the next look sees it: a new address or
    title, a dialog that opened or closed, the lines that came and went.
    ``moved`` is false when nothing the outline holds changed."""
    if before is None:
        return {"moved": True, "said": ""}
    said: List[str] = []
    if after.url != before.url:
        said.append(f"the address is now {after.url[:200]}")
    elif after.title != before.title:
        said.append(f"the title is now {after.title[:100]!r}")
    if len(after.tabs) != len(before.tabs):
        said.append(f"{len(after.tabs)} tabs are open")
    was, now = before.lines(), after.lines()
    gone_set, came_set = set(was) - set(now), set(now) - set(was)
    came = [line for line in now if line in came_set]
    gone = [line for line in was if line in gone_set]
    if any(line.startswith("== dialog") for line in came):
        said.append("a dialog opened")
    if any(line.startswith("== dialog") for line in gone):
        said.append("a dialog closed")
    if after.url == before.url and (came or gone):
        shown = "; ".join(line[:90] for line in came[:4])
        said.append(f"{len(came)} lines came" + (f" ({shown}{'; …' if len(came) > 4 else ''})" if came else "")
                    + (f", {len(gone)} went" if gone else ""))
    if after.scroll[0] != before.scroll[0]:
        said.append(f"scrolled to {after.scroll[0]} of {after.scroll[1]}")
    moved = after.signature != before.signature or len(after.tabs) != len(before.tabs)
    return {"moved": moved, "said": "; ".join(said) if said else "no visible effect"}


class DriverError(Exception):
    pass


class Driver:
    """One browser, one context, the page in front."""

    #: The browser's own user agent, without the word that names a
    #: headless build: read once a process, from its version.
    _agent = ""

    def __init__(self, headless: bool = True):
        self.headless = headless
        self.policy = AddressPolicy()
        self._playwright = None
        self._browser = None
        self._context = None
        self.page = None
        self.downloads: List[Dict[str, Any]] = []
        self._tmp = tempfile.mkdtemp(prefix="dai-browser-")
        #: what the pages fetched and logged, and the ways to look
        #: beneath the picture
        self.inspector = Inspector(self)
        #: counts every tab that came, went or came to the front
        self._tabs_changed = 0
        #: keys a member pressed with others held: their own up is not sent
        self._combined: set = set()
        self._adopted: List[Any] = []
        #: counts the page in front going to a new document
        self._navigated = 0
        #: while set, what the page asks of the network waits (an
        #: extraction runs, which may read and never send)
        self.held: Optional[asyncio.Event] = None
        self.held_asks = 0

    # -- life --------------------------------------------------------------
    async def start(self, storage_state: Optional[Dict[str, Any]] = None) -> None:
        from playwright.async_api import async_playwright

        self._playwright = await async_playwright().start()
        try:
            # A sandbox's /dev/shm is small and Chromium fills it with
            # tabs' shared memory; told not to, it uses ordinary memory
            # instead. Chromium's own sandbox is off: the sandbox it runs
            # in refuses the namespaces it would make. The automation
            # flag is off: a browser that announces it is driven fails
            # every human check the person then solves by hand, however
            # right.
            args = ["--no-sandbox", "--disable-dev-shm-usage", "--disable-blink-features=AutomationControlled"]
            # In the sandbox, the browser's one way out is the sandbox's.
            way_out = self.policy.for_the_browser()
            through = {"proxy": way_out} if way_out else {}
            try:
                # Chromium's full build in its new headless mode: the one
                # whose client hints, mime types and permissions read as
                # an ordinary browser's. The headless shell Playwright
                # launches by default names itself HeadlessChrome in the
                # brands it sends with every request, and a site's human
                # check fails a person on that alone.
                self._browser = await self._playwright.chromium.launch(
                    headless=self.headless, channel="chromium", args=args, **through)
            except Exception:
                self._browser = await self._playwright.chromium.launch(
                    headless=self.headless, args=args, **through)
        except Exception as exc:
            raise DriverError(
                f"The browser could not start: {str(exc).splitlines()[0]}. The program carries "
                f"Chromium beside its code, under chromium/.")
        self._context = await self._browser.new_context(
            viewport={"width": VIEWPORT[0], "height": VIEWPORT[1]},
            storage_state=storage_state or None,
            accept_downloads=True,
            locale="en-US",
            user_agent=self._plain_user_agent(),
        )
        self._context.set_default_timeout(8000)
        await self._context.add_init_script(self.PLAIN_JS)
        await self._context.add_init_script(self.NO_AUTHENTICATOR_JS)
        await self._context.route("**/*", self._gate)
        self._context.on("page", self._adopt)
        self._adopt(await self._context.new_page())

    #: What a headless browser says about itself that an ordinary one
    #: does not, said the ordinary way. Not a disguise of who is acting
    #: — the person watches every step and approves what matters — but
    #: the difference between a human check that can be passed by a
    #: person and one that fails them on sight.
    PLAIN_JS = """
        Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
        Object.defineProperty(navigator, 'languages', { get: () => ['en-US', 'en'] });
        if (!window.chrome) { window.chrome = { runtime: {} }; }
        if (navigator.plugins && navigator.plugins.length === 0) {
            Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3] });
        }
    """

    #: This browser has no authenticator: no Windows Hello, no
    #: fingerprint, no security key — those are on the person's own
    #: device, and this browser runs on the runtime's host. Left alone,
    #: a passkey request here waits for a window that never opens, and
    #: the page waits with it, whoever drives: a run, or the person on
    #: the screen. So the browser says what is true — no platform
    #: authenticator — and a passkey request is refused at once, the
    #: way it is when a person presses Cancel; the site then offers its
    #: other ways to sign in. Password credentials are left as they are.
    NO_AUTHENTICATOR_JS = """
        (() => {
            if (!window.PublicKeyCredential || !navigator.credentials) return;
            const none = () => Promise.resolve(false);
            try { PublicKeyCredential.isUserVerifyingPlatformAuthenticatorAvailable = none; } catch (e) {}
            try { PublicKeyCredential.isConditionalMediationAvailable = none; } catch (e) {}
            const refuse = (real) => function (options) {
                if (options && options.publicKey) {
                    return Promise.reject(new DOMException(
                        'The operation either timed out or was not allowed.', 'NotAllowedError'));
                }
                return real.apply(this, arguments);
            };
            try {
                const credentials = Object.getPrototypeOf(navigator.credentials);
                credentials.get = refuse(credentials.get);
                credentials.create = refuse(credentials.create);
            } catch (e) {}
        })();
    """

    def _plain_user_agent(self) -> str:
        """What this Chromium says when it has a window, from its
        version: a desktop Chrome on Linux. No page is opened to ask
        it, which once cost a browser context at every start."""
        if not Driver._agent:
            try:
                version = str(self._browser.version).split()[0]
            except Exception:
                return ""
            Driver._agent = (f"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
                             f"Chrome/{version} Safari/537.36")
        return Driver._agent

    async def _gate(self, route, request) -> None:
        why = self.policy.refusal(request.url)
        if why:
            self.inspector.refused(request, why)
            await route.abort("blockedbyclient")
            return
        held = self.held
        if held is not None and not held.is_set():
            # An extraction is reading the page: what the page asks of
            # the network waits until it is done, so nothing it read
            # can leave while it reads.
            self.held_asks += 1
            try:
                await asyncio.wait_for(held.wait(), 25)
            except asyncio.TimeoutError:
                pass
        try:
            await route.continue_()
        except Exception:
            pass

    def _on_download(self, download) -> None:
        self.downloads.append({"download": download, "filename": download.suggested_filename})

    def _adopt(self, page) -> None:
        """A page that opened — the first, one the agent asked for, or
        one a site opened in a new tab or window — comes to the front,
        as it does in a browser a person holds: what a click opened is
        what they see next. When it closes, the one before it returns."""
        self.page = page
        self._tabs_changed += 1
        if page in self._adopted:
            return
        self._adopted.append(page)
        page.on("download", self._on_download)
        page.on("close", self._left)
        page.on("framenavigated", lambda frame, page=page: self._went(page, frame))
        self.inspector.watch(page)

    def _went(self, page, frame) -> None:
        try:
            if frame is page.main_frame:
                self._navigated += 1
        except Exception:
            pass

    def _left(self, page) -> None:
        if page in self._adopted:
            self._adopted.remove(page)
        self.inspector.forget(page)
        self._tabs_changed += 1
        if self.page is page:
            still = [p for p in (self._context.pages if self._context else []) if p is not page]
            self.page = still[-1] if still else None

    async def stop(self) -> None:
        for closer in (self._context, self._browser):
            try:
                if closer is not None:
                    await closer.close()
            except Exception:
                pass
        try:
            if self._playwright is not None:
                await self._playwright.stop()
        except Exception:
            pass
        self._playwright = self._browser = self._context = self.page = None

    async def storage_state(self) -> Dict[str, Any]:
        return await self._context.storage_state() if self._context else {}

    # -- waiting -------------------------------------------------------------
    async def quiet(self, most_ms: int = QUIET_MS) -> None:
        """Until the page in front stops changing, or ``most_ms``."""
        try:
            await asyncio.wait_for(self.page.evaluate(QUIET_JS, int(most_ms)), most_ms / 1000 + 2)
        except Exception:
            pass

    async def settle(self, seconds: float = 2.0) -> None:
        """A page that is loading, loaded; then quiet."""
        try:
            await self.page.wait_for_load_state("domcontentloaded", timeout=LOAD_MS)
        except Exception:
            pass
        await self.quiet(int(seconds * 1000))

    async def _after(self, navigated: int, tabs: int, most_ms: int = QUIET_MS) -> None:
        """After an action: a page it opened, in this tab or a new one,
        loaded; then the page in front quiet. A click that goes
        somewhere starts its navigation a moment after it lands, so the
        first quiet is short and the navigation is looked for again."""
        await self.quiet(150)
        if self._navigated != navigated or self._tabs_changed != tabs:
            try:
                await self.page.wait_for_load_state("domcontentloaded", timeout=LOAD_MS)
            except Exception:
                pass
            # A new page draws itself after it loads: given a little longer.
            most_ms = max(most_ms, 1200)
        await self.quiet(most_ms)

    def _marks(self) -> Tuple[int, int]:
        return self._navigated, self._tabs_changed

    # -- eyes --------------------------------------------------------------
    async def snapshot(self, look: bool = False) -> Snapshot:
        """The page as the model reads it: its outline, its controls and,
        when ``look``, a picture."""
        page = self.page
        found = None
        for attempt in range(READ_ATTEMPTS):
            try:
                found = await page.evaluate(OUTLINE_JS, {"controls": CONTROLS_MAX, "chars": OUTLINE_CHARS})
                break
            except Exception as exc:
                # A form sent a moment ago may still be on its way to
                # the next page — a redirect after a sign-in, say — and
                # a page being replaced cannot be read. Wait for the new
                # one and look again, rather than show the model nothing.
                if attempt + 1 < READ_ATTEMPTS:
                    await self.settle(1.0)
                    continue
                found = {"elements": [], "outline": f"(the page could not be read: {self._short(exc)})",
                         "frames": [], "scroll": [0, 0, VIEWPORT[1]]}
        image = b""
        if look:
            try:
                image = await page.screenshot(type="jpeg", quality=55)
            except Exception:
                image = b""
        tabs = []
        for other in (self._context.pages if self._context else []):
            try:
                tabs.append(f"{'* ' if other is page else ''}{await other.title() or other.url}")
            except Exception:
                pass
        outline = str(found.get("outline") or "")
        return Snapshot(
            url=page.url, title=await self._title(),
            elements=list(found.get("elements") or []),
            outline=outline, text=LINE_MARK.sub("", outline),
            frames=list(found.get("frames") or []),
            image=image, width=VIEWPORT[0], height=VIEWPORT[1],
            scroll=tuple(found.get("scroll") or (0, 0, VIEWPORT[1])),
            tabs=tabs, more=int(found.get("more") or 0), cut=bool(found.get("cut")),
        )

    async def picture(self) -> bytes:
        """The page in front as the model sees it in a picture."""
        try:
            return await self.page.screenshot(type="jpeg", quality=55)
        except Exception:
            return b""

    #: What the screen takes for one picture (1 MiB), and the qualities
    #: tried to fit a picture-heavy page under it. A picture over the cap
    #: is not shown, and the person would then watch nothing at all.
    FRAME_MAX_BYTES = 1024 * 1024
    FRAME_QUALITIES = (50, 35, 25, 15)
    #: While the person drives, a lighter picture: capture and transfer
    #: are what stand between their hand and what they see.
    FAST_QUALITIES = (30, 20, 12)

    async def frame(self, fast: bool = False) -> bytes:
        """The plain picture, for the screen, small enough to send."""
        image = b""
        for quality in (self.FAST_QUALITIES if fast else self.FRAME_QUALITIES):
            try:
                image = await self.page.screenshot(type="jpeg", quality=quality)
            except Exception:
                return b""
            if len(image) <= self.FRAME_MAX_BYTES:
                return image
        return image if len(image) <= self.FRAME_MAX_BYTES else b""

    async def _title(self) -> str:
        try:
            return await self.page.title()
        except Exception:
            return ""

    async def read(self, n: int = 0) -> str:
        """One element's words in full, or the page's."""
        if n:
            try:
                return str(await self._locator(n).inner_text(timeout=3000))[:READ_CHARS]
            except Exception as exc:
                raise DriverError(f"element {n} could not be read: {self._short(exc)}")
        try:
            return str(await self.page.evaluate("() => document.body ? document.body.innerText : ''"))[:READ_CHARS]
        except Exception as exc:
            raise DriverError(f"the page could not be read: {self._short(exc)}")

    # -- hand --------------------------------------------------------------
    def _locator(self, n: int):
        return self.page.locator(f'[data-dai-mark="{int(n)}"]').first

    #: Where a browser opened for a person starts, in place of a blank page: one box for an address or a search,
    #: as a browser's own start page has, since a page shown as a picture has no address bar. It is the blank
    #: page with content on it: its address stays about:blank, so nothing that reads where the browser is sees a
    #: new place. Large, because the picture is often seen small, on a phone. What is typed with a scheme or as
    #: a host name is opened as an address; anything else is searched for.
    HOME_HTML = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Browser</title>
<style>
html, body { height: 100%; margin: 0; }
body { display: flex; align-items: center; justify-content: center; background: #f3f5f7; color: #1b1f24;
       font: 22px system-ui, -apple-system, "Segoe UI", Roboto, Arial, sans-serif; }
form { width: min(880px, 86vw); text-align: center; }
h1 { font-size: 40px; font-weight: 600; margin: 0 0 26px; }
input { width: 100%; box-sizing: border-box; font: inherit; font-size: 30px; padding: 22px 30px;
        border: 2px solid #c3c8d0; border-radius: 999px; outline: none; background: #fff; color: inherit; }
input:focus { border-color: #2f9e6e; box-shadow: 0 0 0 5px rgba(47, 158, 110, .18); }
p { color: #5b6470; margin: 20px 0 0; }
</style></head>
<body><form id="go">
<h1>Where to?</h1>
<input id="where" type="text" inputmode="url" autocomplete="off" autocapitalize="off" spellcheck="false" autofocus
       aria-label="An address, or what to search for" placeholder="An address, or what to search for">
<p>Type an address or a search, then press Enter.</p>
</form>
<script>
document.getElementById('go').addEventListener('submit', function (event) {
  event.preventDefault();
  var said = document.getElementById('where').value.trim();
  if (!said) return;
  var address = /^[a-z][a-z0-9+.-]*:\/\//i.test(said) ? said
    : (/^[^\s\/]+\.[^\s]+$/.test(said) || /^localhost(:\d+)?(\/.*)?$/i.test(said)) ? 'https://' + said
    : 'https://duckduckgo.com/?q=' + encodeURIComponent(said);
  location.href = address;
});
</script></body></html>"""

    async def home(self) -> None:
        """The start page, where the browser's page is blank: a browser shown to a person who was nowhere yet
        gives them somewhere to type where to go."""
        if self.page is None or self.page.url not in ("", "about:blank"):
            return
        await self.page.set_content(self.HOME_HTML, wait_until="domcontentloaded")
        try:
            await self.page.focus("#where")
        except Exception:
            pass

    async def goto(self, url: str) -> None:
        why = self.policy.refusal(url)
        if why:
            raise DriverError(f"{url} cannot be visited: {why}.")
        try:
            answer = await self.page.goto(url, wait_until="domcontentloaded", timeout=20000)
        except Exception as exc:
            # A refused tunnel, or a refusal with nothing in it to show.
            refused = await self._refused_by_the_way_out(url) if any(
                failure in str(exc) for failure in self.REFUSED_FAILURES) else ""
            raise DriverError(f"{url} cannot be visited: {refused}." if refused
                              else f"{url} did not load: {self._short(exc)}")
        refused = await self._refused_by_the_way_out(answer.url) if answer is not None \
            and answer.status in (400, 403, 502) else ""
        if refused:
            raise DriverError(f"{url} cannot be visited: {refused}.")
        await self.quiet(1500)

    #: How Chromium says a page failed that the way out may have refused.
    REFUSED_FAILURES = ("ERR_TUNNEL_CONNECTION_FAILED", "ERR_HTTP_RESPONSE_CODE_FAILURE")

    async def _refused_by_the_way_out(self, url: str) -> str:
        """Why the sandbox's way out refuses this address, or '': asked
        with a tunnel to it, whose refusal is always the way out's own
        answer and never a site's — a page that failed, or came back
        forbidden, may have been either."""
        if not self.policy.proxy:
            return ""
        parts = urlsplit(url)
        try:
            link = await asyncio.to_thread(Tunnel.open, parts.hostname or "",
                                           parts.port or (443 if parts.scheme == "https" else 80), 15)
        except TunnelRefused as refused:
            return self._reason(refused.reason) or "the way out refused it"
        except OSError:
            return ""
        link.close()
        return ""

    @staticmethod
    def _reason(said: str) -> str:
        """A refusal's words: a network proxy answers with its error and
        its detail as JSON, an older way out with a line of words."""
        said = str(said or "").strip()
        if said.startswith("{"):
            try:
                found = json.loads(said)
                said = str(found.get("detail") or found.get("error") or "") if isinstance(found, dict) else said
            except ValueError:
                pass
        return said.strip().rstrip(".")

    async def back(self) -> None:
        try:
            await self.page.go_back(wait_until="domcontentloaded", timeout=10000)
        except Exception as exc:
            raise DriverError(f"could not go back: {self._short(exc)}")
        await self.quiet()

    async def click(self, n: int) -> None:
        target = self._locator(n)
        marks = self._marks()
        try:
            await target.scroll_into_view_if_needed(timeout=3000)
            await target.click(timeout=5000)
        except Exception as exc:
            raise DriverError(f"element {n} could not be clicked: {self._short(exc)}")
        await self._after(*marks)

    #: Fields where a page listens to each key (suggestions as one
    #: types): typed key by key. Every other field is filled at once.
    KEYED = ("combobox", "searchbox")

    async def type(self, n: int, text: str, submit: bool = False, keyed: bool = False) -> None:
        target = self._locator(n)
        marks = self._marks()
        try:
            await target.scroll_into_view_if_needed(timeout=3000)
            if keyed:
                await target.click(timeout=5000)
                await target.fill("", timeout=3000)
                await target.press_sequentially(str(text), delay=8, timeout=30000)
            else:
                await target.fill(str(text), timeout=5000)
            if submit:
                await target.press("Enter")
        except Exception as exc:
            raise DriverError(f"could not type into element {n}: {self._short(exc)}")
        await self._after(*marks, most_ms=800 if not submit else QUIET_MS)

    async def fill(self, n: int, text: str) -> None:
        """Set a field's value at once — for a login, where pacing buys nothing."""
        target = self._locator(n)
        try:
            await target.fill(str(text), timeout=5000)
        except Exception as exc:
            raise DriverError(f"could not fill element {n}: {self._short(exc)}")

    async def select(self, n: int, option: str) -> None:
        target = self._locator(n)
        marks = self._marks()
        try:
            try:
                await target.select_option(label=str(option), timeout=5000)
            except Exception:
                await target.select_option(value=str(option), timeout=5000)
        except Exception as exc:
            raise DriverError(f"could not choose {option!r} in element {n}: {self._short(exc)}")
        await self._after(*marks)

    async def press(self, key: str) -> None:
        marks = self._marks()
        try:
            await self.page.keyboard.press(str(key))
        except Exception as exc:
            raise DriverError(f"could not press {key!r}: {self._short(exc)}")
        await self._after(*marks)

    async def scroll(self, direction: str = "down", amount: int = 700) -> None:
        delta = int(amount) if direction == "down" else -int(amount)
        try:
            await self.page.mouse.wheel(0, delta)
        except Exception as exc:
            raise DriverError(f"could not scroll: {self._short(exc)}")
        # What a page loads as it is scrolled to (more results) comes
        # within the quiet.
        await self.quiet(700)

    async def hover(self, n: int) -> None:
        try:
            await self._locator(n).hover(timeout=5000)
        except Exception as exc:
            raise DriverError(f"element {n} could not be hovered: {self._short(exc)}")
        await self.quiet(600)

    # -- tabs --------------------------------------------------------------
    async def tab(self, action: str, index: Optional[int] = None, url: str = "") -> None:
        pages = self._context.pages
        if action == "new":
            self._adopt(await self._context.new_page())
            if url:
                await self.goto(url)
        elif action == "switch":
            if index is None or not 1 <= int(index) <= len(pages):
                raise DriverError(f"no tab {index}; there are {len(pages)}")
            self.page = pages[int(index) - 1]
            await self.page.bring_to_front()
        elif action == "close":
            if len(pages) <= 1:
                raise DriverError("the last tab stays open")
            if index is not None and not 1 <= int(index) <= len(pages):
                raise DriverError(f"no tab {index}; there are {len(pages)}")
            closing = self.page if index is None else pages[int(index) - 1]
            front = self.page
            await closing.close()
            if closing is not front:
                self.page = front
        else:
            raise DriverError(f"unknown tab action {action!r}")
        self._tabs_changed += 1
        await self.quiet(600)

    # -- files -------------------------------------------------------------
    async def download(self, n: int) -> Tuple[str, bytes]:
        """Click and keep what comes down."""
        try:
            async with self.page.expect_download(timeout=30000) as waiting:
                await self._locator(n).click(timeout=5000)
            download = await waiting.value
            path = os.path.join(self._tmp, download.suggested_filename or "download")
            await download.save_as(path)
            with open(path, "rb") as handle:
                return download.suggested_filename or "download", handle.read()
        except Exception as exc:
            raise DriverError(f"nothing was downloaded from element {n}: {self._short(exc)}")

    async def upload(self, n: int, filename: str, content: bytes) -> None:
        path = os.path.join(self._tmp, os.path.basename(filename) or "upload")
        with open(path, "wb") as handle:
            handle.write(content)
        try:
            await self._locator(n).set_input_files(path, timeout=5000)
        except Exception as exc:
            raise DriverError(f"element {n} does not take a file: {self._short(exc)}")
        await self.quiet(800)

    # -- the person's hand -------------------------------------------------
    #: What the page says about an element: enough to name it in a
    #: note ("clicked 'Sign in'"), never what was typed into it.
    DESCRIBE_JS = """(point) => {
        const el = point ? document.elementFromPoint(point.x, point.y) : document.activeElement;
        if (!el || el === document.body) return null;
        const it = el.closest('a, button, input, select, textarea, [role=button], [role=link], label') || el;
        const label = (it.labels && it.labels[0] && it.labels[0].innerText)
            || it.getAttribute('aria-label') || it.getAttribute('placeholder')
            || it.getAttribute('name') || it.getAttribute('title') || '';
        const words = (it.tagName === 'INPUT' || it.tagName === 'TEXTAREA' || it.tagName === 'SELECT')
            ? label : (it.innerText || it.value || label || '');
        return {tag: it.tagName.toLowerCase(), type: (it.getAttribute('type') || '').toLowerCase(),
                words: String(words).trim().replace(/\\s+/g, ' ').slice(0, 60)};
    }"""

    async def describe(self, x: Optional[float] = None, y: Optional[float] = None) -> str:
        """The element under a point, or the focused one, in words."""
        try:
            found = await self.page.evaluate(
                self.DESCRIBE_JS, {"x": x, "y": y} if x is not None else None)
        except Exception:
            return ""
        if not found:
            return ""
        words = found.get("words") or ""
        tag = found.get("tag") or ""
        kind = {"a": "link", "button": "button", "input": found.get("type") or "field",
                "textarea": "field", "select": "choice"}.get(tag, tag)
        return f"'{words}' ({kind})" if words else f"a {kind}"

    #: The keys a member holds with another, as Playwright names them.
    MODIFIERS = {"shift": "Shift", "control": "Control", "alt": "Alt", "meta": "Meta"}

    async def dispatch(self, events: List[Dict[str, Any]]) -> List[str]:
        """What a member did on the screen, done to the page as it came
        (docs/7-runtime/10-what-a-run-asks-for.md: a pointer, keys, text)
        — and said back in words, so a run can learn from it and the
        site's notes can keep it. Never what they typed: a field is
        named, a password is "the password", the characters are
        nobody's. ``x`` and ``y`` are pixels of the picture, which is
        the page's viewport."""
        page = self.page
        trail: List[str] = []
        before = page.url if page is not None else ""
        typing_into = ""
        for event in events:
            kind, action = event.get("type"), event.get("action")
            # The page in front now: a click a moment ago may have
            # opened another.
            page = self.page
            if page is None:
                break
            try:
                if kind == "pointer":
                    x, y = float(event.get("x") or 0), float(event.get("y") or 0)
                    button = str(event.get("button") or "left")
                    if action == "move":
                        await page.mouse.move(x, y)
                    elif action == "down":
                        await page.mouse.move(x, y)
                        target = await self.describe(x, y)
                        await page.mouse.down(button=button)
                        if target:
                            trail.append(f"clicked {target}")
                            typing_into = ""
                    elif action == "up":
                        await page.mouse.move(x, y)
                        await page.mouse.up(button=button)
                    elif action == "wheel":
                        await page.mouse.move(x, y)
                        await page.mouse.wheel(float(event.get("delta_x") or 0), float(event.get("delta_y") or 0))
                elif kind == "text":
                    # Typing and pasting come whole, as text.
                    text = str(event.get("text") or "")
                    if not text:
                        continue
                    await page.keyboard.insert_text(text)
                    if not typing_into:
                        # Named once per burst of typing: asking the page
                        # at every piece would slow the person's hand.
                        typing_into = await self.describe() or "a field"
                        trail.append("entered the password" if "(password)" in typing_into
                                     else f"typed into {typing_into}")
                elif kind == "key":
                    key = self._key(str(event.get("key") or ""))
                    if not key:
                        continue
                    held = [self.MODIFIERS[m] for m in event.get("modifiers") or [] if m in self.MODIFIERS]
                    if action == "down" and held:
                        # A key with others held is pressed at once, as
                        # one: a member may let go of them in any order.
                        await page.keyboard.press("+".join([*held, key]))
                        self._combined.add(key)
                    elif action == "down":
                        await page.keyboard.down(key)
                        if key == "Enter":
                            trail.append("pressed Enter")
                    elif action == "up":
                        if key in self._combined:
                            self._combined.discard(key)
                        else:
                            await page.keyboard.up(key)
                    if action == "down" and key in ("Tab", "Enter"):
                        typing_into = ""
            except Exception:
                continue
        after = page.url if page is not None else ""
        if after and after != before:
            trail.append(f"the page became {after}")
        return trail

    @staticmethod
    def _key(key: str) -> str:
        return {" ": "Space", "Esc": "Escape"}.get(key, key)

    @staticmethod
    def _short(exc: Exception) -> str:
        return str(exc).splitlines()[0][:200] if str(exc) else exc.__class__.__name__
