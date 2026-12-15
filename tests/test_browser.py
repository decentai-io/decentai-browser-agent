"""The Browser agent, run the way production runs it: its own run, a
real Chromium against a loopback shop, the session's model scripted, the
person a scripted member who answers its questions — the one that makes
a site's sign-in a secret among them — and acts on its screen.

What is proven: the sign-in is asked for once and the session reused;
the marks are what the model clicks by; an order stops for approval; a
page that wants a human hands the browser over; what was found comes
back as records; the site's notes are written for next time."""

import asyncio
import json
import os
import re
from pathlib import Path

import pytest


from tests.harness import Chat, ChatSinks, Installed, Records, probe, run
from tests.browser_site import ACCOUNT, PASSWORD, ShopSite


def asked_of(messages):
    """What a model call asks, without the instructions in front of it:
    the runtime takes one text, so a run writes its system text first."""
    from agents.browser.tools import brain, judge

    text = messages[-1]["text"]
    if text.startswith(judge.SYSTEM + "\n\n"):
        return text[len(judge.SYSTEM) + 2:]
    if text.startswith(brain.SYSTEM):
        step = text.find("\n\nSTEP ")
        return text[step + 2:] if step >= 0 else text[len(brain.SYSTEM) + 2:]
    return text


def latest_call(agents):
    """The number of the newest call open in the browser's run."""
    return max(agents["browser"].calls)


@pytest.fixture
def shop():
    os.environ["DECENTAI_WEB_ALLOW_LOOPBACK"] = "1"
    # The program has a home of its own: Playwright is told where this
    # machine keeps its browsers.
    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(Path.home() / ".cache" / "ms-playwright"))
    site = ShopSite().start()
    yield site
    site.stop()


class Shopper:
    """A scripted mind: reads the page the way the model would (the
    element lines) and answers with the action a careful shopper takes
    on this site. It never sees a password."""

    def __init__(self):
        self.prompts = []
        self.pictures = 0
        self.asked_order = False
        self.items_steps = 0
        self.accounts = 0
        self.judged = []
        #: what the judge says of the person's request, for a test
        self.reading_only = False

    def judge(self, text):
        """The judge, scripted: by the control it is shown, as a model
        would read it."""
        control = json.loads(re.search(r"^THE CONTROL: (.*)$", text, re.M).group(1))
        words = str(control.get("text") or control.get("label") or "")
        verdict = ("commits" if "Place order" in words
                   else "changes" if words.startswith("Add ") else "looks")
        self.judged.append((words, verdict))
        return json.dumps({"verdict": verdict, "why": f"It would do what “{words}” says.",
                           "reading_only": self.reading_only})

    async def __call__(self, messages, max_tokens=None, pictures=None):
        text = asked_of(messages)
        # What the model is told is the system text and the step's: the
        # run's goal and notes are in the first, the page in the second.
        self.prompts.append("\n\n".join(m["text"] for m in messages))
        if pictures:
            self.pictures += len(pictures)
        if text.startswith("The person asked a browser agent:"):
            return json.dumps({"read_only": self.reading_only})
        if text.startswith("The goal was:"):
            return '{"done": true, "summary": "The basket shows the 20 kg dumbbell and the order is placed."}'
        if text.startswith("You just finished a run"):
            return "Sign in at /login; the shop lists dumbbells with Add buttons; Place order is on /basket."
        if text.startswith("THE PERSON ASKED:"):
            return self.judge(text)
        page = re.search(r"PAGE: .* — (\S+)", text)
        url = page.group(1) if page else ""
        marks = {m.group(2): int(m.group(1))
                 for m in re.finditer(r'^\[(\d+)\] [^"\n]*"([^"]*)"', text, re.M)}

        def mark(word):
            return next((n for label, n in marks.items() if word.lower() in label.lower()), None)

        if "Verify you are human" in text.split("PAGE:")[-1]:
            return ('{"thinking": "a check only a person passes", "action": {"do": "handoff", '
                    '"reason": "The page asks to verify that you are human: press the button."}}')
        if mark("Use your password instead"):
            return (f'{{"thinking": "no passkey here; the page offers the password", "action": '
                    f'{{"do": "click", "n": {mark("Use your password instead")}, "effect": "looks"}}}}')
        if url.endswith("/login") or "textbox(password)" in text:
            return ('{"thinking": "a login form", "action": {"do": "login", '
                    f'"username": {mark("Email") or 1}, "password": {marks.get("", 2) if False else mark("Password") or 2}, '
                    f'"submit": {mark("Sign in") or 3}}}}}')
        if "/items" in url:
            # Three steps that leave the page as it is — a page of records
            # in one call, a read, one more record — before the click.
            # The page has not changed for three snapshots, and that is
            # not being stuck.
            self.items_steps += 1
            if self.items_steps == 1:
                return ('{"thinking": "the 20 kg is under 500", "action": {"do": "remember", "records": ['
                        '{"kind": "item", "name": "Adjustable dumbbell 20 kg", "price": 380}, '
                        '{"kind": "item", "name": "Adjustable dumbbell 30 kg", "price": 520}]}}')
            if self.items_steps == 2:
                return '{"thinking": "the whole page", "action": {"do": "read", "n": 0}}'
            if self.items_steps == 3:
                return ('{"thinking": "one more", "action": {"do": "remember", '
                        '"record": {"kind": "item", "name": "Flat dumbbell 15 kg", "price": 140}}}')
            # The page's own words, below the history: a read's result
            # quotes the page as it was, and must not pass for it.
            if "Basket: 0" in text.split("PAGE:")[-1]:
                return f'{{"thinking": "add it", "action": {{"do": "click", "n": {mark("Add Adjustable dumbbell 20")}}}}}'
            return f'{{"thinking": "to the basket", "action": {{"do": "click", "n": {mark("Go to basket")}}}}}'
        if "/basket" in url:
            if not self.asked_order:
                # A cautious model asks on its own, against the rules;
                # the platform's guard must not ask a second time.
                self.asked_order = True
                return ('{"thinking": "check first", "action": {"do": "ask", "question": '
                        '"The basket holds the 20 kg dumbbell at 380. May I click Place order?", '
                        '"choices": ["Approve placing the order", "Do not place the order"]}}')
            return f'{{"thinking": "order it", "action": {{"do": "click", "n": {mark("Place order")}}}}}'
        if "/ordered" in url:
            return '{"thinking": "done", "action": {"do": "finish", "outcome": "done", "summary": "Ordered the 20 kg dumbbell."}}'
        if "Sidra Fitness" in text and "Shop" in marks:
            return f'{{"thinking": "open the shop", "action": {{"do": "click", "n": {marks["Shop"]}}}}}'
        return '{"thinking": "lost", "action": {"do": "finish", "outcome": "failed", "summary": "Could not find the shop."}}'


