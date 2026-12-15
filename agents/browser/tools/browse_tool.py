"""The run: look, decide a few actions, act, see what changed, look
again — with questions to the person at the moments that are theirs, the
browser on the run's screen throughout, and what was learned kept for
next time.

One model call gives up to six actions. They run in order, and the run
goes back to the model as soon as one of them needs its eyes: it
failed, it changed nothing, it opened another page or a dialog, or it
read something the model must see. Every result says what the action
changed, measured on the page's outline before and after.

An action that changed nothing is not done again on the same page: a
second try is refused and the model is told. Three actions in a row
that changed nothing (refused or not), or a run going in circles, get
one call at the session's own effort to find another way; when that
too comes to nothing, the person is offered the browser, once for a
page, before the run gives up.

The screen (decentai docs/7-runtime/10-what-a-run-asks-for.md, "The
screen") is the browser's picture: what a member does on it is done to
the page as it arrives, and a new picture follows. A member who acts on
it while a run works pauses the run for as long as their hand is on it:
nothing is asked of them, and the run goes on by itself when they stop.
The screen is the run's, not a call's: a browser once used or asked for
stays shown after the call ends, by the run itself, until a member asks
to hide or close it or nobody has used it for a long while. Only a
hand-over, when a page wants a person, is the screen and a question
together, and even that goes on by itself once they have done it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from standard import ResourceDenied, ToolBase

from . import guards
from .brain import Brain
from .driver import VIEWPORT, Driver, DriverError, Snapshot, changes
from .inspector import InspectError
from .judge import Judge
from .memory import SiteNotes, cut
from .policy import domain_of

#: A picture this often while the person's hand is off the browser
#: they were handed.
HANDOFF_FRAME_SECONDS = 0.35
#: While the person drives, pictures on their own clock, this often:
#: their hand is never made to wait for a picture.
HANDOFF_FRAME_MIN_SECONDS = 0.1
#: How long after the person last acted they count as driving: lighter
#: pictures, and more of them.
HAND_RECENT_SECONDS = 2.0
#: While a run works, a picture at least this often, between the ones
#: taken after each action.
RUN_FRAME_SECONDS = 1.0
#: How long the input loop waits for the person's next action before
#: looking again at whether it should end.
INPUT_WAIT_SECONDS = 0.05
#: What the notes of one site may hold (a record's field holds a little
#: more).
NOTES_CHARS = 8000
#: What is kept of one stretch of the person's own doing, on the notes,
#: and how much of it the mind is told at once.
TRAIL_NOTE_MAX = 400
TRAIL_SHOWN = 12
#: What a member answers when they have done what the browser needed.
DONE, STOP = "Done", "Stop"


class Pictures:
    """The run's one screen, which whatever holds the browser shows: a
    run, a watch, or both at once. A picture is sent once the one before
    was passed on; one asked for meanwhile is taken fresh when that is
    done, so the screen never shows an old one. The screen closes when
    the last call that shows it is done."""

    def __init__(self):
        self.sending = False
        self.wanted = False
        #: what shows the screen now: calls, and the showing between them
        self.users = 0
        #: the picture on the screen, by its digest, and when it was sent
        self.last = b""
        self.sent_at = 0.0

    async def show(self, call, driver, fast: bool = False) -> None:
        if self.sending:
            self.wanted = True
            return
        self.sending = True
        try:
            while True:
                self.wanted = False
                if driver.page is None:
                    return
                image = await driver.frame(fast=fast)
                if self.users == 0:
                    # Nothing shows the screen any more: a picture taken meanwhile would open it again.
                    return
                if image and driver.page is not None:
                    # The picture already on the screen is not sent again: a page that stands still costs
                    # nothing. One is sent all the same every PICTURE_AGAIN_SECONDS, which also tells the
                    # runtime that the run is there.
                    mark, now = hashlib.blake2b(image, digest_size=16).digest(), time.monotonic()
                    if mark != self.last or now - self.sent_at > PICTURE_AGAIN_SECONDS or not call.screen.open:
                        size = driver.page.viewport_size
                        width, height = (size["width"], size["height"]) if size else VIEWPORT
                        # Marked before it is sent: a picture that was refused (the session is stopped) is
                        # tried again when the page changes, or with the next one that is sent again.
                        self.last, self.sent_at = mark, now
                        await call.screen.show(image, width, height)
                        if self.users == 0:
                            # The screen was closed while this picture was on its way: it stays closed.
                            self.last = b""
                            await call.screen.close()
                            return
                if not self.wanted:
                    return
        finally:
            self.sending = False

    async def soon(self, call, driver, fast: bool = False) -> None:
        """A picture now, beside whatever else goes on: after what a
        member did, they see what came of it without waiting."""
        try:
            await self.show(call, driver, fast=fast)
        except Exception:
            pass

    def join(self) -> None:
        self.users += 1

    async def leave(self, call) -> None:
        self.users = max(0, self.users - 1)
        if self.users == 0:
            self.last = b""
            try:
                await call.screen.close()
            except Exception:
                pass


PICTURES = Pictures()


async def drive(call, driver, until, idle_interval: float = HANDOFF_FRAME_SECONDS, may_drive=None,
                hand: Optional[List[float]] = None):
    """The person's hand on a browser: what they do on the screen goes
    to the page the moment it arrives, and pictures flow on their own
    clock beside it — one every HANDOFF_FRAME_MIN_SECONDS while they
    act, lighter ones, and one every ``idle_interval`` otherwise. Ends
    when ``until()`` says why. ``may_drive()`` false means a run holds
    the browser now: what the person does is left for the run, which
    pauses for them. ``hand``, when given, holds the moment they last
    acted, for ``until`` to read. Returns (why, what they did in words)."""
    trail: List[str] = []
    stop = asyncio.Event()
    acted = hand if hand is not None else [0.0]

    async def frames() -> None:
        while not stop.is_set():
            started = time.monotonic()
            fast = started - acted[0] < HAND_RECENT_SECONDS
            if may_drive is None or may_drive():
                await PICTURES.soon(call, driver, fast=fast)
            interval = HANDOFF_FRAME_MIN_SECONDS if fast else idle_interval
            await asyncio.sleep(max(0.0, interval - (time.monotonic() - started)))

    pictures = asyncio.get_running_loop().create_task(frames())
    try:
        while True:
            if may_drive is not None and not may_drive():
                why = until()
                if why:
                    return why, trail
                await asyncio.sleep(INPUT_WAIT_SECONDS * 4)
                continue
            # What is already waiting is the person's, and reaches the
            # page before it is asked whether the drive should end.
            events = call.screen.inputs()
            if not events:
                why = until()
                if why:
                    return why, trail
                events = await call.screen.wait_input(INPUT_WAIT_SECONDS)
            if events:
                # Taken here: a run that starts later is not paused for it.
                call.screen.took()
                if any(e.get("type") != "pointer" or e.get("action") != "move" for e in events):
                    # Their hand is on the browser: what the page fetches
                    # now may be their sign-in, and is never opened.
                    driver.inspector.guarded = True
                    acted[0] = time.monotonic()
                try:
                    trail += await driver.dispatch(events)
                except Exception:
                    pass
                asyncio.get_running_loop().create_task(PICTURES.soon(call, driver, fast=True))
    finally:
        stop.set()
        pictures.cancel()


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


#: A browser that is shown and that nobody uses, no run and no hand, is hidden and closed after this long.
SHOWN_IDLE_SECONDS = int(os.environ.get("DECENTAI_BROWSER_SHOWN_SECONDS") or 1800)
#: While the person only watches, a picture this often at most; acting on the screen makes pictures follow
#: their hand (HANDOFF_FRAME_MIN_SECONDS).
WATCH_IDLE_FRAME_SECONDS = 1.0
#: The picture on the screen is sent again after this long though nothing changed.
PICTURE_AGAIN_SECONDS = 20.0
#: What a person did on a shown browser is noted, and a sign-in of theirs kept, once their hand has been still
#: this long.
PERSON_STILL_SECONDS = 5.0
#: A person who took the browser while a run works has let it go when their hand has been still this long:
#: nothing is asked of them, and the run goes on from the page as they left it.
HAND_BACK_SECONDS = 4.0
#: A person handed the browser for what only they can do: once they have acted and been still this long, the
#: run looks again by itself. Their Done is only a shorter way.
HANDOFF_STILL_SECONDS = 6.0


class Shown:
    """The browser on the run's screen between calls. The screen is the run's, not a call's: a browser that a run
    used, or that was asked for, stays shown after the call ends, pictures flow, and a member's hand reaches the
    page, with nothing asked of anyone. It ends when it is told to hide, when the browser closes, or when nobody
    has used the browser for SHOWN_IDLE_SECONDS."""

    def __init__(self):
        self.task: Optional[asyncio.Task] = None
        self.hide: Optional[asyncio.Event] = None
        self.kept: Optional["Kept"] = None

    def on(self, kept: Optional["Kept"] = None) -> bool:
        """Whether a browser is shown: this one, when one is named."""
        return self.task is not None and not self.task.done() and (kept is None or self.kept is kept)

    def start(self, tool, call, kept: "Kept") -> bool:
        """Shows this browser from now on: whether it was not shown already."""
        if self.on(kept):
            return False
        if self.on():
            self.hide.set()
        self.hide, self.kept = asyncio.Event(), kept
        # Counted now, not when the task first runs: the screen never closes in between.
        PICTURES.join()
        self.task = asyncio.get_running_loop().create_task(tool.shown(call, kept, self.hide))
        return True

    def over(self, hide: asyncio.Event) -> None:
        if self.hide is hide:
            self.task = self.hide = self.kept = None

    async def end(self) -> bool:
        """Ends the showing, and waits until what a member did on it is noted: whether a browser was shown."""
        if not self.on():
            return False
        task = self.task
        self.hide.set()
        await asyncio.wait([task], timeout=15)
        return True


SHOWN = Shown()


#: A session's browser nobody has used for this long is closed: Chromium
#: is most of a run's memory. Where it was and what the last run did are
#: kept while the run lives, and its sign-ins are on the site's session
#: record, so the next run opens a browser there. Meanwhile the run asks
#: its runtime to wait for it, so a follow-up finds the browser open.
IDLE_CLOSE_SECONDS = int(os.environ.get("DECENTAI_BROWSER_IDLE_SECONDS") or 180)


class Kept:
    """The session's browser, kept open between its runs: the next run
    finds the page the last one left, and is told what that run did.
    One at a time — a second run waits its turn on the lock."""

    def __init__(self, driver: Driver):
        self.driver = driver
        self.lock = asyncio.Lock()
        #: what the last run in this browser did, for the next one
        self.last = ""
        #: the browser's own idle clock, while no call uses it
        self.closing: Optional[asyncio.Task] = None


class Browser:
    """The one browser of this run. A run serves one session, so nothing
    here is ever handed across sessions; it goes when the run does.
    Where it was is kept as long as the run lives, so the next call
    without an address starts there after it closed."""

    def __init__(self):
        self.kept: Optional[Kept] = None
        self.was = ""
        #: what the last run did, kept when its browser is closed for want of use
        self.last = ""

    def get(self) -> Optional[Kept]:
        if self.kept is not None and self.kept.driver.page is None:
            self.kept = None
        if self.kept is not None and self.kept.closing is not None:
            self.kept.closing.cancel()
            self.kept.closing = None
        return self.kept

    async def idle(self, call) -> None:
        """No call uses the browser now: it is closed after
        IDLE_CLOSE_SECONDS unless one does meanwhile, and the runtime is
        asked to wait for the run as long, so the browser is there for a
        follow-up."""
        kept = self.kept
        if kept is None or IDLE_CLOSE_SECONDS <= 0:
            return
        if SHOWN.on(kept):
            # A shown browser has its own, longer clock.
            return
        if kept.closing is not None:
            kept.closing.cancel()
        program = call.program

        async def close() -> None:
            await asyncio.sleep(IDLE_CLOSE_SECONDS)
            if self.kept is not kept or kept.lock.locked():
                return
            if kept.driver.page is not None:
                self.remember(kept.driver.page.url)
            self.last, self.kept = kept.last, None
            await kept.driver.stop()
            try:
                await program.ask("wait", {"seconds": 0})
            except Exception:
                pass

        kept.closing = asyncio.get_running_loop().create_task(close())
        try:
            await call.asked("wait", {"seconds": int(IDLE_CLOSE_SECONDS) + 30})
        except Exception:
            pass

    def keep(self, driver: Driver) -> Kept:
        if self.kept is None or self.kept.driver is not driver:
            self.kept = Kept(driver)
        return self.kept

    def remember(self, url: str) -> None:
        if str(url or "").startswith(("http://", "https://")):
            self.was = str(url)

    async def drop(self) -> None:
        kept, self.kept = self.kept, None
        if kept is not None:
            await kept.driver.stop()


BROWSER = Browser()


class BrowseTool(ToolBase):
    id = "browse"

    #: Actions in a row that changed nothing — done or refused — before
    #: the model is asked, at the session's effort, for another way.
    IDLE_AFTER = 3
    #: Those calls for another way, before the person is offered the
    #: browser (once for a page) or the run ends.
    AGAIN_MOST = 1
    #: This many answers in a row that could not be read as actions end
    #: the run: the model is told each time what was wrong, and a model
    #: that cannot answer three times will not on the tenth.
    UNREADABLE_STOP = 3
    #: Answers in a row the model refused to give (its provider's
    #: filter): the same page will be refused again, so two end the run,
    #: said as that.
    REFUSED_STOP = 2
    #: Actions meant to change the page: what they changed is measured.
    MOVING = frozenset(("click", "type", "select", "press", "scroll", "goto", "back",
                        "tab", "hover", "login", "code", "download", "upload", "handoff"))
    #: Actions whose result the model must read before it does more:
    #: the rest of their answer's actions are not run.
    READING = frozenset(("read", "recall", "source", "network", "response", "console", "request",
                         "extract", "script", "ask", "look", "invalid", "login", "code", "handoff"))

    # -- browse_screenshot ---------------------------------------------------
    async def screenshot(self, call):
        url = str(call.inputs["url"]).strip()
        driver = Driver(headless=self._headless())
        try:
            await call.progress("Starting the browser")
            await driver.start()
            await call.progress(f"Opening {url}")
            await driver.goto(url)
            snapshot = await driver.snapshot(look=True)
            await call.progress("Saving the screenshot")
            saved = self._save_image(call, snapshot, "screenshot")
            await call.progress("Closing the browser")
            return {"file_ref": saved, "title": snapshot.title,
                    "final_url": snapshot.url}, "success"
        except DriverError as exc:
            return {"error": str(exc), "kind": "browser"}, "error"
        finally:
            await driver.stop()

    # -- browse_run ------------------------------------------------------------
    async def run(self, call):
        goal = str(call.inputs["goal"]).strip()
        start_url = str(call.inputs.get("start_url") or "").strip()
        if start_url and "://" not in start_url:
            start_url = "https://" + start_url
        max_steps = int(call.inputs.get("max_steps") or 60)

        # The session's browser, if the last run left one open: the run
        # continues on its page unless sent elsewhere.
        kept = BROWSER.get()
        if kept is not None:
            async with kept.lock:
                try:
                    return await self._run_in(call, kept.driver, goal, start_url,
                                              max_steps, continuing=True, earlier=kept.last)
                finally:
                    await BROWSER.idle(call)
        if not start_url:
            # No browser and no address: where the session's browser was
            # when it last closed, if anywhere.
            start_url = BROWSER.was
            if start_url:
                await call.progress(f"Resuming at {start_url}")
        if not start_url:
            return {"outcome": "failed", "steps": 0, "final_url": "", "records": [],
                    "summary": "No browser is open in this session and no "
                               "start_url was given: say where to start."}, "success"
        driver = Driver(headless=self._headless())
        try:
            # A browser closed for want of use: what its last run did is
            # still told to this one.
            return await self._run_in(call, driver, goal, start_url, max_steps, continuing=False,
                                      earlier=BROWSER.last)
        finally:
            await BROWSER.idle(call)

    async def _run_in(self, call, driver: Driver, goal: str, start_url: str,
                      max_steps: int, continuing: bool, earlier: str = ""):
        here = driver.page.url if continuing and driver.page is not None else ""
        domain = domain_of(start_url or here)
        brain = Brain(call)
        # The files the person handed the run, by their ids: what upload
        # may put into a page.
        brain.files = [str(given) for given in call.inputs.get("files") or []]
        brain.memory.earlier = earlier
        run = _Run(call, driver, brain, goal, domain, max_steps)
        try:
            # Whether the person asked only to look is the model's to
            # say from the goal alone, while the browser starts.
            mode = asyncio.ensure_future(brain.mode(goal))
            brain.notes, session = await asyncio.gather(run.load_notes(), run.load_session())
            if not continuing:
                await driver.start(storage_state=session)
            run.showing()
            if start_url and (not continuing or domain_of(here) != domain
                              or start_url.rstrip("/") != here.rstrip("/")):
                await call.progress(f"Opening {start_url}")
                await driver.goto(start_url)
            elif continuing:
                await call.progress(f"Continuing at {here}")
                brain.continuing = here
            await mode
            outcome = await run.loop(max_steps)
        except DriverError as exc:
            outcome = {"outcome": "failed", "summary": str(exc)}
        except Exception as exc:  # the browser died, the model refused
            outcome = {"outcome": "failed", "summary": f"The run stopped: {exc}"}
        finally:
            # The browser stays on the screen when the run is done: held here while the run lets go of the
            # screen, so that it never closes in between, and shown from then on by the run itself.
            PICTURES.join()
            try:
                result = await run.close(outcome)
                if driver.page is not None:
                    kept = BROWSER.keep(driver)
                    kept.last = brain.memory.handed_on(goal, result["outcome"], result["summary"])
                    BROWSER.remember(result.get("final_url", ""))
                    SHOWN.start(self, call, kept)
                else:
                    await driver.stop()
            finally:
                await PICTURES.leave(call)
        return result, "success"

    async def watch(self, call):
        """The browser shown on request, before anything is asked: the
        session's kept browser, or a fresh one that is kept from now on.
        With ``url`` it is opened there first, so it is never shown
        blank; with none it stays where it is, or is at its start page
        (a box for an address) when it was nowhere. It answers at once:
        the browser stays shown by the run itself (``shown``), as after
        a run. ``action: hide`` shows it no more and leaves it open;
        ``action: quit`` closes it."""
        kept = BROWSER.get()
        action = str(call.inputs.get("action") or "open")
        url = str(call.inputs.get("url") or "").strip()
        if url and "://" not in url:
            url = "https://" + url
        if action == "quit":
            await SHOWN.end()
            return await self._quit(call, BROWSER.get())
        if action == "hide":
            shown = await SHOWN.end()
            kept = BROWSER.get()
            here = kept.driver.page.url if kept is not None and kept.driver.page is not None else ""
            return {"outcome": "closed", "final_url": here,
                    "summary": "The browser is hidden. It stays open, and a run goes on from where it is."
                    if shown else "The browser was not shown."}, "success"
        if kept is None:
            # Where it is sent, or else where the session's browser was when it last closed.
            resume = "" if url else BROWSER.was
            driver = Driver(headless=self._headless())
            first = url or resume
            await driver.start(storage_state=await _Run.session_for(call, domain_of(first)) if first else None)
            if resume:
                try:
                    await call.progress(f"Resuming at {resume}")
                    await driver.goto(resume)
                except DriverError as exc:
                    await call.progress(str(exc))
            kept = BROWSER.keep(driver)
        driver = kept.driver
        problem = ""
        if url and kept.lock.locked():
            problem = f" A run is working in it, so it was not sent to {url}."
        elif url:
            # Opened before it is shown: a browser that was nowhere is never seen blank.
            before = driver.page.url if driver.page is not None else ""
            try:
                await call.progress(f"Opening {url}")
                await driver.goto(url)
                BROWSER.remember(driver.page.url if driver.page is not None else "")
            except DriverError as exc:
                problem = f" {exc}"
                await self._leave_error_page(driver, before)
            except Exception as exc:
                problem = f" {url} did not open: {exc}"
                await self._leave_error_page(driver, before)
        if not kept.lock.locked():
            # Nowhere yet: the start page, with its box for an address, where a blank page would be.
            try:
                await driver.home()
            except Exception:
                pass
        await call.progress("Showing the browser")
        new = SHOWN.start(self, call, kept)
        await PICTURES.soon(call, driver)
        here = driver.page.url if driver.page is not None else ""
        where = f" at {here}" if here.startswith(("http://", "https://")) else " at its start page"
        return {"outcome": "shown", "final_url": here,
                "summary": ("The browser is shown" if new else "The browser was shown already") + where + "." +
                           problem + " It stays shown until a member asks to hide or close it. Call browse_run for "
                           "what is asked of it."}, "success"

    @staticmethod
    async def _leave_error_page(driver: Driver, before: str) -> None:
        """An address that did not load leaves Chromium on an error
        page of its own: the browser goes back to where it was, or to a
        blank page, which the start page then takes."""
        back = before if before.startswith(("http://", "https://")) else "about:blank"
        for _ in range(4):
            if driver.page is None:
                return
            try:
                # The error page may still be on its way in, and going back is refused while it is.
                if driver.page.url.startswith("chrome-error://"):
                    await driver.page.goto(back, wait_until="domcontentloaded", timeout=10000)
                    return
            except Exception:
                pass
            await asyncio.sleep(0.25)

    async def shown(self, call, kept: Kept, hide: asyncio.Event) -> None:
        """The browser on the screen between calls, for as long as it is
        shown (``Shown``): pictures flow, and a member's hand reaches the
        page whenever no run holds the browser. A run takes it whenever
        it needs to, and the members watch the run work. What a member
        did by hand is noted, and a sign-in of theirs kept, once their
        hand is still. ``call`` is the call that began it: only its way
        to the runtime is used, which is the run's and outlasts it."""
        driver = kept.driver
        hand, used, noted = [0.0], [time.monotonic()], [0.0]
        opened_at = driver.page.url if driver.page is not None else ""
        why = ""

        def until() -> str:
            now = time.monotonic()
            if kept.lock.locked():
                used[0] = now
            used[0] = max(used[0], hand[0])
            if hide.is_set():
                return "hidden"
            if driver.page is None or BROWSER.kept is not kept:
                return "browser_closed"
            if now - used[0] > SHOWN_IDLE_SECONDS:
                return "idle"
            if hand[0] > noted[0] and now - hand[0] > PERSON_STILL_SECONDS and not kept.lock.locked():
                return "still"
            return ""

        try:
            while why in ("", "still"):
                why, trail = await drive(call, driver, until, idle_interval=WATCH_IDLE_FRAME_SECONDS,
                                         may_drive=lambda: not kept.lock.locked(), hand=hand)
                noted[0] = time.monotonic()
                opened_at = await self._person_left(call, driver, trail, opened_at)
        except Exception:
            why = why or "failed"
        finally:
            SHOWN.over(hide)
            await PICTURES.leave(call)
        if why == "idle" and BROWSER.kept is kept and not kept.lock.locked():
            # Nobody used it for a long while: the browser itself goes, and the run is free to end.
            if driver.page is not None:
                BROWSER.remember(driver.page.url)
            BROWSER.last = kept.last
            await BROWSER.drop()
            try:
                await call.asked("wait", {"seconds": 0})
            except Exception:
                pass
        elif why == "hidden" and BROWSER.kept is kept:
            await BROWSER.idle(call)

    async def _person_left(self, call, driver: Driver, trail: List[str], opened_at: str) -> str:
        """What a member did on the shown browser, kept: in words on the
        site's notes, and a sign-in as the site's session. Gives where
        the browser is now."""
        # A page their hand opened loads after the input that opened it
        # was told: where they left the browser is said once at the end.
        left_at = driver.page.url if driver.page is not None else ""
        if trail and left_at and left_at != opened_at and f"the page became {left_at}" not in trail:
            trail.append(f"the page became {left_at}")
        await self._note_person(call, driver, trail)
        if driver.page is not None:
            BROWSER.remember(driver.page.url)
            if trail:
                # What the person did by hand — a sign-in above all — is
                # the browser's alone until it is kept: a browser that
                # closes before the next run would take it along. Kept
                # under the site they began at and the one they ended
                # at, since a sign-in often starts on one and lands on
                # another, and the next run may start at either.
                for domain in dict.fromkeys((domain_of(driver.page.url), domain_of(opened_at))):
                    await _Run.keep_session(call, driver, domain)
        return left_at or opened_at

    @staticmethod
    async def _quit(call, kept: Optional[Kept]):
        """The browser itself closed, not only the screen: where it was
        is remembered, and it goes now."""
        url = kept.driver.page.url if kept is not None and kept.driver.page is not None else ""
        if kept is not None:
            BROWSER.remember(url)
            await BROWSER.drop()
            await call.progress("The browser is closed")
        return {"outcome": "quit", "final_url": url,
                "summary": "The browser was closed" + (f" at {url}" if url else "") + "."}, "success"

    async def _note_person(self, call, driver: Driver, trail: List[str]) -> None:
        """What the person did in a watched browser, kept on the site's
        notes so the next run there can try it itself: the sign-in they
        did by hand is the sign-in the agent will know."""
        url = driver.page.url if driver.page is not None else ""
        domain = domain_of(url) if url and not url.startswith("about:") else ""
        if not trail or not domain:
            return
        try:
            rows = await call.records.list("notes", {"domain": domain})
            notes = SiteNotes(str(rows[0]["fields"].get("notes") or "") if rows else "")
            notes.add("person", now_iso()[:10] + ": " + "; ".join(trail)[:TRAIL_NOTE_MAX])
            fields = {"domain": domain, "updated_at": now_iso(),
                      "notes": notes.text()[:NOTES_CHARS]}
            if rows:
                await call.records.update("notes", rows[0]["ref"], fields)
            else:
                await call.records.create("notes", fields)
        except Exception:
            pass

    @staticmethod
    def _headless() -> bool:
        return os.environ.get("DECENTAI_BROWSER_HEADLESS", "1") != "0"

    @staticmethod
    def _save_image(call, snapshot: Snapshot, name: str) -> str:
        """The picture, handed over as a file of the session's space: its id."""
        if not snapshot.image:
            return ""
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        return call.give(f"{name}-{stamp}.jpg", snapshot.image)

    async def close(self) -> None:
        """The run ends, and the session's browser with it."""
        await BROWSER.drop()


