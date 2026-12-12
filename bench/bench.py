"""The browser agent's benchmark: the same tasks, each in a session of its own, on a DecentAI engine.

    DECENTAI_URL=https://decentai.example DECENTAI_KEY=<an API key> DECENTAI_ORGANIZATION=<id> \
    DECENTAI_SPACE=<id> python bench/bench.py <label> [task ...]

The space has the Browser agent, and the key's member is in it with the permission to approve. For each task, a new
session of the space is started with the task's goal and address, word for word, for its assistant to give the
Browser agent's `browse_run`. Whatever waits for a member is answered the same way, as a member who allows
everything would: every call allowed, a choice that isn't a refusal, "Done" where a member is to act. A socket
follows each session while it runs, as a browser tab does, so the engine notifies nobody for it.

What is kept, per task, in bench/results/<label>.jsonl: the run's outcome, summary, steps and figures as the agent
gave them, the run's time from the call to its answer, the wall time from the session's start to its rest, and
everything that waited for a member, by kind (a request to approve, a question). What the models used is read
apart, for the organization, with `api:usage:list`.
"""

from __future__ import annotations

import json
import os
import ssl
import sys
import threading
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path

BASE = os.environ.get("DECENTAI_URL", "https://decentai.net").rstrip("/")
KEY = os.environ["DECENTAI_KEY"]
ORGANIZATION = os.environ["DECENTAI_ORGANIZATION"]
SPACE = os.environ["DECENTAI_SPACE"]
CTX = ssl.create_default_context()
HERE = Path(__file__).resolve().parent

TASKS = json.loads((HERE / "tasks.json").read_text(encoding="utf-8"))
#: How long one task may take before it is given up on.
LIMIT_SECONDS = 900
#: The words of a choice that refuses: a member who allows everything picks another.
REFUSALS = ("don", "no ", "no,", "cancel", "stop", "close")


class Refused(Exception):
    pass


def call(endpoint: str, data: dict | None = None, timeout: int = 40) -> dict:
    """One request of a user, as the api node takes it: `POST /api`, answered 200 or 400 with an `error`."""
    body = json.dumps({"id": uuid.uuid4().hex[:12], "endpoint": endpoint,
                       "data": {"organization": ORGANIZATION, **(data or {})}}).encode()
    request = urllib.request.Request(BASE + "/api", body, method="POST", headers={
        "Content-Type": "application/json", "Authorization": f"Bearer {KEY}"})
    try:
        with urllib.request.urlopen(request, timeout=timeout, context=CTX) as answer:
            said = json.loads(answer.read())
    except urllib.error.HTTPError as error:
        said = json.loads(error.read() or b"{}")
    if said.get("status", 200) != 200 or "error" in said:
        raise Refused(f"{endpoint}: {said.get('error')}: {said.get('detail')}")
    return said.get("data") or {}


def answer_for(waiting: dict) -> tuple[str, dict]:
    """The same answer every time: every call allowed, a choice that isn't a refusal, words that leave it to the
    agent. A question that makes a secret is left to wait: the bench types in no secret."""
    if waiting.get("calls"):
        calls = [{"call": c["call"], "answer": "yes"} for c in waiting["calls"] if not c.get("answer")]
        return "api:calls:answer", {"id": waiting["id"], "calls": calls}
    if waiting.get("secret") is not None:
        return "", {}
    answer = {}
    for field in waiting.get("fields") or []:
        options = field.get("options") or []
        if field["type"] == "select":
            answer[field["id"]] = next((o for o in options if not o.lower().startswith(REFUSALS)), options[0])
        elif field["type"] == "select_many":
            answer[field["id"]] = [o for o in options if not o.lower().startswith(REFUSALS)][:1] or options[:1]
        elif field["type"] == "string":
            answer[field["id"]] = "Choose what fits the goal best."
        elif field.get("required"):
            return "", {}  # a file or a secret: the bench has none to give
    return "api:questions:answer", {"id": waiting["id"], "answer": answer}