#: The words of a hand-over, of a watch, and of a run that paused for a
#: member who acted on its screen.
HANDED = "Please do it on the screen"
#: What a question would have to say to be about a shown browser or a hand on it: none is asked.
WATCHED = "hide"
PAUSED = "the run waits"


class Person:
    """The scripted person: gives the sign-in once, as the question that
    makes it a secret, approves the order, presses the human check when
    handed the browser. A browser shown to them, or their hand on it
    while a run works, asks them nothing."""

    def __init__(self, shop):
        self.shop = shop
        self.asked = []
        self.logins_given = 0

    async def form(self, kind, asked):
        self.logins_given += 1
        assert kind == "logins" and asked["fields"] == ["site", "username", "password"], asked
        assert set(asked["given"]) == {"site"}, asked
        return {"username": ACCOUNT, "password": PASSWORD}

    async def ask(self, question, choices, expects):
        self.asked.append(question)
        if choices and "Approve placing the order" in choices:
            return "Approve placing the order"
        if HANDED in question:
            # The person does the human check themselves — here, by the
            # site's own door, which is what a click on the screen does.
            import urllib.request
            # The person's own browser, which no proxy stands in front of.
            person = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            person.open(f"{self.shop.url}/human", data=b"").read()
            return "Done"
        return "Go ahead"


async def _progress(text):
    """The agent's own lines, printed so a slow run can be followed
    with -s."""
    print(f"  [browser] {text}", flush=True)


def make(shop, provider=None):
    provider = provider or Records()
    mind = Shopper()
    person = Person(shop)
    executor = Chat(provider, ChatSinks(llm=mind, ask=person.ask, form=person.form, progress=_progress))
    return executor, provider, mind, person


def browse(agents, executor, goal, url, **inputs):
    return run(executor.invoke(agents["browser"], "browse_run",
                               {"goal": goal, "start_url": url, **inputs}, chat_level=2))


def another_session(agents):
    """The agent as another session has it: a run of its own."""
    return Installed(agents["browser"].folder)


def showing(agents, seen):
    """A progress sink that keeps the lines, and the number of the call
    that shows the browser: the newest open when it says so."""
    async def progress(text):
        await _progress(text)
        seen.setdefault("progress", []).append(text)
        if text == "Showing the browser":
            seen["call_id"] = latest_call(agents)
    return progress


async def hidden(agent, executor):
    """The shown browser told to hide, as the model does when a member asks: what that call gives."""
    told, status = await executor.invoke(agent, "browse_watch", {"action": "hide"}, chat_level=2)
    assert status == "success" and told["outcome"] == "closed" and "hidden" in told["summary"], told
    return told


def touch(agent, events):
    """What a member does on a run's screen, written to the run as one line: a call need not be open."""
    agent.send({"input": events})


def pressed(key, **more):
    return [{"type": "key", "action": "down", "key": key, **more}, {"type": "key", "action": "up", "key": key, **more}]


def typed(text):
    return [{"type": "text", "text": text}]


class Opener(Shopper):
    """A mind that only opens the page it was sent to: the browser is
    then where a member goes on from."""

    async def __call__(self, messages, max_tokens=None, pictures=None):
        if asked_of(messages).startswith("STEP "):
            self.prompts.append(messages[-1]["text"])
            return '{"actions": [{"do": "finish", "outcome": "done", "summary": "Opened.", "evidence": "Sidra Fitness"}]}'
        return await super().__call__(messages, max_tokens=max_tokens, pictures=pictures)


async def opened_at(agents, executor, url):
    """The session's browser, left by a run at ``url``."""
    mind = executor.sinks.llm
    executor.sinks.llm = Opener()
    try:
        return await executor.invoke(agents["browser"], "browse_run", {"goal": "Open the shop", "start_url": url},
                                     chat_level=2)
    finally:
        executor.sinks.llm = mind