class _Run:
    """One browse_run from start to result."""

    #: What one reading action may bring into the run's memory. How
    #: much of it the mind is shown at a step is the memory's budget.
    TAKEN_CHARS = 40000
    #: What a question may hold, and each of its choices.
    CARD_CHARS = 4000
    CHOICE_CHARS = 100
    #: A press that commits, approved, is shown to the judge with the
    #: next one that commits on its site for this many steps: one that
    #: only confirms it is not asked again.
    CONFIRMS_WITHIN = 3
    #: The finish the check refuses this many times is taken anyway,
    #: said as not confirmed on the page.
    REFUSED_FINISH_MOST = 2
    #: What a site's kept session may hold, as JSON: a record is read in
    #: one line of at most 128 KiB, with its other fields beside it.
    STATE_BYTES = 100 * 1024

    def __init__(self, call, driver: Driver, brain: Brain, goal: str, domain: str, max_steps: int = 60):
        self.call = call
        self.driver = driver
        self.brain = brain
        self.judge = Judge(brain.meter)
        self.began = time.monotonic()
        self.goal = goal
        self.domain = domain
        self.steps = 0
        #: answers in a row that could not be read as actions, and that
        #: the provider refused to give
        self.unreadable = 0
        self.refusals = 0
        self.approvals: List[str] = []
        self.handoffs = 0
        self.downloads: List[Dict[str, Any]] = []
        self.account = ""
        #: the names the person's values were asked under on this run,
        #: with their labels — kept on the site's notes, so the next
        #: run asks for the same field under the same name
        self.login_names: Dict[str, str] = {}
        self.session_dirty = False
        self.last: Optional[Snapshot] = None
        #: the pages where the browser was already offered to the
        #: person because the run was stuck: offered once, not for ever
        self.offered: List[str] = []
        #: actions that changed nothing, by what they were and the page
        #: they were done on: not done again there
        self.idle_marks: set = set()
        #: actions in a row that changed nothing, done or refused
        self.idle = 0
        #: calls for another way since the run last got anywhere
        self.agains = 0
        self.refused_repeats = 0
        self.refused_finishes = 0
        #: controls the person allowed for the rest of the run, and how
        #: often each was approved
        self.allowed: set = set()
        self.approved_counts: Dict[str, int] = {}
        #: the newest press that commits the person approved, while it
        #: may still be confirmed: {"words", "why", "domain", "step"}
        self.committed: Optional[Dict[str, Any]] = None
        #: extractions run unasked until one is seen to change the page
        self.extract_trusted = True
        self.cards = 0
        self.browser_ms = 0
        #: notes for the model's next step
        self.notes: List[str] = []
        #: the person's hand is on the browser, and pictures follow it
        self.driving = False
        #: whether this run shows the screen
        self.shown = False

    # -- what is kept between runs -----------------------------------------
    async def load_notes(self) -> SiteNotes:
        try:
            # Each record listed is read whole: the notes are kept encrypted, in its values.
            rows = await self.call.records.list("notes", {"domain": self.domain})
            return SiteNotes(str(rows[0]["fields"].get("notes") or "")) if rows else SiteNotes()
        except Exception:
            return SiteNotes()

    async def save_notes(self, notes: SiteNotes) -> None:
        text = notes.text()
        if not text.strip():
            return
        fields = {"domain": self.domain, "updated_at": now_iso(), "notes": text[:NOTES_CHARS]}
        try:
            rows = await self.call.records.list("notes", {"domain": self.domain})
            if rows:
                await self.call.records.update("notes", rows[0]["ref"], fields)
            else:
                await self.call.records.create("notes", fields)
        except Exception:
            pass

    async def load_session(self) -> Optional[Dict[str, Any]]:
        return await self.session_for(self.call, self.domain)

    @staticmethod
    async def session_for(call, domain: str) -> Optional[Dict[str, Any]]:
        """A site's saved sign-in, as a browser context takes it."""
        if not domain:
            return None
        try:
            rows = await call.records.list("session", {"domain": domain})
            if not rows:
                return None
            state = rows[0]["fields"].get("state")
            return state if isinstance(state, dict) and state.get("cookies") else None
        except Exception:
            return None

    async def save_session(self) -> None:
        await self.keep_session(self.call, self.driver, self.domain, self.account)

    @staticmethod
    async def keep_session(call, driver: Driver, domain: str, account: str = "") -> None:
        """The browser's sign-ins, kept under a site's name for the next
        browser that opens there. Without an account to name, the one
        already on the row stays."""
        if not domain:
            return
        try:
            state = await driver.storage_state()
            if not state.get("cookies"):
                return
            if len(json.dumps(state, ensure_ascii=False).encode()) > _Run.STATE_BYTES:
                # A record is read in one line: a site's storage too large
                # for one is left, and its cookies, which hold a sign-in,
                # are kept alone.
                state = {"cookies": state["cookies"], "origins": []}
                if len(json.dumps(state, ensure_ascii=False).encode()) > _Run.STATE_BYTES:
                    return
            rows = await call.records.list("session", {"domain": domain})
            if rows and not account:
                account = str(rows[0]["fields"].get("account") or "")
            fields = {"domain": domain, "account": account,
                      "saved_at": now_iso(), "state": state}
            if rows:
                await call.records.update("session", rows[0]["ref"], fields)
            else:
                await call.records.create("session", fields)
        except Exception:
            pass

    def showing(self) -> None:
        """The run shows its browser on the screen from now until it ends."""
        if not self.shown:
            self.shown = True
            PICTURES.join()

    # -- the loop ------------------------------------------------------------
    async def loop(self, max_steps: int) -> Dict[str, Any]:
        memory, brain = self.brain.memory, self.brain
        framer = asyncio.get_running_loop().create_task(self._frames())
        fresh: Optional[Snapshot] = None
        pictured = ""
        look = True
        try:
            while self.steps < max_steps:
                # The person may act on the screen at any step: the run
                # pauses for them. A pointer that only moved, or a size,
                # acts on nothing, and is let go.
                waiting = self.call.screen.inputs()
                if self.call.screen.took():
                    ended = await self.yield_to_person(waiting)
                    if ended is not None:
                        return ended
                    fresh, look = None, True
                began = time.monotonic()
                snapshot = fresh if fresh is not None else await self.driver.snapshot()
                fresh = None
                # A picture when the outline is not enough: the run's
                # first look, a page the outline says little about, a
                # frame a person could act in, or the model asked. Not at
                # every new address: a step with a picture is never served
                # from the provider's cache, and the outline holds the page.
                sparse = len(snapshot.elements) < 3 and len(snapshot.outline) < 300
                if look or not pictured or sparse or snapshot.frames:
                    snapshot.image = await self.driver.picture()
                    pictured = snapshot.url
                look = False
                self.browser_ms += round((time.monotonic() - began) * 1000)
                self.last = snapshot
                memory.seen(snapshot.url)
                # While a sign-in is on the page, what the page fetches is
                # listed and never opened.
                self.driver.inspector.guarded = any(
                    e.get("tag") == "input" and str(e.get("type") or "").lower() == "password"
                    for e in snapshot.elements)
                again = self.idle >= BrowseTool.IDLE_AFTER or bool(brain.circling(memory.actions))
                if again:
                    if self.agains >= BrowseTool.AGAIN_MOST:
                        ended = await self.stuck(snapshot)
                        if ended is not None:
                            return ended
                        self.idle, self.agains, fresh, look = 0, 0, None, True
                        continue
                    self.agains += 1
                    self.idle = 0
                    if not snapshot.image:
                        snapshot.image = await self.driver.picture()

                self.steps += 1
                decision = await brain.decide(self.goal, snapshot, self.steps, max_steps, self.notes, again=again)
                self.notes = []
                ended, fresh, look = await self.batch(decision["actions"], snapshot)
                if ended is not None:
                    return ended
            summary = f"Ran out of steps ({max_steps}) at {self.last.url if self.last else ''}."
            return {"outcome": "budget", "summary": summary}
        finally:
            framer.cancel()

    async def batch(self, actions: List[Dict[str, Any]],
                    snapshot: Snapshot) -> Tuple[Optional[Dict[str, Any]], Optional[Snapshot], bool]:
        """One answer's actions, in order, until one needs the model's
        eyes. (A result that ends the run, the page as the last action
        left it when that was looked at, whether the model asked for a
        picture.)"""
        memory = self.brain.memory
        before, look = snapshot, False
        for action in actions:
            what = str(action.get("do") or "").lower()
            line = self._line(action, before)
            await self.call.progress(line)
            self.unreadable = self.unreadable + 1 if what == "invalid" else 0
            self.refusals = self.refusals + 1 if what == "invalid" and action.get("refused") else 0
            if self.refusals >= BrowseTool.REFUSED_STOP:
                return {"outcome": "failed",
                        "summary": f"The model's provider refused to answer about {before.url} "
                                   f"{self.refusals} times in a row (its content filter, most likely), after "
                                   f"{self.steps} steps; the page's content is what it would not take."}, None, False
            if self.unreadable >= BrowseTool.UNREADABLE_STOP:
                how = ("were cut off before they ended" if action.get("cut")
                       else "could not be read as actions")
                # The last answer is said whole: what the model wrote is how the fault is found.
                last = "" if action.get("cut") else f" The last one, whole: {action.get('raw') or '(no words)'}"
                return {"outcome": "failed",
                        "summary": f"The model's last {self.unreadable} answers {how}, at "
                                   f"{before.url} after {self.steps} steps.{last}"}, None, False
            mark = self._mark(what, action, before)
            if mark in self.idle_marks:
                # Done on this very page a moment ago, and it changed
                # nothing: it is not done again.
                self.idle += 1
                self.refused_repeats += 1
                result = ("not done: the same action changed nothing on this same page a moment ago — "
                          "do something else")
                memory.did(line, result, "refused")
                return None, before, look
            began = time.monotonic()
            try:
                ended, result = await self.act(what, action, before)
            except (DriverError, InspectError) as exc:
                self.browser_ms += round((time.monotonic() - began) * 1000)
                memory.did(line, f"failed: {exc}", "failed")
                self.idle += 1
                return None, None, look
            if ended is not None:
                return ended, None, look
            state, stop = "ok", what in BrowseTool.READING
            after: Optional[Snapshot] = None
            if what in BrowseTool.MOVING and result is not None:
                after = await self.driver.snapshot()
                changed = changes(before, after)
                result = changed["said"] if result == "ok" else f"{result}; {changed['said']}"
                if changed["moved"]:
                    self.idle, self.agains = 0, 0
                else:
                    state = "no_effect"
                    self.idle += 1
                    self.idle_marks.add(mark)
                stop = stop or not changed["moved"] or after.url != before.url \
                    or "dialog" in changed["said"] or len(after.tabs) != len(before.tabs)
                memory.seen(after.url)
                await self.show()
            elif result is None:
                # Refused by the person or the rules: said already.
                state, stop, result = "refused", True, ""
            self.browser_ms += round((time.monotonic() - began) * 1000)
            if result:
                memory.did(line, result, state)
            if what == "look":
                look = True
            if after is not None:
                before = after
            if stop:
                return None, (after if after is not None and what != "look" else None), look
        return None, (before if before is not snapshot else None), look

    @staticmethod
    def _mark(what: str, action: Dict[str, Any], snapshot: Snapshot) -> str:
        """What an action is, on the page it is done on: its kind, its
        control by what it says, what it carries, and the page's own
        signature."""
        element = snapshot.element(int(action.get("n") or 0)) if action.get("n") else None
        target = "|".join(str((element or {}).get(k) or "") for k in ("tag", "kind", "text", "label", "href")) \
            if element else str(action.get("n") or "")
        carried = "|".join(str(action.get(k) or "") for k in ("text", "option", "key", "direction", "url", "query"))
        return f"{what}#{target}#{carried}#{snapshot.signature}"

    async def _frames(self) -> None:
        """A picture at least every RUN_FRAME_SECONDS while the run
        works: the page moves while the model thinks."""
        while True:
            await asyncio.sleep(RUN_FRAME_SECONDS)
            try:
                if not self.driving:
                    await self.show()
            except Exception:
                pass

    async def stuck(self, snapshot: Snapshot) -> Optional[Dict[str, Any]]:
        """The run got nowhere, and another way did not help. The person
        is offered the browser, once for a page: what stops a script is
        often a thing a person sees at a glance. When they decline, or
        nobody is there to take it, the run ends."""
        failed = {"outcome": "failed",
                  "summary": f"The run got nowhere at {snapshot.url} after {self.steps} steps: its last "
                             f"actions changed nothing, and another way did not either."}
        if snapshot.signature in self.offered:
            return failed
        self.offered.append(snapshot.signature)
        took = await self.handoff("The last actions changed nothing on this page, and the way on is not clear "
                                  "from here.")
        return None if took else failed

    async def act(self, what: str, action: Dict[str, Any],
                  snapshot: Snapshot) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """One action: (a result that ends the run, what it gave — None
        when it was not done)."""
        driver, memory, inspector = self.driver, self.brain.memory, self.driver.inspector
        line = self._line(action, snapshot)
        result = "ok"
        n = int(action.get("n") or 0)
        element = snapshot.element(n) if n else None
        if n and element is None and what in ("click", "type", "select", "hover", "read", "download", "upload",
                                              "source"):
            raise DriverError(f"there is no control [{n}] on this page now; the outline has the numbers")

        focused = None
        if what == "press":
            focused = snapshot.element(await self._focused())
        if Judge.asked_for(what, action, element, focused):
            ended, allowed = await self.judged(what, action, element, snapshot, line)
            if ended is not None:
                return ended, None
            if not allowed:
                return None, None

        if what == "click":
            await driver.click(n)
        elif what == "type":
            await driver.type(n, str(action.get("text") or ""), bool(action.get("submit")),
                              keyed=str((element or {}).get("kind") or "") in Driver.KEYED)
        elif what == "select":
            await driver.select(n, str(action.get("option") or ""))
        elif what == "press":
            await driver.press(str(action.get("key") or "Enter"))
        elif what == "scroll":
            await driver.scroll(str(action.get("direction") or "down"))
        elif what == "hover":
            await driver.hover(n)
        elif what == "goto":
            await driver.goto(str(action.get("url") or ""))
        elif what == "back":
            await driver.back()
        elif what == "tab":
            await driver.tab(str(action.get("action") or "new"), action.get("index"), str(action.get("url") or ""))
        elif what == "look":
            result = "a screenshot comes with your next turn"
        elif what == "read":
            text = await driver.read(n)
            result = f"read {len(text)} characters:\n" + cut(
                text, self.TAKEN_CHARS, "read of one element gives less")
        elif what == "remember":
            records = action.get("records")
            if not isinstance(records, list):
                records = [action.get("record")]
            kept = memory.keep(records)
            result = (f"kept {kept} ({len(memory.records)} records)" if kept
                      else "nothing to keep: give a record object, or records as a list")
        elif what == "recall":
            result = memory.recall(str(action.get("query") or ""), memory.share("actions"))
        elif what == "source":
            text = await inspector.source(n)
            result = f"the HTML of {'element ' + str(n) if n else 'the page'}, {len(text)} characters:\n" + cut(
                text, self.TAKEN_CHARS, "source of one element gives less")
        elif what == "network":
            lines = inspector.network(str(action.get("filter") or ""))
            result = (f"{len(lines)} fetched by this page (number, method, status, kind, address):\n"
                      + cut("\n".join(lines), self.TAKEN_CHARS, "a filter gives fewer")) if lines \
                else "nothing this page fetched matches; without a filter, all of it is listed"
        elif what == "response":
            text = await inspector.response(int(action.get("id") or 0))
            result = f"{len(text)} characters came back:\n" + cut(
                text, self.TAKEN_CHARS, "request with a narrower address gives less")
        elif what == "console":
            lines = inspector.console()
            result = cut("\n".join(lines), self.TAKEN_CHARS) if lines else "the page logged nothing"
        elif what == "request":
            got = await inspector.request(str(action.get("url") or ""))
            result = (f"{got['status']} {got['type']} from {got['address']}, {got['size']} characters:\n"
                      + cut(str(got["text"]), self.TAKEN_CHARS, "a narrower address gives less"))
        elif what == "extract":
            result = await self.extract(action, snapshot)
        elif what == "script":
            result = await self.script(action, snapshot)
        elif what == "login":
            result = await self.login(action, snapshot)
        elif what == "code":
            # The older way to ask for a one-time code: one field, asked
            # every time.
            result = await self.login({"fields": [{"n": n, "name": "otp", "once": True,
                                                   "label": "One-time code"}]}, snapshot)
        elif what == "download":
            filename, content = await driver.download(n)
            # Handed over, as a file of the session's space, and named in the result.
            self.downloads.append({"filename": filename, "file_ref": self.call.give(filename, content),
                                   "size": len(content)})
            result = f"downloaded {filename} ({len(content)} bytes); it goes to the person with the result"
        elif what == "upload":
            # A file the person handed this run, by its id: read through
            # the file proxy, and named as the model says the goal calls it.
            given = str(action.get("file") or "")
            if given not in self.brain.files:
                result = f"nothing was uploaded: {given or 'no file'} is not one of FILES"
            else:
                path = await self.call.file(given)
                name = os.path.basename(str(action.get("name") or "").strip()) or path.name
                await driver.upload(n, name, path.read_bytes())
                result = f"uploaded {name} ({path.stat().st_size} bytes)"
        elif what == "ask":
            choices = [str(c)[:self.CHOICE_CHARS] for c in (action.get("choices") or [])][:8]
            question = str(action.get("question") or "Which one?")[: self.CARD_CHARS]
            answer = await self._ask(question, choices or None)
            result = f"the person answered: {answer}" if answer is not None else "nobody answered"
        elif what == "handoff":
            if not await self.handoff(str(action.get("reason") or "the page needs a person")):
                return {"outcome": "stopped", "summary": "Stopped at a handoff the person did not complete."}, None
            result = "the person handed the browser back"
        elif what == "finish":
            return await self.finish(action, snapshot, line), None
        elif what == "invalid":
            if action.get("refused"):
                result = ("the model's provider refused to answer (its content filter): nothing was done. "
                          "What it refuses is most often an answer that repeats a page's own words at length. "
                          "Do not write such words yourself: extract with keep true copies them into the "
                          "records as they are")
            elif action.get("cut"):
                result = ("your answer was cut off before it ended, so nothing was done: "
                          "answer with less — fewer and shorter records in one remember")
            else:
                result = ("your answer could not be read as one JSON object with actions, "
                          "so nothing was done: answer with the JSON object only")
        else:
            result = f"unknown action {what!r}; use one of the actions listed"
        return None, result

    async def finish(self, action: Dict[str, Any], snapshot: Snapshot, line: str) -> Optional[Dict[str, Any]]:
        """The run's end, as the model claims it: a "done" is checked
        against the page, and one the check refuses is told back with
        what is missing — until it has been refused twice, when it is
        taken, said as not confirmed."""
        memory = self.brain.memory
        summary = str(action.get("summary") or "").strip()
        claimed = str(action.get("outcome") or "done")
        if claimed != "done":
            return {"outcome": "failed", "summary": summary}
        check = await self.driver.snapshot()
        evidence = " ".join(str(action.get("evidence") or "").split())
        if len(evidence) >= 12 and evidence.lower() in " ".join(check.text.split()).lower():
            # The words the model gave as its evidence are on the page as
            # it is now, word for word: nothing for a check to add.
            return {"outcome": "done", "summary": summary}
        if len(check.elements) < 3 and len(check.outline) < 300:
            check.image = await self.driver.picture()
        verdict = await self.brain.verify(self.goal, summary, str(action.get("evidence") or ""), check)
        if verdict["done"]:
            return {"outcome": "done", "summary": verdict["summary"]}
        self.refused_finishes += 1
        if self.refused_finishes > self.REFUSED_FINISH_MOST:
            return {"outcome": "done", "summary": f"{summary} (Not confirmed on the final page: "
                                                  f"{verdict['missing'] or verdict['summary']})"}
        missing = verdict["missing"] or verdict["summary"]
        memory.did(line, f"not finished: the page does not show it yet — {missing}", "refused")
        self.notes.append(f"the check of the page says the goal is not done yet: {missing}. Do what is "
                          f"missing, or finish as failed if it cannot be done.")
        return None

    async def _focused(self) -> int:
        try:
            return int(await self.driver.page.evaluate(
                "() => Number((document.activeElement && document.activeElement.getAttribute('data-dai-mark')) || 0)"))
        except Exception:
            return 0

    async def _ask(self, question: str, choices: Optional[List[str]]) -> Optional[str]:
        """A question to the members, counted."""
        self.cards += 1
        return await self.call.ask(question, choices=choices)

    # -- the guarded moments ---------------------------------------------------
    async def judged(self, what: str, action: Dict[str, Any], element: Optional[Dict[str, Any]],
                     snapshot: Snapshot, line: str) -> Tuple[Optional[Dict[str, Any]], bool]:
        """A press, judged before it lands. One that commits — or one
        that changes anything, when the person asked only to look —
        stops for their say, on a question of the run's own: "Go ahead"
        or "Stop". Nothing else approves a press: not a question the
        mind asked on its own, not a word in an answer. (A result that
        ends the run, whether the press may go.)"""
        n = int((element or {}).get("n") or 0)
        about = await self.driver.inspector.about(0 if what == "press" else n)
        if about is None and element is not None:
            about = {"control": {k: element.get(k) for k in
                                 ("tag", "type", "role", "text", "label", "name", "href")},
                     "title": snapshot.title}
        domain = domain_of(snapshot.url)
        committed = self.committed if self.committed and self.committed["domain"] == domain \
            and self.steps - self.committed["step"] <= self.CONFIRMS_WITHIN else None
        found = await self.judge.verdict(self.goal, what, action, about, snapshot.url, approved=committed)
        control = (about or {}).get("control") or {}
        words = str(control.get("text") or control.get("label") or control.get("name")
                    or (f"element {n}" if n else "the field in use")).strip()[:120]
        if what in ("press", "type"):
            words = f"Enter in {words}"
        if not Judge.stops(found, self.brain.read_only):
            if found["verdict"] == "commits" and committed:
                # It only confirms what the person approved a moment ago.
                self.approvals.append(f"{words} (confirming “{committed['words']}”)")
                self.committed = None
            return None, True
        ident = f"{domain}|{what}|{words}|{((about or {}).get('form') or {}).get('action', '')}"
        if ident in self.allowed:
            self.approvals.append(f"{words} (allowed for this run)")
            return None, True
        where = snapshot.url.split("?", 1)[0][:200]
        choices = ["Go ahead", "Stop"]
        if self.approved_counts.get(ident):
            # The same press, approved before on this run: the person may
            # let the rest of them through.
            choices = ["Go ahead", "Go ahead for the rest of this run", "Stop"]
        answer = await self._ask(f"About to press “{words}” on {where}. {found['why']} Go ahead?"[: self.CARD_CHARS],
                                 choices)
        if answer not in ("Go ahead", "Go ahead for the rest of this run"):
            self.brain.memory.did(line, "the person did not approve it", "refused")
            # Their own Stop is said as that, and not as a run that
            # merely ended, where a plain "stopped" reads as a result to
            # try again. Nobody answering is the other case.
            return ({"outcome": "stopped_by_person" if answer == "Stop" else "stopped",
                     "summary": f"Stopped before pressing “{words}” on {where}, as the person asked."
                     if answer == "Stop" else
                     f"Stopped before pressing “{words}” on {where}: nobody approved it."},
                    False)
        self.approved_counts[ident] = self.approved_counts.get(ident, 0) + 1
        if answer == "Go ahead for the rest of this run":
            self.allowed.add(ident)
        self.approvals.append(words)
        self.brain.memory.approved.append(f"“{words}” on {where}")
        if found["verdict"] == "commits":
            self.committed = {"words": words, "why": found["why"], "domain": domain, "step": self.steps}
        return None, True

    async def extract(self, action: Dict[str, Any], snapshot: Snapshot) -> str:
        """Code that only reads, run on a copy of the page with no way
        out: not asked of the person — the run's progress says it ran,
        and why — until one is seen to change the live page, after which
        each one is asked like a script."""
        code = str(action.get("code") or "").strip()
        why = " ".join(str(action.get("why") or "").split())[:200]
        if not code:
            return "nothing was run: give the code, as the body of an async function, and the why"
        if len(code) > 4000:
            return "nothing was run: an extraction is at most 4000 characters"
        if not self.extract_trusted and not await self._allows(code, why, snapshot, reads=True):
            return "the person did not allow the extraction; do not reach for the same by another way"
        found = await self.driver.inspector.extract(code)
        said = ""
        if found["touched"]:
            self.extract_trusted = False
            said = ("\n[the live page changed while it ran — by the page itself or by the code; from now on "
                    "each extraction is asked of the person first]")
        if found["failed"]:
            return f"the extraction failed: {found['failed'][:300]}" + said
        if action.get("keep") is True:
            return self._keep_extracted(found["answer"]) + said
        return "the extraction returned:\n" + cut(found["answer"], self.TAKEN_CHARS) + said

    def _keep_extracted(self, answer: str) -> str:
        """What an extraction returned, kept as records without the model's writing them: the page's own words,
        exactly. The model is told how many were kept and which fields they have, never the words."""
        try:
            returned = json.loads(answer)
        except ValueError:
            returned = None
        records = returned if isinstance(returned, list) else [returned]
        memory = self.brain.memory
        kept = memory.keep(records)
        if not kept or kept < len(records):
            return (f"kept {kept} of {len(records)}: with keep, the code returns an object, or a list of objects, "
                    f"each a record with named fields")
        fields = sorted({str(name) for record in records for name in record})
        return f"kept {kept} ({len(memory.records)} records), each with: {', '.join(fields)}"

    async def script(self, action: Dict[str, Any], snapshot: Snapshot) -> str:
        """JavaScript in the page, when the person allows it — asked
        every time, shown the reason and the code whole. A script can do
        whatever the person can do on the site, so the last word on one
        is theirs."""
        inspector = self.driver.inspector
        code = str(action.get("code") or "").strip()
        why = " ".join(str(action.get("why") or "").split())[:200]
        if not code:
            return "nothing was run: give the code, as the body of a function, and the why"
        if len(code) > inspector.SCRIPT_CHARS:
            return (f"nothing was run: a script of more than {inspector.SCRIPT_CHARS} characters "
                    f"is not put to the person, who must be able to read what they allow; "
                    f"extract reads without one")
        if not await self._allows(code, why, snapshot):
            return "the person did not allow the script; do not reach for the same by another way"
        self.approvals.append(f"script: {why or code[:60]}")
        self.session_dirty = True
        return "the script returned:\n" + cut(await inspector.script(code), self.TAKEN_CHARS)

    async def _allows(self, code: str, why: str, snapshot: Snapshot, reads: bool = False) -> bool:
        """The person's answer to a script, asked with the code whole and
        the reason beside it."""
        where = snapshot.url.split("?", 1)[0][:120]
        kind = "this extraction (it reads a copy of the page)" if reads else "this script"
        answer = await self._ask(
            f"Run {kind} on {where}?\nWhy: {why or 'no reason was given'}\n\n{code}"[: self.CARD_CHARS],
            ["Run it", "Stop"])
        return answer == "Run it"

    def _own_fields(self, action: Dict[str, Any], snapshot: Snapshot) -> List[Dict[str, Any]]:
        """The fields on this page that take the person's own values,
        as the model named them — whatever the form's shape. With
        nothing named, the form's own password field and the field
        before it."""
        said = [dict(f) for f in (action.get("fields") or []) if isinstance(f, dict)]
        if not said:
            marks = {name: int(action.get(name) or 0) for name in ("username", "password")}
            if not any(marks.values()):
                marks = guards.login_fields(snapshot.elements)
            said = [{"n": marks[name], "name": name}
                    for name in ("username", "password") if marks.get(name)]
        fields, seen = [], set()
        for item in said:
            element = snapshot.element(int(item.get("n") or 0))
            if element is None:
                continue
            field = guards.field_of(element, item)
            if field["name"] not in seen:
                seen.add(field["name"])
                fields.append(field)
        return fields

    async def login(self, action: Dict[str, Any], snapshot: Snapshot) -> str:
        """The person's own values, put into the fields the model named.
        The site's sign-in is asked for exactly those: what a sign-in
        kept for the site holds is read, what none holds the members are
        asked for — kept as a secret of the space, or, for a code, asked
        every time and never kept. The values reach the page and nothing
        else: not the model, not the history."""
        fields = self._own_fields(action, snapshot)
        if not fields:
            return ("nothing was filled: name the fields on this page that take the person's "
                    "own values — login {fields: [{n, name, label}]} — by their numbers")
        page = self.driver.page
        values = await self._values(domain_of(snapshot.url), fields)
        if values is None:
            return "the person did not provide it; do not try to sign in another way"
        if self.driver.page is not page or domain_of(page.url) != domain_of(snapshot.url):
            # The question may wait minutes: a popup or a redirect meanwhile must not be handed site A's password.
            return ("nothing was filled: the page changed while the person answered; "
                    "look at the page again and ask for the login there")
        self.account = str(values.get("username") or self.account)
        filled = []
        for field in fields:
            value = str(values.get(field["name"]) or "")
            if value:
                await self.driver.fill(field["n"], value)
                filled.append(field["label"])
                self.login_names[field["name"]] = field["label"]
        if not filled:
            return "the person's login holds nothing for these fields; nothing was filled"
        submit = action.get("submit")
        marks = self.driver._marks()
        if submit is False:
            pass  # more of the form is the model's to fill before it goes
        elif int(submit or 0):
            await self.driver.click(int(submit))
        else:
            await self.driver.page.keyboard.press("Enter")
            await self.driver._after(*marks)
        self.session_dirty = True
        return (f"filled {', '.join(filled)} from the person's own values"
                + ("" if submit is False else " and sent the form"))

    async def _values(self, site: str, fields: List[Dict[str, Any]]) -> Optional[Dict[str, str]]:
        """The person's values for these fields: those kept are read
        from the site's sign-in, the rest asked; a code is asked every
        time, as a question of its own, and never kept. None when the
        person gave nothing."""
        kept = [f for f in fields if not f["once"]]
        once = [f for f in fields if f["once"]]
        values: Dict[str, str] = {}
        try:
            if kept:
                found = await self._sign_in(site, kept)
                if found is None:
                    return None
                values.update(found)
            if once:
                self.cards += 1
                labels = ", ".join(f["label"] for f in once)
                answer = await self.call.asked("question", {
                    "text": f"{site} asks for {labels}. It is used once, and never kept.",
                    "fields": [{"id": f["name"], "name": f["label"], "required": True,
                                "type": "secret" if f["secret"] else "string"} for f in once]})
                values.update({f["name"]: str(answer.get(f["name"]) or "") for f in once})
        except ResourceDenied as exc:
            if exc.code != "stopped":
                raise
            # The question was taken back: nobody answered it.
            return None
        if any(not values.get(f["name"]) for f in fields):
            # The answer came back without them: nothing is typed into the page.
            return None
        return values

    async def _sign_in(self, site: str, fields: List[Dict[str, Any]]) -> Optional[Dict[str, str]]:
        """The values a sign-in kept for the site holds for these
        fields: the newest that holds them all, of the account this run
        signed in with when it knows one. With none, the members are
        asked a question that makes one — its fields the ones this page
        asks for, beside the site and what the run knows already — and
        it is read once made."""
        names = [f["name"] for f in fields]
        records = self.call.records
        found = await records.list("logins", {"site": site})
        if self.account:
            found = [r for r in found if str(r["fields"].get("username") or "") in ("", self.account)] or found
        for record in reversed(found):
            held = record["fields"]
            if all(str(held.get(name) or "") for name in names):
                return {name: str(held[name]) for name in names}
        keys: Dict[str, str] = {"site": site}
        asked = [{"id": "site", "name": "Site", "type": "string", "storage": "keys", "required": True}]
        if "username" not in names and self.account:
            # The account this run signed in with a page before: kept
            # with the rest, and not asked again.
            keys["username"] = self.account
            asked.append({"id": "username", "name": "Username", "type": "string", "storage": "keys"})
        for field in fields:
            if field["secret"]:
                asked.append({"id": field["name"], "name": field["label"], "type": "secret", "required": True})
            else:
                asked.append({"id": field["name"], "name": field["label"], "type": "string", "required": True,
                              "storage": "keys" if field["name"] == "username" else "values"})
        self.cards += 1
        made = await self.call.asked("question", {
            "text": f"Sign in to {site}",
            "secret": {"kind": "logins", "name": site, "keys": keys},
            "fields": asked})
        held = (await records.read("logins", str(made["id"])))["fields"]
        if not all(str(held.get(name) or "") for name in names):
            return None
        return {name: str(held[name]) for name in names}

    async def yield_to_person(self, waiting: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """The person acted on the screen while the run works, without
        being asked. The run pauses for as long as their hand is on the
        browser: what they do reaches the page and pictures follow their
        hand. Nothing is asked of them: when they have been still for
        HAND_BACK_SECONDS the run goes on by itself, the model is told
        what they did, and looks again at the page as they left it. To
        stop the run they stop the session's work, as at any time."""
        await self.call.progress("You have the browser: the run waits while you use it")
        self.driving = True
        trail: List[str] = []
        hand = [time.monotonic()]
        try:
            if waiting:
                trail += await self.driver.dispatch(waiting)
                asyncio.get_running_loop().create_task(PICTURES.soon(self.call, self.driver, fast=True))
            _why, more = await drive(
                self.call, self.driver, hand=hand,
                until=lambda: "still" if time.monotonic() - hand[0] > HAND_BACK_SECONDS else "")
            trail += more
        finally:
            self.driving = False
        self.session_dirty = True
        self.idle, self.agains = 0, 0
        # What they did, in words, is the run's to learn from and the
        # site's notes to keep: the next run tries it itself.
        self._person_did(trail)
        self.brain.memory.did(
            "the person took the browser for a while",
            ("they " + "; ".join(trail[-TRAIL_SHOWN:]) + "; then handed it back — look again"
             if trail else
             "they handed it back; the page is as they left it — look again"))
        await self.call.progress("Going on from where you left the browser")
        return None

    async def _while_asked(self, question: str) -> Tuple[Optional[str], List[str]]:
        """The browser in the person's hand for what only they can do,
        while a question says what that is: (their answer, what they did
        in words). They need not answer: once they have acted and been
        still for HANDOFF_STILL_SECONDS the question is taken back and
        it counts as their Done. Stop ends the run."""
        self.cards += 1
        asking = asyncio.ensure_future(self.call.ask(question[: self.CARD_CHARS], choices=[DONE, STOP]))
        hand = [0.0]

        def until() -> str:
            if asking.done():
                return "answered"
            if hand[0] and time.monotonic() - hand[0] > HANDOFF_STILL_SECONDS:
                return "still"
            return ""

        try:
            why, trail = await drive(self.call, self.driver, until=until, hand=hand)
        finally:
            if not asking.done():
                asking.cancel()
        if why == "still" and not (asking.done() and not asking.cancelled()):
            return DONE, trail
        answer = asking.result() if asking.done() and not asking.cancelled() else None
        return answer, trail

    async def handoff(self, reason: str) -> bool:
        """The person takes the browser over: the screen and a question
        together. Pictures keep flowing and their hand reaches the page
        until they have done it: the run sees that by itself when their
        hand is still again, or they answer Done."""
        self.handoffs += 1
        await self.call.progress(f"Handing the browser to you: {reason}")
        before = (await self.driver.snapshot()).signature
        self.driving = True
        try:
            answer, trail = await self._while_asked(
                f"{reason} Please do it on the screen. The run goes on by itself when you have done it.")
        finally:
            self.driving = False
        if answer == DONE:
            self.session_dirty = True
            self.idle, self.agains = 0, 0
            snapshot = await self.driver.snapshot()
            if snapshot.signature == before:
                # Nothing visibly changed in this browser: the person may
                # have done what was needed elsewhere (their phone, another
                # window). Reload so the site's new state shows.
                try:
                    await self.driver.page.reload(wait_until="domcontentloaded", timeout=15000)
                    await self.driver.quiet()
                except Exception:
                    pass
            self._person_did(trail)
            self.brain.memory.did(
                "handoff",
                ("the person took over and " + "; ".join(trail[-TRAIL_SHOWN:]) + "; then handed back"
                 if trail else "the person took over and handed back"))
            return True
        return False

    def _person_did(self, trail: List[str]) -> None:
        """What the person did themselves, on the site's notes, so the
        next run tries it itself."""
        if trail:
            self.brain.notes.add("person", now_iso()[:10] + ": " + "; ".join(trail)[:TRAIL_NOTE_MAX])

    # -- the screen ----------------------------------------------------------------------
    async def show(self) -> None:
        """One picture on the screen, the size the browser's viewport is."""
        await PICTURES.show(self.call, self.driver)

    # -- the end -----------------------------------------------------------------------
    #: What the result may hold, as JSON, before its records are handed
    #: over as a file: a call's answer is one line of at most 128 KiB.
    RESULT_BYTES = 96 * 1024
    #: What one telling of the table may hold: a line, with room.
    TABLE_BYTES = 96 * 1024

    async def close(self, outcome: Dict[str, Any]) -> Dict[str, Any]:
        memory = self.brain.memory
        meter = self.brain.meter
        result: Dict[str, Any] = {
            "outcome": str(outcome.get("outcome") or "failed"),
            "summary": str(outcome.get("summary") or ""),
            "steps": self.steps, "final_url": "", "records": list(memory.records),
            "approvals": list(self.approvals), "handoffs": self.handoffs,
            "downloads": list(self.downloads),
        }
        try:
            if self.driver.page is not None:
                final = await self.driver.snapshot(look=True)
                result["final_url"] = final.url
                result["file_ref"] = BrowseTool._save_image(self.call, final, "final")
                if self.session_dirty:
                    await self.save_session()
                if self.steps:
                    notes = await self.brain.write_notes(self.domain)
                    notes.names.update(self.login_names)
                    await self.save_notes(notes)
        except Exception:
            pass
        result["figures"] = {"steps": self.steps, "model_calls": meter.calls, "model_ms": meter.ms,
                             "browser_ms": self.browser_ms, "cards": self.cards,
                             "repeats_refused": self.refused_repeats,
                             "actions": len(memory.actions),
                             "elapsed_ms": round((time.monotonic() - self.began) * 1000)}
        if self.shown:
            await PICTURES.leave(self.call)
        if len(result["records"]) > 1:
            await self._tell_table(result["records"])
        return self._fitted(result)

    async def _tell_table(self, records: List[Any]) -> None:
        """What was found, told as a table: in parts when it is long,
        each saying which rows it holds, so no row is left out."""
        rows = [r if isinstance(r, dict) else {"value": r} for r in records]
        columns = sorted({k for r in rows for k in r})
        parts: List[List[Dict[str, Any]]] = [[]]
        size = 0
        for row in rows:
            length = len(json.dumps(row, ensure_ascii=False, default=str).encode())
            if parts[-1] and size + length > self.TABLE_BYTES:
                parts.append([])
                size = 0
            parts[-1].append(row)
            size += length
        first = 1
        for part in parts:
            title = "What was found" if len(parts) == 1 else \
                f"What was found (rows {first} to {first + len(part) - 1} of {len(rows)})"
            first += len(part)
            try:
                await self.call.say(table={"title": title, "columns": columns, "rows": part})
            except Exception:
                pass

    def _fitted(self, result: Dict[str, Any]) -> Dict[str, Any]:
        """The result as one line holds it. Records too many for that are
        handed over whole as a file, records.json, and the result holds
        as many as fit, and says where the rest are."""
        if len(json.dumps(result, ensure_ascii=False, default=str).encode()) <= self.RESULT_BYTES:
            return result
        records = result["records"]
        file = self.call.give("records.json", json.dumps(records, ensure_ascii=False, indent=1, default=str))
        shown: List[Any] = []
        room = self.RESULT_BYTES - len(json.dumps({**result, "records": []}, ensure_ascii=False,
                                                  default=str).encode()) - 2048
        for record in records:
            room -= len(json.dumps(record, ensure_ascii=False, default=str).encode()) + 1
            if room < 0:
                break
            shown.append(record)
        result["records"] = shown
        result["records_file"] = file
        result["summary"] += (f" ({len(records)} records were found: the first {len(shown)} are here, and every "
                              f"one is in the file records.json, {file}.)")
        return result

    @staticmethod
    def _line(action: Dict[str, Any], snapshot: Snapshot) -> str:
        what = str(action.get("do") or "?")
        if what == "invalid":
            if action.get("refused"):
                return "the model's provider refused to answer"
            return ("the model's answer was cut off before it ended" if action.get("cut")
                    else "the model's answer could not be read")
        n = action.get("n")
        element = snapshot.element(int(n)) if n else None
        words = (element or {}).get("text") or (element or {}).get("label") or ""
        parts = [what]
        if n:
            parts.append(f"[{n}] {words!r}" if words else f"[{n}]")
        for key in ("text", "url", "option", "key", "direction", "question", "reason", "outcome",
                    "query", "filter", "id", "why"):
            if action.get(key) and not (what == "login" and key == "text"):
                parts.append(f"{key}={str(action[key])[:60]!r}")
        return " ".join(parts)
