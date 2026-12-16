# Browser

A real web browser, driven by the session's model, with no
site-specific code. Given a goal and a page it reads the page, decides a
few actions, runs them, sees what each one changed, and reads again — up
to a step budget — while the members watch it in the session, on the
run's screen, and take it over whenever they wish or a site wants a
person.

## Try

- **Shop**: "Go to www.example-store.com and put two adjustable dumbbells under 500 in my basket, then show me the basket."
- **Find and compare**: "On www.example-travel.com, find flights to Cairo next Friday under 2000 and list the three cheapest with times."
- **Fill a form**: "Open https://www.example.com/support and submit a ticket saying our invoice 2041 is wrong; use my saved details."

## What the model sees, and what it answers

The page as an **outline** of the whole document, in its order:
headings, words, forms, dialogs, and every control a person could act
on, numbered — `[12] button "Add to basket"`. A control keeps its
number for as long as the page lives, so the history stays meaningful.
Controls below the fold are in the outline too: the model acts on them
without scrolling. A control a framework drew without saying so (a
click handler on a span, no role, no link) is known by its pointer
cursor, and an icon with no words is named by the words beside it. A **picture** comes with the outline only when it
helps: the run's first look, a page the outline says little about (a
canvas, a map), a frame a person could act in, or when the model asks
(`look`). A step with a picture is never served from the provider's
cache, so the outline carries the rest.

Beside the page: the goal and whether the person asked only to look
(decided once, from the goal alone, while the browser starts; when that
cannot be told, as only looking), the plan with where each step stands,
the ledger (pages visited, presses the person approved), the records
kept, every action with **what it changed** (a new address, a dialog,
lines that came and went, or "no visible effect"), what the person did
on the screen, the ids of the files given for an upload, the site's
notes, and what an earlier call in the same session did.

The model answers with one JSON object: up to six **actions**, run in
order; a few words on what it does **next**; and its plan when the plan
changed. Each action is shown to the members as the call's progress as
it runs. It writes no reasoning into the answer. What stays the same for
the whole call — the instructions, the goal, whether to only look, the
earlier call, the files, the site's notes — comes first in the text the
model is given, the part a provider caches; the plan, the ledger, the
actions and the page follow. A provider that refuses to answer (its
content filter) is said as that, and two refusals in a row end the run.
Three answers in a row that are not the JSON object end it too, and the
result holds the last one whole, unless it was cut off.

A `finish` that says the goal is done is checked: when the words it
gives as evidence are not on the page as it is now, a second call reads
the final page and says whether the goal shows done there. The first two
it refuses are told back with what is missing; a third is taken, said as
not confirmed on the final page.

How much of each part it is shown is a share of the step's prompt
(`tools/memory.py`); everything is kept by the code and nothing is
summarised by the model. Where something is cut, the cut is said, with
how to get the rest (`recall`, `read`). The whole prompt is
`DECENTAI_BROWSER_PROMPT_CHARS`, 48,000 unless set. This and the other
variables named here count only where the program is started by hand
(the tests, a checkout): the engine gives a run no environment.

## Not doing the same thing twice

The actions of one answer run until one needs the model's eyes: it
failed, it changed nothing, it opened another page, a tab or a dialog,
or it read something the model must see. An action that changed nothing
is not done again on the same page: the second try is refused, and the
model is told. Three actions in a row that changed nothing, or a run
going in circles, get one call, with a picture and at the session's own
effort (every other step asks for low effort), to find another way. When
that comes to nothing too, the
person is offered the browser, once for a page, before the run gives
up.

## Waiting for the page

After an action the driver waits for what the action causes, not for a
fixed time: a new page to load when one is on its way, then the page to
stop changing for 120 ms: 0.7 seconds at most, 1.2 after a new page.
Only changes to what the page holds count, not attributes alone, so an
ad's animation or a carousel is not waited on. Fields are filled at
once; a search box or a list that suggests as one types is typed key by
key.

## Beneath the picture

The browser has no window, so there is no developer's window to open;
what that window shows is read through the driver and handed over as
words (`tools/inspector.py`).

| Action | What it gives | Rule |
|---|---|---|
| `source` | The HTML of an element or the page, without what draws or runs, and without any field's value | Free |
| `network` | What the page fetched since it opened: method, status, kind, address | Free; never a header |
| `response` | What came back for one of them, when it is data or text | Free; not while a sign-in is on the page, nor for what was fetched while the person held the browser |
| `console` | What the page logged, and its errors | Free |
| `request` | An address of the page's own site, fetched with the page's session | GET only, the same site only |
| `extract` | JavaScript that only reads, run on a copy of the page | Not asked: see below. 4,000 characters at most |
| `script` | JavaScript, run in the live page | The person's approval every time, asked as a question with the reason and the code whole. 600 characters at most |