class TestPasskey:
    def test_a_passkey_request_is_refused_at_once(self, shop):
        """The person signed in by hand on the screen and Microsoft
        sent them to a passkey page that waited for ever: a passkey
        request in a browser with no authenticator never answers, and
        no run was there to take the way back. The browser refuses the
        request the way a person pressing Cancel does, and the page
        offers its other way in — whoever drives."""
        pytest.importorskip("playwright")
        from agents.browser.tools.driver import Driver

        async def visit():
            driver = Driver()
            try:
                await driver.start()
                # By name: a passkey is never asked of a bare address.
                await driver.goto(shop.url.replace("127.0.0.1", "localhost") + "/passkey")
                await driver.page.wait_for_selector("text=Use your password instead", timeout=15000)
                available = await driver.page.evaluate(
                    "PublicKeyCredential.isUserVerifyingPlatformAuthenticatorAvailable()")
                return await driver.read(), available
            finally:
                await driver.stop()

        words, available = run(visit())
        assert "NotAllowedError" in words
        assert available is False


class SignerIn(Shopper):
    """A scripted mind that signs in the way the prompt asks: on every
    page that shows fields for the person's own values, it names them
    by their marks — and says what a field is only where the form
    itself does not."""

    def __init__(self, named=None):
        super().__init__()
        self.named = named or {}

    async def __call__(self, messages, max_tokens=None, pictures=None):
        text = asked_of(messages)
        page = text.split("OUTLINE:")[-1]
        inputs = re.findall(r'^\[(\d+)\] (textbox)[^"\n]*"([^"]*)"', page, re.M)
        if inputs and text.startswith("STEP "):
            self.prompts.append("\n\n".join(m["text"] for m in messages))
            fields = []
            for n, _kind, words in inputs:
                said = {"n": int(n)}
                said.update(next((v for k, v in self.named.items() if k in words), {}))
                fields.append(said)
            return json.dumps({"thinking": "the person's own values",
                               "action": {"do": "login", "fields": fields}})
        return await super().__call__(messages, max_tokens=max_tokens, pictures=pictures)


class Vault:
    """The person's own values for the shop, given field by field as a
    question that makes a secret asks for them, and a record of each
    asking: the fields the run did not know already."""

    def __init__(self, **held):
        self.held = {"username": ACCOUNT, "password": PASSWORD, **held}
        self.asked = []

    async def form(self, kind, asked):
        assert kind == "logins" and asked["fields"][0] == "site" and "site" in asked["given"], asked
        wanted = [name for name in asked["fields"] if name not in asked["given"]]
        self.asked.append(wanted)
        return {name: self.held[name] for name in wanted if name in self.held}

    async def ask(self, question, choices, expects):
        return "Approve placing the order" if choices and "Approve placing the order" in choices \
            else "Go ahead"


class TestSigningIn:
    def signer(self, mind, vault):
        provider = Records()
        executor = Chat(provider, ChatSinks(llm=mind, ask=vault.ask, form=vault.form, progress=_progress))
        return executor, provider

    def test_a_field_is_named_by_what_the_form_says_it_is(self):
        """Not by its words, which are in any language: a password
        input is the password, a field the form marks as the user name
        is the username, a code is asked every time; anything else is
        kept under the form's own name for it, unless the model said
        what it is."""
        from agents.browser.tools import guards

        def field(element, **said):
            return guards.field_of({"n": 1, "tag": "input", **element}, said)

        assert field({"type": "password", "label": "كلمة المرور"}) == {
            "n": 1, "name": "password", "label": "كلمة المرور", "secret": True, "once": False}
        assert field({"type": "email", "name": "f1"})["name"] == "username"
        assert field({"type": "text", "autocomplete": "section-a username"})["name"] == "username"
        code = field({"type": "text", "autocomplete": "one-time-code", "name": "c"})
        assert (code["name"], code["secret"], code["once"]) == ("otp", True, True)
        assert field({"type": "text", "name": "Org-ID"})["name"] == "org_id"
        assert field({"type": "text", "name": "org"}, name="Company ID", label="Company number") == {
            "n": 1, "name": "company_id", "label": "Company number", "secret": False, "once": False}
        assert field({"type": "text", "name": "7x"})["name"] == "f_7x"
        assert field({"type": "text"})["name"] == "field_1"

    def test_a_sign_in_over_two_pages_in_another_language(self, agents, shop):
        """Atlassian's sign-in asks for the email on one page and the
        password on the next. The login step wanted both on one page,
        did nothing three times, and the run ended at the first page.
        Each page is asked for what it shows — here in Arabic, with
        nothing a list of English words would know."""
        shop.two_step = True
        mind, vault = SignerIn(), Vault()
        executor, provider = self.signer(mind, vault)
        result, status = browse(agents, executor, "Put the dumbbell under 500 in my basket and order it", shop.url)
        assert status == "success" and result["outcome"] == "done", result
        # The second page's question keeps the account the first one
        # gave, so one secret holds the whole sign-in: the name to find
        # it by in its keys, the password in its values.
        assert vault.asked == [["username"], ["password"]]
        whole = [kept for kept in provider.secrets["logins"].values() if "password" in kept["values"]]
        assert [kept["keys"]["username"] for kept in whole] == [ACCOUNT]
        assert shop.logins == [ACCOUNT] and shop.orders == [["d20"]]
        # What was filled is nobody's but the page's.
        assert not any(PASSWORD in p or ACCOUNT in p for p in mind.prompts)
        [notes] = [row["values"]["notes"] for row in provider.data["notes"].values()]
        assert "NAMES OF THE SIGN-IN FIELDS" in notes and "username = " in notes and "password = " in notes

    def test_a_form_that_asks_for_more_than_a_login(self, agents, shop):
        """A company number beside the email and the password: three
        fields on one page, one of them named by the model because the
        form's own name for it says little."""
        from tests.browser_site import COMPANY

        shop.company_field = True
        mind = SignerIn(named={"Company": {"name": "company_id", "label": "Company number"}})
        vault = Vault(company_id=COMPANY)
        executor, provider = self.signer(mind, vault)
        result, status = browse(agents, executor, "Put the dumbbell under 500 in my basket and order it", shop.url)
        assert status == "success" and result["outcome"] == "done", result
        assert vault.asked == [["company_id", "username", "password"]]
        [kept] = provider.secrets["logins"].values()
        assert set(kept["keys"]) == {"site", "username"} and set(kept["values"]) == {"company_id", "password"}
        assert shop.logins == [ACCOUNT] and shop.orders == [["d20"]]
        assert not any(COMPANY in p for p in mind.prompts)


