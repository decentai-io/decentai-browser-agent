"""An agent's program: the lines a run and its runtime write to each other (decentai docs/7-runtime/09-calls-and-runs.md
and 10-what-a-run-asks-for.md). It runs each call as a task on one loop of the agent's own, stops a call at once
when told to, and hands each answer to one of its asks back to the one waiting.

    in   {"call": 7, "function": "forecast", "inputs": {"city": "Doha"}}
    out  {"call": 7, "outputs": {"summary": "Sunny, 31°C"}}            or {"call": 7, "error": "No such city."}
    in   {"call": 7, "stop": true}
    out  {"ask": 1, "for": "records:read", "data": {"kind": "note", "id": "…"}}
    in   {"ask": 1, "data": {…}}                                        or {"ask": 1, "error": "…", "detail": "…"}
    out  {"ask": 1, "stop": true}                                       a question taken back
    in   {"input": [{"type": "pointer", …}]}                            what a member did on the run's screen
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import itertools
import json
import logging
import os
import sys
import threading
from concurrent.futures import Future
from typing import Any

from .agent import AgentBase, ResourceDenied
from .call import Call, Screen

log = logging.getLogger("standard")


class Program:
    MAX_LINE_BYTES = 128 * 1024  # a line, not counting its newline

    def __init__(self, manifest: dict[str, Any]):
        self.manifest = manifest
        self.functions = {f["id"]: f for f in manifest["functions"]}
        self.out, sys.stdout = sys.stdout, sys.stderr  # standard output carries lines only
        self.writing = threading.Lock()
        self.numbers = itertools.count(1)
        #: The calls open, by their number: (call, its task). The asks open, by their number: the future of each.
        self.running: dict[int, tuple[Call, Future]] = {}
        self.waiting: dict[int, asyncio.Future] = {}
        self.screen = Screen(self)
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True, name="agent").start()

    def run(self) -> None:
        """Every line, until standard input closes."""
        logging.basicConfig(stream=sys.stderr, level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
        self.agent = self.made()
        for line in sys.stdin:
            try:
                said = json.loads(line)
            except ValueError:
                log.warning("a line that isn't JSON was dropped")
                continue
            if isinstance(said, dict):
                self.heard(said)
        self.ended()

    def made(self) -> AgentBase:
        """The agent of agents/<agent_id>/agent.py, each function of the manifest found among its tools' methods."""
        module = importlib.import_module(f"agents.{self.manifest['agent_id']}.agent")
        found = [kind for kind in vars(module).values() if isinstance(kind, type) and issubclass(kind, AgentBase)
                 and kind.__module__ == module.__name__]
        agent = found[0]()
        missing = [function for function in self.functions if agent.function(function) is None]
        if missing:
            raise LookupError(f"no method for {', '.join(missing)}")
        return agent

    def heard(self, said: dict[str, Any]) -> None:
        number = said.get("call")
        if type(number) is int and said.get("stop") is True:
            if number in self.running:
                call, task = self.running[number]
                self.answer(call, {"error": "Stopped."})
                task.cancel()
        elif type(number) is int and isinstance(said.get("function"), str):
            function = said["function"]
            if function not in self.functions:
                self.send({"call": number, "error": f"This agent has no function {function}."})
                return
            call = Call(self, number, function, self.defaulted(function, said.get("inputs") or {}))
            self.running[number] = (call, asyncio.run_coroutine_threadsafe(self.served(call), self.loop))
        elif type(said.get("ask")) is int and said["ask"] in self.waiting:
            waiting = self.waiting.pop(said["ask"])
            self.loop.call_soon_threadsafe(lambda: waiting.done() or waiting.set_result(said))
        elif isinstance(said.get("input"), list):
            self.loop.call_soon_threadsafe(self.screen.receive, said["input"])

    def defaulted(self, function: str, inputs: dict[str, Any]) -> dict[str, Any]:
        """The inputs, with the defaults the manifest gives those left out."""
        properties = (self.functions[function].get("inputs") or {}).get("properties") or {}
        return {**{name: p["default"] for name, p in properties.items() if isinstance(p, dict) and "default" in p},
                **inputs}

    async def served(self, call: Call) -> None:
        """A function run: what it gave, or what it raised, as the call's answer. The files that it handed over are
        named in what it gave, under `files`, so that the event that ends the call names them."""
        try:
            found = self.agent.function(call.function)(call)
            found = await found if inspect.isawaitable(found) else found
            output, status = found if isinstance(found, tuple) else (found, "success")
            if status == "success":
                output = output if isinstance(output, dict) else {"result": output}
                if call.files:
                    output = {**output, "files": [*output.get("files", []), *call.files]} \
                        if isinstance(output.get("files", []), list) else {**output, "handed_over": call.files}
                self.answer(call, {"outputs": output})
            else:
                output = output if isinstance(output, dict) else {"error": str(output)}
                extra = {k: v for k, v in output.items() if k not in ("error", "kind")}
                words = str(output.get("error") or "It failed.") + (f" {json.dumps(extra)}" if extra else "")
                self.answer(call, {"error": words})
        except asyncio.CancelledError:
            pass
        except Exception as failed:
            log.exception(f"{call.function} failed")
            self.answer(call, {"error": str(failed) or type(failed).__name__})

    def answer(self, call: Call, answer: dict[str, Any]) -> None:
        """A call's one answer. One too long for a line is an error that says so."""
        if self.running.pop(call.id, None) is None:
            return
        try:
            self.send({"call": call.id, **answer})
        except (TypeError, ValueError) as refused:
            self.send({"call": call.id, "error": f"The answer can't be sent: {refused}"})

    async def ask(self, asked_for: str, data: dict[str, Any]) -> dict[str, Any]:
        """One ask of the run's: its runtime's answer, or ResourceDenied with its words and its error."""
        number = next(self.numbers)
        self.waiting[number] = answered = self.loop.create_future()
        self.send({"ask": number, "for": asked_for, "data": data})
        try:
            said = await answered
        except asyncio.CancelledError:
            if self.waiting.pop(number, None) is not None and asked_for == "question":
                self.send({"ask": number, "stop": True})
            raise
        if "error" in said:
            raise ResourceDenied(str(said.get("detail") or said["error"]), str(said["error"]))
        return said.get("data") if isinstance(said.get("data"), dict) else {}

    def send(self, line: dict[str, Any]) -> None:
        written = json.dumps(line, ensure_ascii=False, separators=(",", ":"))
        size = len(written.encode())
        if size > self.MAX_LINE_BYTES:
            raise ValueError(f"It is {size} bytes, more than a line carries (128 KiB): give less, or hand it over as "
                             f"a file.")
        with self.writing:
            self.out.write(written + "\n")
            self.out.flush()

    def ended(self) -> None:
        """Standard input closed: the calls open stopped, the agent closed, and the program gone."""
        for _, task in list(self.running.values()):
            task.cancel()
        try:
            asyncio.run_coroutine_threadsafe(self.agent.close(), self.loop).result(3)
        except Exception:
            pass
        os._exit(0)