def follow(session: str, stop: threading.Event) -> None:
    """A socket that follows the session, held open as a member's tab would be."""
    from websockets.sync.client import connect
    address = BASE.replace("https://", "wss://").replace("http://", "ws://") + "/ws"
    while not stop.is_set():
        try:
            with connect(address, open_timeout=10, ssl=CTX if address.startswith("wss") else None) as socket:
                socket.send(json.dumps({"authorization": f"Bearer {KEY}", "id": uuid.uuid4().hex[:12],
                                        "endpoint": "api:sessions:follow",
                                        "data": {"organization": ORGANIZATION, "id": session}}))
                while not stop.is_set():
                    try:
                        socket.recv(timeout=5)
                    except TimeoutError:
                        continue
        except Exception:
            time.sleep(1)


def seconds_between(start: str | None, end: str | None) -> float | None:
    try:
        read = lambda at: datetime.fromisoformat(at.replace("Z", "+00:00"))
        return round((read(end) - read(start)).total_seconds(), 1)
    except (AttributeError, TypeError, ValueError):
        return None


def one(task: dict, label: str) -> dict:
    text = (f"Use the Browser agent's browse_run once, with start_url {task['url']} and this goal, word for word: "
            f"{task['goal']}\nDo nothing else; when it ends, tell me its outcome in one sentence.")
    began = time.time()
    session = call("api:sessions:start", {"space": SPACE, "text": text, "files": [],
                                          "name": f"Browser bench {label} {task['id']}"})["id"]
    stop = threading.Event()
    threading.Thread(target=follow, args=(session, stop), daemon=True).start()
    after, waited, answered = None, [], set()
    browse: dict = {}  # the call of browse_run: its id, when it was asked, its answer and when
    status = ""
    while time.time() - began < LIMIT_SECONDS:
        read = call("api:sessions:read", {"id": session, **({"after": after} if after else {})})
        status = read["session"].get("status", "")
        for event in read.get("events", []):
            after, data = event["id"], event.get("data") or {}
            for asked in data.get("calls") or []:
                if (asked.get("arguments") or {}).get("function") == "browse_run" and not browse:
                    browse = {"id": asked["id"], "asked_at": event.get("time")}
            if browse and data.get("call") == browse["id"] and ("outputs" in data or "error" in data):
                browse.update(answer=data, answered_at=event.get("time"))
        for waiting in call("api:questions:list", {"space": SPACE}).get("questions", []):
            if waiting.get("session") != session or waiting["id"] in answered:
                continue
            endpoint, asked = answer_for(waiting)
            answered.add(waiting["id"])
            waited.append({"kind": "approve" if waiting.get("calls") else "question",
                           "what": str(waiting.get("text") or [c["call"] for c in waiting.get("calls") or []])[:160],
                           "answered": bool(endpoint), "after_s": round(time.time() - began, 1)})
            if endpoint:
                try:
                    call(endpoint, asked)
                except Refused as refused:
                    waited[-1]["refused"] = str(refused)
        if browse.get("answer") and status in ("at rest", "done"):
            break
        if not read.get("more"):
            time.sleep(1)
    stop.set()
    answer = browse.get("answer") or {}
    output = answer.get("outputs") or {}
    return {"label": label, "task": task["id"], "session": session, "status": status,
            "error": answer.get("error"), "outcome": output.get("outcome"),
            "summary": str(output.get("summary") or "")[:400], "steps": output.get("steps"),
            "figures": output.get("figures"), "records": len(output.get("records") or []),
            "run_seconds": seconds_between(browse.get("asked_at"), browse.get("answered_at")),
            "wall_seconds": round(time.time() - began, 1), "waited": waited, "called": bool(browse)}


def main() -> None:
    label = sys.argv[1]
    wanted = set(sys.argv[2:])
    out = HERE / "results" / f"{label}.jsonl"
    out.parent.mkdir(exist_ok=True)
    for task in TASKS:
        if wanted and task["id"] not in wanted:
            continue
        row = one(task, label)
        with out.open("a", encoding="utf-8") as kept:
            kept.write(json.dumps(row, ensure_ascii=False) + "\n")
        print(json.dumps({k: row[k] for k in ("task", "status", "outcome", "steps", "run_seconds", "wall_seconds")}
                         | {"waited": len(row["waited"])}), flush=True)


if __name__ == "__main__":
    main()