class TestAPageOnItsWay:
    def test_a_page_being_replaced_is_waited_for_and_read_again(self):
        """A sign-in form posts and the site redirects to the next page.
        The click's wait can end on the old page before the redirect
        starts, so the snapshot meets a page being replaced, which
        cannot be read. That happened in CI: the model was shown no
        fields on the password page and gave up. The driver waits for
        the new page and reads it again."""
        from agents.browser.tools.driver import Driver

        class Replacing:
            url = "http://shop.test/login/password"

            def __init__(self, fails):
                self.fails, self.reads = fails, 0

            async def evaluate(self, script, *args):
                if "MutationObserver" in script:
                    return 0  # waiting for the page to be quiet
                self.reads += 1
                if self.reads <= self.fails:
                    raise RuntimeError("Execution context was destroyed, "
                                       "most likely because of a navigation")
                return {"elements": [{"n": 1, "tag": "input", "type": "password"}],
                        "outline": '[1] textbox(password) "Password"', "frames": [], "scroll": [0, 0, 800]}

            async def screenshot(self, **_):
                return b"jpeg"

            async def title(self):
                return "Sign in"

            async def wait_for_load_state(self, *_args, **_kw):
                return None

        driver = Driver()
        driver.page = Replacing(fails=1)
        shot = asyncio.run(driver.snapshot())
        assert driver.page.reads == 2
        assert [e["type"] for e in shot.elements] == ["password"]

        # A page that never becomes readable is said to be unreadable,
        # after a bounded number of tries — not waited on for ever.
        driver.page = Replacing(fails=99)
        shot = asyncio.run(driver.snapshot())
        assert shot.elements == [] and "could not be read" in shot.text
        assert driver.page.reads == 3


class TestAnUnreadableAnswer:
    def test_a_cut_reply_is_an_invalid_action_that_says_so(self):
        """A reply the model's token cap cut short becomes an invalid
        action marked cut, and the run's line and feedback say it in
        words."""
        from agents.browser.tools.brain import Brain
        from agents.browser.tools.browse_tool import _Run

        class Cut(str):
            cut = True

        class Mind:
            async def model(self, prompt, system=None, max_tokens=None, pictures=None, effort=None):
                assert max_tokens is None and effort == "low"
                return Cut('{"actions": [{"do": "remem')

        class Call:
            model = Mind().model

        class Page:
            url, title, text, image, elements, tabs, scroll = "https://x.example/", "", "", b"", [], [], (0, 0, 0)
            outline, cut, more = "", False, 0

        [action] = run(Brain(Call()).decide("goal", Page(), 1, 10, []))["actions"]
        assert action["do"] == "invalid" and action["cut"] is True
        assert _Run._line(action, Page()) == "the model's answer was cut off before it ended"
        assert _Run._line({"do": "invalid"}, Page()) == "the model's answer could not be read"

    def test_three_unreadable_answers_end_the_run(self, agents, shop):
        """A model that answers prose three times in a row ends the run
        as failed, with the reason, instead of spending the budget."""
        provider = Records()

        async def mumbling(messages, max_tokens=None, pictures=None):
            return "I would click the shop link, I think."

        person = Person(shop)
        executor = Chat(provider, ChatSinks(llm=mumbling, ask=person.ask, form=person.form, progress=_progress))
        result, status = browse(agents, executor, "Buy a dumbbell", shop.url, max_steps=30)
        assert status == "success", result
        assert result["outcome"] == "failed"
        assert "could not be read" in result["summary"]
        # What the model wrote last is in the summary, whole: it is how the fault is found.
        assert result["summary"].endswith("The last one, whole: I would click the shop link, I think.")
        assert result["steps"] == 3

    def test_two_refusals_end_the_run_and_are_said_as_refusals(self, agents, shop):
        """A model whose provider refuses to answer (its content filter)
        is told so once, with what to do instead; a second refusal in a
        row ends the run, said as that and not as an unreadable answer."""
        provider, prompts = Records(), []

        async def refusing(messages, max_tokens=None, pictures=None):
            prompts.append(messages[-1]["text"])
            if "Did the person ask ONLY to look" in prompts[-1]:
                return '{"read_only": true}'
            return "", "refusal"

        person = Person(shop)
        executor = Chat(provider, ChatSinks(llm=refusing, ask=person.ask, form=person.form, progress=_progress))
        result, status = browse(agents, executor, "Copy the shop's terms, word for word", shop.url, max_steps=30)
        assert status == "success", result
        assert result["outcome"] == "failed" and "refused to answer" in result["summary"]
        assert "could not be read" not in result["summary"]
        assert any("extract with keep true copies them" in prompt for prompt in prompts)

    def test_an_answer_is_read_with_why_it_stopped(self):
        """The runtime's answer says how the model's words ended. No
        words at all is a refusal, also from a runtime that gives an
        empty text for one."""
        from standard.call import Call

        class Program:
            screen = None

            def __init__(self, answer):
                self.answer = answer

            async def ask(self, asked_for, data):
                return self.answer

        def said(answer):
            return run(Call(Program(answer), 1, "browse_run", {}).model("Go on"))

        whole, cut, none = said({"text": "Yes.", "end": "finished"}), said({"text": "Ye", "end": "length"}), said(
            {"text": ""})
        assert (whole, whole.cut, whole.refused) == ("Yes.", False, False)
        assert (cut, cut.cut, cut.refused) == ("Ye", True, False)
        assert (none, none.cut, none.refused) == ("", False, True)
        assert said({"text": "Yes."}).stop == "end"  # a runtime that says no end