An **extraction** runs in a script world of its own, which the page's
scripts cannot reach. Its `document` is a copy of the page. It has no
`window`, `fetch`, `XMLHttpRequest`, `WebSocket`, storage or cookies, and
it cannot make code of its own (the function constructors are taken
away). The page's own requests are held while it runs. The live page is
watched meanwhile: if it changes — by the code reaching past its copy,
or by the page itself, which cannot be told apart — that is reported,
and every later extraction in the run is asked of the person like a
script. Each extraction shows as the call's progress when it runs.

With `keep`, what an extraction returns is kept as records, as
`remember` keeps them, and the model is told how many and which fields,
not the words. It is for a goal that wants a page's own words exactly
and at length (quotes, an article): they are copied from the page as
they are, and the model never writes them, which a provider's content
filter may refuse to let it do.

Cookies, stored values and headers are never shown: they are the
person's session, not the page's content.

## The screen

While a call works, the browser is on the run's screen, shown in the
session: a picture of the page (its 1280 × 800 viewport, a JPEG of at
most 1 MiB) handed over through the file proxy and kept nowhere, a new
one after each action and about once a second meanwhile, several a
second while a member's hand is on it. A member's pointer, keys and
text reach the page as they come (`tools/driver.py`, `dispatch`); a key
with others held is pressed as one, and typing comes as text. What they
did is told back in words — "clicked 'Add to basket' (button)", "typed
into 'Email' (email)", "entered the password" — never what they typed.

The screen is the run's, not a call's: a browser that a run used, or
that was asked for, stays shown when the call ends. The run itself goes
on sending its picture when it changed, and the same one every 20
seconds, and feeding a member's hand to the page, with no call open and
nothing asked of anyone. It is
shown until a member asks to hide or close it, or until nobody, no run
and no hand, has used it for 30 minutes; it is then closed, and where it
was is remembered.

A member who acts on the screen while a run works takes the browser:
the run pauses for as long as their hand is on it, and their hand
reaches the page. Nothing is asked of them: when they have been still
for a few seconds the run goes on by itself. The model is then told
what they did and looks again at the page as they left it.

## Functions

| Function | Level | What it does |
|---|---|---|
| `browse_run` | 1 | Does what the goal says from `start_url`, up to `max_steps` (60 by default, 200 at most). Without `start_url` it continues on the page the session's browser was left at, or where it was when it closed. `files` are the ids of files a member gave for a page to take (`upload`). Returns the outcome (`done`, `stopped`, `stopped_by_person` when a member answered Stop, `failed`, `budget`), a summary, the records found, the steps taken, the final URL, a screenshot's id (`file_ref`), what was approved, how many handoffs, any downloads (each handed over as a file), and the run's figures. Records too many for the result are handed over whole as `records.json` (`records_file`), and several are also told as a table, in parts when long |
| `browse_watch` | 0 | Shows the session's browser on the run's screen, in the session, where it stays shown, and answers at once. It asks the members nothing. The model calls it when a member wants to see or use the browser and none is shown, not as a step in a task. With `url` the browser is opened at that address before it is shown, and a shown browser is sent there in place, unless a run is working in it. With none, a browser that was closed reopens where it was, and one that was nowhere yet opens at a start page with one box, for an address or a search (on DuckDuckGo), since a page shown as a picture has no address bar. `action: hide` shows it no more and leaves it open; `action: quit` closes the browser and remembers where it was |
| `browse_screenshot` | 0 | Opens a page in a browser of its own, not shown and closed after, and returns a screenshot as a file, with its title and final URL |

A run serves one session, so it holds one browser: it stays open after
a call, and a follow-up in the same session continues where the last
call stopped. Chromium is most of a run's memory, so a browser that
nobody uses is closed: a shown one after 30 minutes
(`DECENTAI_BROWSER_SHOWN_SECONDS`, 1800), a hidden one after three
(`DECENTAI_BROWSER_IDLE_SECONDS`, 180). The pictures of a shown browser
tell the runtime that the run is there; for a hidden one the run asks
its runtime to wait for it as long as the browser is kept. Where it was
and what the last call did are kept while the run lives, and the next
call opens a browser there, signed in by the site's session.

What the run is given: 1,024 MiB of memory (Chromium's renderer and
browser processes, with the run's `/tmp` and `/dev/shm`, which count
against it), one CPU, and 256 processes and threads (Chromium starts a
few dozen).

## The moments that are the person's