class TestCircling:
    def test_alternating_and_repeated_actions_are_seen_as_circles(self):
        from agents.browser.tools.brain import Brain

        down, up = {"action": "scroll direction='down'"}, {"action": "scroll direction='up'"}
        assert Brain.circling([down, up] * 3) == "scroll direction='down' / scroll direction='up'"
        assert Brain.circling([down] * 6) == "scroll direction='down'"
        assert Brain.circling([down, up] * 2) == ""
        assert Brain.circling([down, up, down, {"action": "read"}, down, up]) == ""


class TestThePackage:
    def test_the_run_finds_every_declared_function(self, agents):
        agent = agents["browser"]
        assert probe(agent) == []

    def test_a_screenshot_is_a_file(self, agents, shop):
        executor, provider, _, _ = make(shop)
        result, status = run(executor.invoke(agents["browser"], "browse_screenshot",
                                             {"url": shop.url}, chat_level=2))
        assert status == "success", result
        assert result["title"] == "Sidra Fitness" and result["file_ref"]
        stored = executor.files[result["file_ref"]]
        assert stored["name"].startswith("screenshot-") and stored["content"][:2] == b"\xff\xd8"


class TestShopping:
    def test_a_login_the_marks_an_approval_and_a_record(self, agents, shop):
        executor, provider, mind, person = make(shop)
        result, status = browse(agents, executor, "Put the dumbbell under 500 in my basket and order it", shop.url)
        assert status == "success", result
        assert result["outcome"] == "done", result
        # The person typed nothing into the page: their answer to the
        # question that makes a secret gave the sign-in, once.
        assert person.logins_given == 1 and shop.logins == [ACCOUNT]
        [kept] = provider.secrets["logins"].values()
        assert kept["keys"] == {"site": shop.url.split("//")[1], "username": ACCOUNT}
        assert kept["values"] == {"password": PASSWORD}
        # The order stopped for approval on the agent's own question,
        # which says what the press does. The mind had asked on its own
        # first, against the rules: its question approves nothing,
        # whatever the answer's words.
        asked = [q for q in person.asked if "Place order" in q]
        assert asked[0] == "The basket holds the 20 kg dumbbell at 380. May I click Place order?"
        assert len(asked) == 2 and asked[1].startswith("About to press “Place order” on ")
        assert "It would do what “Place order” says." in asked[1]
        assert result["approvals"] == ["Place order"]
        # Judged: what was pressed, not what was followed. A plain link
        # is a read by the protocol's rule.
        assert ("Place order", "commits") in mind.judged
        assert not any(words == "Shop" for words, _ in mind.judged)
        assert shop.orders == [["d20"]]
        # What was found came back as a record. The model read the
        # outline, with a picture only at a page's first look.
        assert [r["name"] for r in result["records"]] == [
            "Adjustable dumbbell 20 kg", "Adjustable dumbbell 30 kg", "Flat dumbbell 15 kg"]
        assert 1 <= mind.pictures < result["steps"]
        # The run's figures came back with it: three questions (the
        # sign-in, the mind's own, the approval), and each action was
        # shown as the run's progress.
        assert result["figures"]["steps"] == result["steps"] and result["figures"]["model_calls"] >= result["steps"]
        assert result["figures"]["cards"] == 3
        assert any(line.startswith("click [") for line in executor.progress)
        assert result["final_url"].endswith("/ordered") and result["file_ref"] in executor.files
        # The browser was shown on the screen, a picture at a time, and
        # stays shown when the run is done: nothing closed it.
        assert executor.screens and None not in executor.screens
        assert all(screen["width"] == 1280 and screen["height"] == 800 for screen in executor.screens)
        # ...and as a table, told in words.
        [table] = [said["text"] for said in executor.said if said.get("text", "").startswith("**What was found**")]
        assert len([line for line in table.splitlines() if line.startswith("| ")]) == 1 + 3
        # The session and the site's notes are kept for next time.
        [session] = provider.data["session"].values()
        assert session["keys"]["account"] == ACCOUNT and session["values"]["state"]["cookies"]
        [notes] = provider.data["notes"].values()
        assert "Place order" in notes["values"]["notes"]

    def test_the_next_call_of_a_session_continues_in_the_open_browser(self, agents, shop):
        """The browser stays open after a call; a follow-up in the same
        session, without a start_url, finds the page the last call left
        — no new browser, no new sign-in. Another session, a run of its
        own, never sees it, and without a start_url has nowhere to
        begin. The browser lives in the session's run, so this is
        judged by what the calls report, not by looking inside."""
        executor, provider, mind, person = make(shop)
        other = Chat(provider, ChatSinks(llm=mind, ask=person.ask, form=person.form, progress=_progress))

        async def scenario():
            first = await executor.invoke(agents["browser"], "browse_run", {
                "goal": "Put the dumbbell under 500 in my basket and order it",
                "start_url": shop.url}, chat_level=2)
            again = await executor.invoke(agents["browser"], "browse_run", {
                "goal": "Confirm the order went through"}, chat_level=2)
            elsewhere = await other.invoke(another_session(agents), "browse_run", {
                "goal": "Confirm the order went through"}, chat_level=2)
            return first, again, elsewhere

        (first, s1), (again, s2), (elsewhere, s3) = run(scenario())
        assert s1 == "success" and first["outcome"] == "done", first
        assert first["final_url"].endswith("/ordered")
        assert s2 == "success" and again["outcome"] == "done", again
        assert again["final_url"].endswith("/ordered")
        assert person.logins_given == 1 and shop.logins == [ACCOUNT]
        assert any("You continue in the browser" in p for p in mind.prompts)
        assert s3 == "success" and elsewhere["outcome"] == "failed", elsewhere
        assert "start_url" in elsewhere["summary"]
        # Between calls the run asked its runtime to wait for it, so the
        # browser is there for a follow-up.

    def test_the_browser_stays_shown_after_a_run_and_asks_nothing(self, agents, shop):
        """A member said "go to the shop": the run went there and the
        browser closed, though nobody asked for that. A browser a run
        used stays on the screen when the call ends, by the run itself:
        pictures go on, a member's hand reaches the page with no call
        open, and the next run works in it while they watch. Nothing is
        asked of anyone. It goes when a member asks to hide it."""
        executor, provider, mind, person = make(shop)
        browser = agents["browser"]

        async def scenario():
            await opened_at(agents, executor, shop.url)
            asked = len(person.asked)
            await asyncio.sleep(1.5)
            # No call is open, and the screen is.
            assert not browser.calls and executor.screens and executor.screens[-1] is not None
            # Asked for when it is shown already, it is not opened a second time.
            again, _ = await executor.invoke(browser, "browse_watch", {}, chat_level=2)
            assert again["outcome"] == "shown" and "shown already" in again["summary"], again
            # The person goes to the shop's first link by the keyboard.
            touch(browser, pressed("Tab") + pressed("Enter"))
            # Their hand still for a while, what they did is on the
            # site's notes, before any run rewrites them.
            await asyncio.sleep(8.0)
            noted = [row["values"]["notes"] for row in provider.data.get("notes", {}).values()]
            assert len(person.asked) == asked, person.asked
            ran = await executor.invoke(browser, "browse_run", {
                "goal": "Put the dumbbell under 500 in my basket and order it",
                "start_url": shop.url}, chat_level=2)
            await asyncio.sleep(1.0)
            assert executor.screens[-1] is not None, "the browser is still shown after the run"
            closed = await hidden(browser, executor)
            await asyncio.sleep(0.5)
            assert executor.screens[-1] is None, "hidden, the screen is closed"
            unshown, _ = await executor.invoke(browser, "browse_watch", {"action": "hide"}, chat_level=2)
            return closed, ran, noted, unshown

        closed, (ran, s3), noted, unshown = run(scenario())
        assert any("WHAT THE PERSON DID THEMSELVES" in n and "pressed Enter" in n and "the page became " in n
                   for n in noted), noted
        assert s3 == "success" and ran["outcome"] == "done", ran
        assert closed["final_url"].endswith("/ordered"), closed
        assert "stays open" in closed["summary"] and "not shown" in unshown["summary"], (closed, unshown)
        # A shown browser asks the person nothing, and nothing of theirs is waited for before a run works.
        assert not any(WATCHED in q.lower() or "browser is" in q.lower() for q in person.asked), person.asked

    def test_a_browser_that_was_nowhere_opens_at_a_box_for_an_address(self, agents, shop):
        """A browser shown to a person before it went anywhere was a
        white page with no way to say where to go: a page shown as a
        picture has no address bar. It opens at a start page with one
        box; an address typed there, and Enter, is where it goes."""
        executor, provider, mind, person = make(shop)
        fresh = another_session(agents)

        async def scenario():
            shown, status = await executor.invoke(fresh, "browse_watch", {}, chat_level=2)
            assert status == "success" and shown["outcome"] == "shown" and "start page" in shown["summary"], shown
            await asyncio.sleep(1.0)
            # The box has the keyboard from the start: nothing is clicked first.
            touch(fresh, typed(shop.url + "/login") + pressed("Enter"))
            await asyncio.sleep(2.0)
            return await hidden(fresh, executor)

        closed = run(scenario())
        assert closed["final_url"] == shop.url + "/login", closed
        assert not person.asked, person.asked

    def test_a_browser_asked_for_at_an_address_opens_there_before_it_is_shown(self, agents, shop):
        """A member asked for the browser at a site. It was shown
        empty, and they had to say again where to go: the call had no
        way to take an address. With one, the browser is opened there
        first and shown then; a shown browser is sent there the same
        way, and what cannot be opened is said, with the browser shown
        all the same."""
        executor, provider, mind, person = make(shop)
        fresh = another_session(agents)

        async def scenario():
            shown, status = await executor.invoke(fresh, "browse_watch", {"url": shop.url + "/login"}, chat_level=2)
            assert status == "success" and shown["outcome"] == "shown", shown
            assert shown["final_url"] == shop.url + "/login" and "start page" not in shown["summary"], shown
            assert executor.screens and None not in executor.screens, executor.screens
            # Shown already, it is sent to another address in place: the screen never closes.
            again, status = await executor.invoke(fresh, "browse_watch", {"url": shop.url}, chat_level=2)
            assert status == "success" and "shown already" in again["summary"], again
            assert again["final_url"].rstrip("/") == shop.url, again
            # What cannot be opened is said, and the browser stays shown where it was, not on an error page.
            lost, status = await executor.invoke(fresh, "browse_watch", {"url": "http://127.0.0.1:9/"}, chat_level=2)
            assert status == "success" and lost["outcome"] == "shown" and "did not" in lost["summary"], lost
            assert lost["final_url"].rstrip("/") == shop.url, lost
            assert None not in executor.screens, executor.screens
            await hidden(fresh, executor)
            # A browser that was nowhere, sent to what cannot be opened: its start page, not an error page.
            nowhere = another_session(agents)
            empty, status = await executor.invoke(nowhere, "browse_watch", {"url": "http://127.0.0.1:9/"}, chat_level=2)
            assert status == "success" and "did not" in empty["summary"] and "start page" in empty["summary"], empty
            assert empty["final_url"] == "about:blank", empty
            return await hidden(nowhere, executor)

        run(scenario())
        assert not person.asked, person.asked

    def test_a_sign_in_by_hand_outlasts_the_browser(self, agents, shop):
        """The person signed in to Jira by hand on the screen, and the
        browser closed afterwards: the next run opened a fresh browser
        at the login page. What they signed in to is kept when their
        hand is still, or the browser is hidden or closed, so a browser
        that goes later takes nothing."""
        executor, provider, mind, person = make(shop)
        browser = agents["browser"]

        async def scenario():
            await opened_at(agents, executor, shop.url + "/login")
            await asyncio.sleep(1.0)
            touch(browser, pressed("Tab") + typed(ACCOUNT) + pressed("Tab") + typed(PASSWORD) + pressed("Enter"))
            for _ in range(200):
                if shop.logins:
                    break
                await asyncio.sleep(0.05)
            await asyncio.sleep(1.5)
            # The browser goes — closed on purpose here, or with its run
            # elsewhere — and a run opens a fresh one.
            quit_, _ = await executor.invoke(browser, "browse_watch", {"action": "quit"}, chat_level=2)
            ran = await executor.invoke(browser, "browse_run", {
                "goal": "Put the dumbbell under 500 in my basket and order it",
                "start_url": shop.url}, chat_level=2)
            return quit_, ran

        quit_, (ran, s2) = run(scenario())
        assert quit_["outcome"] == "quit" and quit_["final_url"].endswith("/items"), quit_
        kept = [row["keys"]["domain"] for row in provider.data.get("session", {}).values()]
        assert kept, "the sign-in by hand was not kept"
        assert s2 == "success" and ran["outcome"] == "done", ran
        # One sign-in, the person's own; the run asked for none.
        assert shop.logins == [ACCOUNT] and person.logins_given == 0
        # What they typed is nowhere in the notes: the password is named, never written.
        noted = " ".join(row["values"]["notes"] for row in provider.data.get("notes", {}).values())
        assert "entered the password" in noted and PASSWORD not in noted

    def test_a_quit_browser_is_resumed_where_it_was(self, agents, shop):
        """Closing the browser itself remembers where it was; the next
        open in that session starts there, with the site's sign-in."""
        executor, provider, mind, person = make(shop)
        browser = agents["browser"]
        seen = {}
        executor.sinks.progress = showing(agents, seen)

        async def scenario():
            await opened_at(agents, executor, shop.url + "/login")
            quit_ = await executor.invoke(browser, "browse_watch", {"action": "quit"}, chat_level=2)
            await asyncio.sleep(0.5)
            # Closed, the browser is no longer on the screen: none of its pictures is the newest thing shown.
            assert not executor.screens or executor.screens[-1] is None, executor.screens[-1]
            resumed = await executor.invoke(browser, "browse_watch", {}, chat_level=2)
            again = await executor.invoke(browser, "browse_watch", {"action": "quit"}, chat_level=2)
            return quit_, resumed, again

        (quit_, s1), (resumed, s2), (again, s3) = run(scenario())
        assert s1 == "success" and quit_["outcome"] == "quit" and quit_["final_url"].endswith("/login"), quit_
        assert s2 == "success" and resumed["outcome"] == "shown" and resumed["final_url"].endswith("/login"), resumed
        assert any(p.startswith("Resuming at ") for p in seen["progress"])
        assert s3 == "success" and again["outcome"] == "quit", again

    def test_the_next_session_reuses_the_kept_session_and_the_notes(self, agents, shop):
        """Another session opens a browser of its own, signed in by the
        site's session the first one kept, and reads the site's notes."""
        executor, provider, mind, person = make(shop)
        browse(agents, executor, "Order the dumbbell under 500", shop.url)
        assert person.logins_given == 1
        shop.orders.clear()

        again, provider2, mind2, person2 = make(shop, provider)
        result, status = run(again.invoke(another_session(agents), "browse_run", {
            "goal": "Order the dumbbell under 500", "start_url": shop.url}, chat_level=2))
        assert status == "success" and result["outcome"] == "done", result
        # No login asked the second time: the cookie did it.
        assert person2.logins_given == 0 and shop.logins == [ACCOUNT]
        assert any("SITE NOTES" in p for p in mind2.prompts)
        assert shop.orders == [["d20"]]

    def test_a_page_that_wants_a_human_is_handed_over(self, agents, shop):
        shop.captcha_on_items = True
        executor, provider, mind, person = make(shop)
        result, status = browse(agents, executor, "Order the dumbbell under 500", shop.url)
        assert status == "success", result
        assert result["outcome"] == "done", result
        assert result["handoffs"] == 1 and shop.human_checks == 1
        handoff = next(q for q in person.asked if HANDED in q)
        assert "human" in handoff.lower()

    def test_an_invisible_captcha_frame_is_not_a_human_check(self, agents, shop):
        """Real sign-in pages carry a silent risk-check frame. On
        Atlassian the guard read it as a human check and handed the
        person a page with nothing to solve, twice. Only a frame the
        person can see is one."""
        shop.invisible_captcha_on_login = True
        executor, provider, mind, person = make(shop)
        result, status = browse(agents, executor, "Put the dumbbell under 500 in my basket and order it", shop.url)
        assert status == "success" and result["outcome"] == "done", result
        assert result["handoffs"] == 0 and not any(HANDED in q for q in person.asked)
        assert shop.logins == [ACCOUNT]

    def test_a_passkey_prompt_is_passed_by_the_pages_own_way(self, agents, shop):
        """Microsoft's sign-in sent the run to a passkey page, and the
        agent handed the browser to the person, who could do nothing
        there: the authenticator is on their device, not on the host.
        The browser refuses the passkey, the page offers its other way
        in, and the mind takes it — no list of words or addresses
        tells a passkey page from another."""
        shop.passkey_first = True
        executor, provider, mind, person = make(shop)
        result, status = browse(agents, executor, "Put the dumbbell under 500 in my basket and order it", shop.url)
        assert status == "success" and result["outcome"] == "done", result
        assert result["handoffs"] == 0 and not any(HANDED in q for q in person.asked)
        assert shop.logins == [ACCOUNT]
        assert any("click" in a and "Use your password instead" in a
                   for p in mind.prompts for a in re.findall(r"^\d+\. (.*)$", p, re.M))

    def test_the_person_takes_the_browser_mid_run(self, agents, shop):
        """A hand on the screen while the run works pauses it: what they
        do reaches the page, and nothing is asked of them. When their
        hand is still the run goes on by itself, and the model is told
        what they did and to look again."""
        executor, provider, mind, person = make(shop)
        seen = {"taken": False}

        async def progress(text):
            await _progress(text)
            if text.startswith("click [") and not seen["taken"]:
                seen["taken"] = True
                assert await executor.screen_input(latest_call(agents), pressed("Escape") + pressed("Enter"))

        executor.sinks.progress = progress
        result, status = browse(agents, executor, "Put the dumbbell under 500 in my basket and order it", shop.url)
        assert status == "success" and result["outcome"] == "done", result
        assert seen["taken"]
        assert not any(PAUSED in q or "Done" in q for q in person.asked), person.asked
        assert "You have the browser: the run waits while you use it" in executor.progress
        assert "Going on from where you left the browser" in executor.progress
        assert any("took the browser for a while" in p and "pressed Enter" in p
                   for p in mind.prompts), "what the person did reached the model in words"

    def test_a_hand_over_goes_on_by_itself_when_the_person_has_done_it(self, agents, shop):
        """A page that wants a human is handed over with a question that
        says what to do. The person does it and answers nothing: when
        their hand is still the question is taken back and the run goes
        on."""
        shop.captcha_on_items = True
        executor, provider, mind, person = make(shop)
        seen = {"taken_back": False}

        async def ask(question, choices, expects):
            if HANDED not in question:
                return await person.ask(question, choices, expects)
            person.asked.append(question)
            assert choices == ["Done", "Stop"], choices
            import urllib.request
            urllib.request.build_opener(urllib.request.ProxyHandler({})).open(f"{shop.url}/human", data=b"").read()
            # Their hand on the screen, and then nothing: no answer comes.
            await executor.screen_input(latest_call(agents), pressed("Shift"))
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                seen["taken_back"] = True
                raise

        executor.sinks.ask = ask
        result, status = browse(agents, executor, "Order the dumbbell under 500", shop.url)
        assert status == "success" and result["outcome"] == "done", result
        assert result["handoffs"] == 1 and shop.human_checks == 1
        assert seen["taken_back"], "the question was not taken back"

    def test_a_refused_approval_stops_the_run(self, agents, shop):
        executor, provider, mind, person = make(shop)

        async def refuse(question, choices, expects):
            person.asked.append(question)
            return "Stop"
        executor.sinks.ask = refuse
        result, status = browse(agents, executor, "Order the dumbbell under 500", shop.url)
        assert status == "success" and result["outcome"] == "stopped_by_person", result
        assert "Place order" in result["summary"] and shop.orders == []

    def test_a_private_address_is_refused_before_the_browser_goes_there(self, agents, shop):
        """The tests' loopback escape permits loopback and nothing else;
        a link-local address — the cloud metadata service — is refused
        whatever the environment says."""
        executor, provider, mind, person = make(shop)
        result, status = browse(agents, executor, "Read the instance metadata",
                                "http://169.254.169.254/latest/meta-data", max_steps=2)
        assert status == "success" and result["outcome"] == "failed", result
        assert "private network address" in result["summary"]