- **A sign-in, in whatever shape the site gives it.** An email on one
  page and the password on the next, a company number beside both, a
  PIN, a code: on each page the model names the fields that take the
  person's own values, and the site's sign-in (a `logins` secret, kept
  under the site's name and the account) is read when one holds them
  all. When none does, a member is asked a question that makes one: the
  site, the account to find it by, and the fields the page wants, the
  password as a secret field; the account a page before gave is filled
  in already, so one secret holds the whole sign-in. A field is named
  by what the form says it is (a password input, the form's own marking
  of a user name or a one-time code) or by what the model says it is,
  never by the words on the page, which are in any language. A code is
  asked each time, as a question with a secret field, and never kept.
  The values reach the page and nothing else: not the model's prompt,
  not the history.
- **A press that cannot be taken back.** Before a button is pressed or
  a form sent by POST, a second model call — the judge
  (`tools/judge.py`) — is shown the control, its form and the screen
  around it, and says what the press does: it looks, it changes
  something the person can take back, or it commits. One that commits
  stops for the person's approval (asked as a question: Go ahead or
  Stop), and so does any
  change when they asked only to look. A judge that cannot be read is
  asked once more; then its answer is one that commits. A plain link,
  a search box, a form sent by GET and a choice in a list of no form are
  reads and are not judged. No list of words decides any of this, so it
  holds in every language. Only the agent's own question approves a
  press: a question the model asked on its own does not. The same press
  approved once may be allowed for the rest of the run when it comes
  again (the third "Add to basket"); and a press that only confirms one
  the person just approved on the same site ("Confirm order" after
  "Place order") is not asked again.
- **A page that wants a human.** A CAPTCHA, an approval on the person's
  phone, a sign-in a script may not do: the model sees it and hands the
  browser over — the screen, and a question saying what to do there —
  the agent feeds the person's hand to the page, and continues by
  itself once they have done it and their hand is still; answering Done
  is only a shorter way. A run that got nowhere, and found
  no other way, offers the browser too, once for a page, before it
  gives up.
- **A script.** See above: theirs to allow, each time. An extraction is
  not, unless one was seen to change the page.
- **A new tab.** A page a click opened in a new tab comes to the front:
  it is the page the run reads and the picture on the screen.

## What it keeps

- **Sessions** (`session` records, encrypted): a site's cookies and
  stored values after a sign-in, a script, or a member's hand on the
  browser, keyed by domain and account, so the next run skips the form.
- **Site notes** (`notes` records, encrypted, editable by the person), by
  section — signing in, finding things, what to avoid, what the person
  did themselves, and the names the sign-in's fields are saved under —
  the first three rewritten by the model after a run, the other two
  added to; read before the next run on that site.
- **Sign-ins** (`logins` secrets, made by a member's answer): what each
  site's sign-in asks, by field name, under the site's name and the
  account; a one-time code is never kept.
- **Where the browser was**, in the run only: the address the session's
  browser was at when it closed, so the next run or watch in that
  session without an address starts there.

A site's session is kept whole when it fits in 100 KiB, and as its
cookies alone when it does not. The final screenshot of every run, any
file the model chose to download, and `records.json` when the records
are too many, are handed over: each is a file shared with the session's
space, and the agent keeps no record of them.

## Where it may go

Every navigation and every request the page makes is checked: loopback,
private and link-local addresses are refused, so a browser on the host
cannot reach a metadata service or the engine itself.
`DECENTAI_WEB_ALLOW_LOOPBACK=1` is the tests' escape. In the sandbox
the browser is handed the sandbox's network proxy (`HTTPS_PROXY`),
which looks each name up and makes the same check; a page it refused
is said with its reason, read from the proxy's answer.

## What it carries

The package carries Playwright and its driver, pinned in
`requirements.txt`, and Chromium with them, under `app/chromium/`
(`publish/chromium.sh` makes it for each CPU architecture, on the
sandbox's base `python-3.14`): the build Playwright wants, the system
libraries it loads that the base lacks, and fonts. A start command sets
no environment, so the agent points Playwright, the loader and
fontconfig at them itself before Chromium starts (`tools/driver.py`).
Outside a package, in a checkout, Playwright's own install serves
(`playwright install chromium`). Chromium runs without its own sandbox
(`--no-sandbox`: the sandbox it runs in refuses the namespaces it would
make) and keeps its shared memory out of `/dev/shm`
(`--disable-dev-shm-usage`). Each Playwright release wants one browser
build: Playwright 1.59.0 and `chromium-1217` go together. A missing
browser is reported in the run's summary, not hidden. Set
`DECENTAI_BROWSER_HEADLESS=0` to watch it on a host with a screen.

## Tests

`tests/test_browser.py` runs the agent as its own run with a real
Chromium against a loopback shop (`tests/browser_site.py`): a sign-in,
also one over two pages in Arabic, items, a basket, an order button,
and a page that wants a human. The session's model is scripted; the
members are a scripted person who answers the questions — the one that
makes a sign-in a secret among them — and acts on the screen. It also
proves the browser that stays shown, `browse_watch`, a quit browser
resumed where it was, and a person who takes the browser mid-run.
`tests/test_browser_revision.py` proves the judge, the memory, the
looking beneath (a list the shop fetches as data, scripts and
extractions), a new tab, a run that is stuck on a page where nothing
moves, the check of a finish, and a browser closed for want of use.
`tests/test_browser_proxy.py` runs it behind the tests' network proxy,
which refuses a name that resolves inside.
