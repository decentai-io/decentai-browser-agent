"""The runtime's side of an agent's run, for the tests: the program started as a sandbox starts it, in a home of its
own, spoken to in the lines of decentai's docs/7-runtime (09-calls-and-runs.md, 10-what-a-run-asks-for.md). What the
run asks for is answered by fakes of the session's model, its members and the agent's records; its files pass through
a file proxy of the test's own; its connections through a network proxy that opens only the hosts it may reach, each
name found on this host, where the stubs are.

What is checked here is what an agent's code meets: its manifest, the lines, and the runtime's limits. The engine's
own checks are tested with the engine.
"""

from __future__ import annotations

import asyncio
import contextlib
import http.server
import ipaddress
import itertools
import json
import mimetypes
import os
import shutil
import sys
import tempfile
import threading
import urllib.parse
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

import jsonschema

REPOSITORY = Path(__file__).resolve().parents[1]
ROOT = REPOSITORY / "agents"
PROXY_NAMES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy")
START = ("import json, sys; sys.path.insert(0, {repository!r}); from standard import Program; "
         "Program(json.load(open({manifest!r}, encoding='utf-8'))).run()")
PICTURES = (b"\x89PNG", b"\xff\xd8\xff", b"GIF8", b"RIFF")
MAX_LINE_BYTES = 128 * 1024


class Refusal(Exception):
    """An ask of the run's refused or failed, as the runtime answers it: its error and its detail."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def strings(value: Any) -> set[str]:
    if isinstance(value, str):
        return {value}
    items = value.values() if isinstance(value, dict) else value if isinstance(value, list) else []
    return set().union(*(strings(item) for item in items))


def problem(schema: Any, value: Any) -> str:
    found = jsonschema.exceptions.best_match(jsonschema.Draft202012Validator(schema or {}).iter_errors(value))
    return "" if found is None else f"{'.'.join(map(str, found.absolute_path)) or '(root)'}: {found.message}"


KNOWN_TYPES = {".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
               ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
               ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
               ".md": "text/markdown", ".csv": "text/csv", ".json": "application/json", ".yaml": "application/yaml"}


def file_type(name: str) -> str:
    known = KNOWN_TYPES.get(PurePosixPath(name.lower()).suffix)
    return known or mimetypes.guess_type(name)[0] or "application/octet-stream"


# -- the network proxy ---------------------------------------------------------------------------------------------

class Way:
    """The network proxy, as the runtime decides it: a proxy per run, opening a host its manifest names; each name
    found in ``names``, on this host unless that says otherwise, and reached only at a public address (this host
    counts while ``allow_loopback``)."""

    def __init__(self):
        self.web = {80, 443}
        self.names: dict[str, list[str]] = {}
        self.allow_loopback = True
        self.refusals = 0
        #: Where a run is pointed instead of its own network proxy: "" for none at all.
        self.pointed: Optional[str] = None
        self.loop = asyncio.new_event_loop()
        self.servers: list[asyncio.AbstractServer] = []
        threading.Thread(target=self.loop.run_forever, daemon=True).start()

    def serve(self, agent: "Installed") -> int:
        async def started():
            server = await asyncio.start_server(lambda r, w: self.carried(agent, r, w), "127.0.0.1", 0)
            self.servers.append(server)
            return server.sockets[0].getsockname()[1]
        return asyncio.run_coroutine_threadsafe(started(), self.loop).result(10)

    def end(self) -> None:
        for server in self.servers:
            self.loop.call_soon_threadsafe(server.close)
        self.loop.call_soon_threadsafe(self.loop.stop)

    def stands_for(self, host: str, server: Any) -> str:
        """The address a stub gives out under a service's name: its port counts as one the web answers on."""
        port = server.server_address[1]
        self.web.add(port)
        return f"http://{host}:{port}"

    def refusal(self, agent: "Installed", host: str, port: int) -> str:
        if "any" in agent.hosts:
            return ""
        for pattern in agent.hosts:
            name, _, wanted = pattern.partition(":")
            if (int(wanted) == port if wanted else port in self.web) and (
                    host == name or (name.startswith("*.") and host.endswith(name[1:]))):
                return ""
        return f"{host}:{port} is not a host this agent's manifest names."

    def address(self, host: str) -> tuple[str, str]:
        """(the address to reach, or "", and why not)."""
        try:
            addresses = [str(ipaddress.ip_address(host.strip("[]")))]
        except ValueError:
            addresses = self.names.get(host, ["127.0.0.1"])
        if not addresses:
            return "", f"{host} does not resolve."
        found = ipaddress.ip_address(addresses[0])
        if not found.is_global and not (found.is_loopback and self.allow_loopback):
            return "", f"{host} is not a public address; only public internet addresses are reached."
        return addresses[0], ""

    async def carried(self, agent: "Installed", reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            head = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1")
            method, target, version = head.split("\r\n", 1)[0].split(" ", 2)
            tunnel = method.upper() == "CONNECT"
            url = urlsplit(f"//{target}" if tunnel else target)
            host, port = (url.hostname or "").lower(), url.port or 80
            why = self.refusal(agent, host, port)
            address, unreachable = self.address(host) if not why else ("", "")
            if why or unreachable:
                self.refusals += bool(why)
                writer.write(f"HTTP/1.1 {403 if why else 502} {why or unreachable}\r\n\r\n".encode("latin-1"))
                return await writer.drain()
            upstream_reader, upstream = await asyncio.open_connection(address, port)
            if tunnel:
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            else:
                lines = head.split("\r\n")
                path = target[target.find("/", target.find("//") + 2):] if "//" in target else target
                kept = [line for line in lines[1:] if line and not line.lower().startswith(("proxy-", "connection"))]
                upstream.write(("\r\n".join([f"{method} {path or '/'} {version}", *kept, "Connection: close"])
                                + "\r\n\r\n").encode("latin-1"))
            await asyncio.gather(self.piped(reader, upstream), self.piped(upstream_reader, writer))
        except (OSError, ValueError, IndexError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            pass
        finally:
            writer.close()

    @staticmethod
    async def piped(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            while data := await reader.read(65536):
                writer.write(data)
                await writer.drain()
        except OSError:
            pass
        finally:
            with contextlib.suppress(OSError):
                writer.close()


# -- the file proxy ------------------------------------------------------------------------------------------------

class FileProxy:
    """The file proxy of one run, as the sandbox serves it at FILES_URL: a file of its chat read by its id, and a file
    handed over, which becomes one of the chat's files."""

    def __init__(self, agent: "Installed"):
        proxy = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def refuse(self, error: str, detail: str):
                body = json.dumps({"error": error, "detail": detail}).encode()
                self.send_response(400)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                file = urllib.parse.unquote(self.path.removeprefix("/files/"))
                chat = agent.chat
                if chat is None or file not in chat.files:
                    return self.refuse("unknown file", f"this run has no file {file}")
                body, name = chat.files[file]["content"], chat.files[file]["name"]
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                # as the engine's file proxy says them: the type told from the name, and the name per RFC 6266
                self.send_header("Content-Type", mimetypes.guess_type(name)[0] or "application/octet-stream")
                plain = "".join(c if 32 <= ord(c) < 127 and c not in '"\\' else "_" for c in name)
                self.send_header("Content-Disposition", f"attachment; filename=\"{plain}\"; "
                                                        f"filename*=UTF-8''{urllib.parse.quote(name, safe='')}")
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                asked = urlsplit(self.path)
                name = urllib.parse.parse_qs(asked.query).get("name", [""])[0]
                if asked.path != "/files" or not name or agent.chat is None:
                    return self.refuse("invalid request", "a file is handed over as POST /files?name=<name>")
                content = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                body = json.dumps({"file": agent.chat.file(name, content, handed_over=True)}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.address = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        proxy.agent = agent

    def end(self) -> None:
        self.server.shutdown()
        self.server.server_close()


# -- one test's place ----------------------------------------------------------------------------------------------

class Place:
    """What one test has: its loop, its network proxy, the runs it started."""

    current: Optional["Place"] = None

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        self.way = Way()
        self.installed: list["Installed"] = []
        Place.current = self

    def end(self) -> None:
        for agent in self.installed:
            self.loop.run_until_complete(agent.end())
        pending = asyncio.all_tasks(self.loop)
        for task in pending:
            task.cancel()
        if pending:
            self.loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        self.loop.close()
        self.way.end()
        Place.current = None


def run(awaitable: Any) -> Any:
    """One coroutine on the test's own loop, where its runs' pipes are."""
    return Place.current.loop.run_until_complete(awaitable)


def way_out() -> Way:
    return Place.current.way


def stands_for(host: str, server: Any) -> str:
    return way_out().stands_for(host, server)


# -- the run -------------------------------------------------------------------------------------------------------

class Called:
    """A call open in a run: whose chat it is, and what it said."""

    def __init__(self, chat: "Chat", function: dict[str, Any], number: int, attended: bool):
        self.chat, self.function, self.id, self.attended = chat, function, number, attended
        self.done: asyncio.Future = asyncio.get_running_loop().create_future()
        self.said = 0


class Installed:
    """One agent's run as a runtime holds it for a session: one process, started at its first call, in its home."""

    def __init__(self, folder: Path):
        self.folder = Path(folder)
        self.manifest = json.loads((self.folder / "manifest.json").read_text(encoding="utf-8"))
        self.agent_id = self.manifest["agent_id"]
        self.hosts: list[str] = list(self.manifest.get("network_hosts") or [])
        self.calls: dict[int, Called] = {}
        self.serving: dict[int, asyncio.Task] = {}
        self.numbers = itertools.count(1)
        self.home = Path(tempfile.mkdtemp(prefix=f"home-{self.agent_id}-"))
        self.process: Optional[asyncio.subprocess.Process] = None
        self.chat: Optional["Chat"] = None
        self.failed = ""
        self.port = way_out().serve(self)
        self.files = FileProxy(self)
        Place.current.installed.append(self)

    def function(self, function_id: str) -> Optional[dict[str, Any]]:
        return next((f for f in self.manifest["functions"] if f["id"] == function_id), None)

    def kind(self, kind_id: str) -> tuple[str, dict[str, Any]]:
        """A kind of record that the manifest declares: ("secrets" or "data", the kind)."""
        for of in ("secrets", "data"):
            for kind in (self.manifest.get("records") or {}).get(of) or []:
                if kind["id"] == kind_id:
                    return of, kind
        raise Refusal("invalid request", f"{self.agent_id} declares no kind of record {kind_id}.")

    resource = kind

    def declaring(self, hosts: Any) -> "Installed":
        """As if its manifest named these hosts: "any", or names with :<port> where the port isn't the web's."""
        self.hosts = ["any"] if hosts == "any" else list(hosts)
        return self

    def environment(self) -> dict[str, str]:
        pointed = way_out().pointed
        address = f"http://127.0.0.1:{self.port}" if pointed is None else pointed
        found = {k: v for k, v in os.environ.items() if k not in PROXY_NAMES}
        return {**found, "HOME": str(self.home), "FILES_URL": self.files.address, "NO_PROXY": "127.0.0.1,localhost",
                **(dict.fromkeys(PROXY_NAMES, address) if address else {})}

    async def started(self) -> None:
        if self.process is not None:
            if self.process.returncode is not None:
                raise AssertionError(f"{self.agent_id} ended: {self.failed}")
            return
        start = START.format(repository=str(REPOSITORY), manifest=str(self.folder / "manifest.json"))
        self.process = await asyncio.create_subprocess_exec(
            sys.executable, "-I", "-c", start, cwd=self.home, env=self.environment(), limit=4 * 1024 * 1024,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
        asyncio.ensure_future(self.read())

    async def read(self) -> None:
        """Every line the run writes, each a JSON object, handed where it belongs."""
        while line := await self.process.stdout.readline():
            assert len(line.rstrip(b"\n")) <= MAX_LINE_BYTES, f"{self.agent_id} wrote a line longer than 128 KiB"
            said = json.loads(line)
            assert isinstance(said, dict), said
            if type(said.get("call")) is int:
                assert set(said) in ({"call", "outputs"}, {"call", "error"}), said
                if said["call"] in self.calls:
                    done = self.calls[said["call"]].done
                    done.done() or done.set_result(said)
            elif type(said.get("ask")) is int and said.get("stop") is True:
                assert set(said) == {"ask", "stop"}, said
                if said["ask"] in self.serving:
                    self.serving[said["ask"]].cancel()
            elif type(said.get("ask")) is int:
                assert set(said) <= {"ask", "for", "data"} and isinstance(said.get("for"), str), said
                assert said["ask"] not in self.serving, f"two asks open with the number {said['ask']}"
                self.serving[said["ask"]] = asyncio.ensure_future(self.served(said))
            else:
                raise AssertionError(f"{self.agent_id} wrote a line that is no answer and no ask: {said}")
        for called in self.calls.values():
            called.done.done() or called.done.set_result({"call": called.id, "error": "The agent's run ended."})

    async def served(self, said: dict[str, Any]) -> None:
        """One ask of the run's, answered with its data or its error."""
        number = said["ask"]
        try:
            called = next(reversed(self.calls.values()), None)
            chat = called.chat if called else self.chat
            if chat is None:
                raise Refusal("invalid request", "Nothing is open for the run to ask in.")
            data = await chat.serve(self, called, said["for"], said.get("data") or {})
            self.send({"ask": number, "data": data})
        except Refusal as refused:
            self.send({"ask": number, "error": refused.code, "detail": str(refused)})
        except asyncio.CancelledError:
            pass
        finally:
            self.serving.pop(number, None)

    def send(self, line: dict[str, Any]) -> None:
        self.process.stdin.write((json.dumps(line, ensure_ascii=False) + "\n").encode())

    async def stop(self, number: int) -> None:
        if number in self.calls:
            self.send({"call": number, "stop": True})

    cancel = stop

    async def end(self) -> None:
        """Its input closed, as the sandbox ends a run: 5 seconds to exit, then ended."""
        if self.process is not None and self.process.returncode is None:
            with contextlib.suppress(OSError):
                self.process.stdin.close()
            try:
                await asyncio.wait_for(self.process.wait(), 5)
            except asyncio.TimeoutError:
                self.process.kill()
                await self.process.wait()
        self.files.end()
        shutil.rmtree(self.home, ignore_errors=True)


class Agents(dict):
    """Every agent of the repository by its id, each started when a test first calls it."""

    def __missing__(self, agent_id: str) -> Installed:
        folder = ROOT / agent_id
        if not (folder / "manifest.json").is_file():
            raise KeyError(agent_id)
        self[agent_id] = Installed(folder)
        return self[agent_id]

    @property
    def folders(self) -> dict[str, Path]:
        return {path.name: path for path in sorted(ROOT.iterdir()) if (path / "manifest.json").is_file()}

    def __iter__(self):
        return iter(self.folders)

    def __len__(self) -> int:
        return len(self.folders)


def probe(agent: Installed) -> list[str]:
    """Started alone, as a first call starts it: whether it is still there a moment later, and so found every
    function of its manifest."""
    fresh = Installed(agent.folder)

    async def tried():
        await fresh.started()
        try:
            await asyncio.wait_for(fresh.process.wait(), 3)
        except asyncio.TimeoutError:
            return []
        return [f"it ended at once, with status {fresh.process.returncode}"]
    return run(tried())


def requirements(folder: Path) -> list[str]:
    """The pinned dependencies an agent's program carries."""
    found = Path(folder) / "requirements.txt"
    return [line.strip() for line in found.read_text().splitlines() if line.strip()] if found.is_file() else []


# -- records -------------------------------------------------------------------------------------------------------

class Records:
    """The records of a space, as the api node keeps them: each ``{keys, values}`` by the storage its kind declares,
    under its kind's id, by id. A secret given here is its fields, or a list of them for several; a connected
    account's are ``account`` and ``access_token``."""

    def __init__(self, secrets: Optional[dict[str, Any]] = None):
        self.given = dict(secrets or {})
        self.secrets: dict[str, dict[str, dict]] = {}
        self.data: dict[str, dict[str, dict]] = {}
        self.ids = itertools.count(1)

    def ref(self, of: str) -> str:
        return f"{of}_{next(self.ids)}"

    def kept(self, of: str, kind: dict[str, Any]) -> dict[str, dict]:
        """The records of one kind; secrets given at the start split as the kind declares them."""
        if of == "secrets" and kind["id"] in self.given:
            given = self.given.pop(kind["id"])
            for fields in given if isinstance(given, list) else [given]:
                fields = dict(fields)
                ref = str(fields.pop("ref", "") or self.ref("secret"))
                keys, values = self.split(kind, fields, oauth=bool(kind.get("oauth")))
                self.secrets.setdefault(kind["id"], {})[ref] = {"keys": keys, "values": values}
        return getattr(self, of).setdefault(kind["id"], {})

    @staticmethod
    def declared(kind: dict[str, Any], oauth: bool = False) -> dict[str, dict]:
        found = {f["id"]: f for f in kind.get("fields") or []}
        if oauth:
            found = {"app": {"id": "app", "type": "string", "storage": "keys"},
                     "account": {"id": "account", "type": "string", "storage": "keys"},
                     "expires_at": {"id": "expires_at", "type": "string", "storage": "keys"},
                     "access_token": {"id": "access_token", "type": "string"}, **found}
        return found

    @classmethod
    def split(cls, kind: dict[str, Any], fields: dict[str, Any], oauth: bool = False) -> tuple[dict, dict]:
        """Fields into keys and values as declared; checked as the api node checks them. A kind with no fields
        keeps what it is given: its fields come with each secret."""
        declared = cls.declared(kind, oauth)
        if "fields" in kind or oauth:
            unknown = sorted(set(fields) - set(declared))
            if unknown:
                raise Refusal("invalid request", f"No field is declared as {', '.join(unknown)}.")
        keys, values = {}, {}
        for name, value in fields.items():
            field = declared.get(name, {"type": "string", "storage": "keys"})
            if value is None:
                continue
            cls.check(field, name, value)
            (keys if field.get("storage") == "keys" else values)[name] = value
        return keys, values

    @staticmethod
    def check(field: dict[str, Any], name: str, value: Any) -> None:
        kind = field["type"]
        if (kind == "number" and (not isinstance(value, (int, float)) or isinstance(value, bool))) or (
                kind in ("string", "secret") and not isinstance(value, str)) or (
                kind == "select" and value not in (field.get("options") or [])) or (
                kind == "object" and not isinstance(value, dict)):
            raise Refusal("invalid request", f"{field.get('name', name)} is not a {kind} it may hold: {value!r}")

    @classmethod
    def written(cls, kind: dict[str, Any], keys: dict[str, Any], values: dict[str, Any]) -> tuple[dict, dict]:
        """A record as a run writes it: each thing where its field is kept, and of its type."""
        declared = cls.declared(kind)
        for where, given in (("keys", keys), ("values", values)):
            for name, value in given.items():
                field = declared.get(name)
                if field is None:
                    raise Refusal("invalid request", f"{kind['id']} has no field {name}.")
                if field.get("storage", "values") != where:
                    raise Refusal("invalid request", f"{name} is kept in {field.get('storage', 'values')}.")
                cls.check(field, name, value)
        missing = [f["id"] for f in kind.get("fields") or [] if f.get("required") and f["id"] not in {**keys, **values}]
        if missing:
            raise Refusal("invalid request", f"{kind['id']} must have {', '.join(missing)}.")
        return dict(keys), dict(values)

    def create_data(self, kind: str, keys: dict[str, Any], values: Optional[dict[str, Any]] = None) -> str:
        """A record the space already has, for a test to start from."""
        ref = self.ref("data")
        self.data.setdefault(kind, {})[ref] = {"keys": dict(keys), "values": dict(values or {})}
        return ref


# -- the session ---------------------------------------------------------------------------------------------------

@dataclass
class ChatSinks:
    """The members and the model, as a test plays them; each None where nobody is there."""

    llm: Optional[Callable] = None        # (messages, max_tokens, pictures) -> text, or (text, stop)
    ask: Optional[Callable] = None        # (text, choices, expects) -> the answer, or None
    say: Optional[Callable] = None        # (told) -> None: what a run tells the members
    approve: Optional[Callable] = None    # (request) -> bool: a function above the session's trust
    form: Optional[Callable] = None       # (kind id, {fields, given}) -> fields, or None: a question that makes a secret
    screen: Optional[Callable] = None     # (call number, screen) -> None
    progress: Optional[Callable] = None   # (text) -> None


async def answered(sink: Optional[Callable], *args: Any) -> Any:
    if sink is None:
        return None
    found = sink(*args)
    return await found if asyncio.iscoroutine(found) else found


class Chat:
    """What stands around an agent's call in a session: its inputs and outputs held to their schemas, its level
    against the session's trust, the files of the session, and what its run asks for."""

    def __init__(self, provider: Optional[Records] = None, sinks: Optional[ChatSinks] = None):
        self.provider = provider if provider is not None else Records()
        self.sinks = sinks or ChatSinks()
        #: The session's files, by id: those a member gave and those the runs handed over.
        self.files: dict[str, dict[str, Any]] = {}
        self.progress: list[str] = []
        self.said: list[dict[str, Any]] = []
        self.screens: list[Any] = []
        self.inspectors: list[dict[str, Any]] = []
        self.efforts: list[Optional[str]] = []
        self.ids = itertools.count(1)

    def file(self, name: str, content: bytes | str, handed_over: bool = False) -> str:
        """A file of the session's, as a member attaches one: its id, which a call's inputs may name."""
        file = f"{'f' if handed_over else 'chatfile'}_{next(self.ids)}"
        self.files[file] = {"name": name, "content": content.encode() if isinstance(content, str) else bytes(content)}
        return file

    async def invoke(self, agent: Installed, function_id: str, inputs: Optional[dict[str, Any]] = None,
                     chat_level: int = 1, attended: bool = True) -> tuple[dict[str, Any], str]:
        """The function's outputs and "success", or ``{error}`` and "error"."""
        inputs = dict(inputs or {})
        function = agent.function(function_id)
        if function is None:
            return {"error": f"{agent.agent_id} has no function {function_id}.", "kind": "not_found"}, "error"
        wrong = problem(function.get("inputs"), inputs)
        if wrong:
            return {"error": f"The inputs don't fit {function_id}: {wrong}", "kind": "invalid"}, "error"
        if function["level"] > chat_level and not await answered(self.sinks.approve, {
                "agent": agent.agent_id, "function": function_id, "level": function["level"], "inputs": inputs}):
            return {"error": f"{function_id} needs level {function['level']} and was not approved.", "denied": True,
                    "kind": "refused"}, "error"
        agent.chat = self
        await agent.started()
        called = Called(self, function, next(agent.numbers), attended)
        agent.calls[called.id] = called
        try:
            line = {"call": called.id, "function": function_id, "inputs": inputs}
            assert len(json.dumps(line, ensure_ascii=False).encode()) <= MAX_LINE_BYTES, "a call longer than a line"
            agent.send(line)
            said = await asyncio.wait_for(called.done, int(function.get("timeout_seconds") or 60) + 60)
        finally:
            agent.calls.pop(called.id, None)
        if "error" in said:
            return {"error": str(said["error"])}, "error"
        output = said["outputs"]
        wrong = problem(function.get("outputs"), output)
        if wrong:
            return {"error": f"{agent.agent_id} answered outside its outputs: {wrong}", "kind": "invalid"}, "error"
        return output, "success"

    async def screen_input(self, number: int, events: list[dict[str, Any]]) -> bool:
        """What a member did on a run's screen, written to the run as one line."""
        agent = next((a for a in Place.current.installed if number in a.calls), None)
        if agent is None:
            return False
        assert len(events) <= 64
        agent.send({"input": events})
        return True

    async def serve(self, agent: Installed, called: Optional[Called], asked_for: str, data: dict) -> dict:
        """One ask of the run's, as the runtime answers it."""
        if asked_for.startswith("records:"):
            return await self.record(agent, asked_for.split(":", 1)[1], data)
        doing = {"model": self.model, "tell": self.tell, "question": self.question, "progress": self.show_progress,
                 "screen": self.screen, "wait": self.wait}.get(asked_for)
        if doing is None:
            raise Refusal("unknown ask", "Nothing is asked for under that name.")
        return await doing(agent, called, data)

    async def record(self, agent: Installed, operation: str, data: dict) -> dict:
        of, kind = agent.kind(str(data.get("kind")))
        kept, ref = self.provider.kept(of, kind), str(data.get("id") or "")
        if operation == "list":
            assert set(data) <= {"kind", "keys", "after"}, data
            wanted = data.get("keys") or {}
            found = [{"id": r, "keys": dict(record["keys"])} for r, record in kept.items()
                     if all(record["keys"].get(k) == v for k, v in wanted.items())]
            start = next((n + 1 for n, record in enumerate(found) if record["id"] == data.get("after")), 0)
            part = found[start:start + 100]
            return {"records": part, "more": start + 100 < len(found)}
        if operation == "create":
            assert set(data) <= {"kind", "keys", "values"}, data
            if of == "secrets":
                raise Refusal("not allowed", "A run never makes a secret: only a member does.")
            keys, values = self.provider.written(kind, data.get("keys") or {}, data.get("values") or {})
            ref = self.provider.ref("data")
            kept[ref] = {"keys": keys, "values": values}
            return {"id": ref}
        if ref not in kept:
            raise Refusal("not found", "No such record." if ref else "`id` names the record.")
        if operation == "read":
            record = kept[ref]
            fields = [*(kind.get("fields") or [])] or [{"id": name, "type": "string", "storage": where}
                                                      for where in ("keys", "values") for name in record[where]]
            return {"id": ref, "keys": dict(record["keys"]), "values": dict(record["values"]), "fields": fields}
        if operation == "delete":
            del kept[ref]
            return {}
        if operation == "change":
            assert set(data) <= {"kind", "id", "keys", "values"}, data
            if of == "secrets":
                raise Refusal("not allowed", "A run never writes a secret.")
            record = kept[ref]
            keys, values = self.provider.written(kind, data.get("keys", record["keys"]),
                                                 data.get("values", record["values"]))
            kept[ref] = {"keys": keys, "values": values}
            return {}
        raise Refusal("unknown ask", f"records:{operation} is no ask.")

    async def model(self, agent: Installed, called: Optional[Called], data: dict) -> dict:
        assert set(data) <= {"text", "files"} and isinstance(data.get("text", ""), str), data
        files = [self.files[file]["content"] for file in data.get("files") or []]
        assert len(files) <= 64 and all(f.startswith(PICTURES) for f in files), "a model is given pictures only"
        self.efforts.append(None)
        if self.sinks.llm is None:
            raise Refusal("invalid request", "This session has no model.")
        reply = await answered(self.sinks.llm, [{"role": "user", "text": data.get("text", "")}], None, files)
        text, stop = reply if isinstance(reply, tuple) else (reply, "end")
        if stop == "refusal" or not str(text):
            raise Refusal("invalid request", "The model, or its vendor, refused to answer.")
        return {"text": str(text), "end": "length" if stop == "length" else "finished"}

    async def tell(self, agent: Installed, called: Optional[Called], data: dict) -> dict:
        assert set(data) <= {"text", "files"} and (data.get("text") or data.get("files")), data
        if called is not None:
            called.said += 1
        self.said.append(data)
        await answered(self.sinks.say, data)
        return {}

    async def question(self, agent: Installed, called: Optional[Called], data: dict) -> dict:
        assert set(data) <= {"text", "fields", "secret"} and isinstance(data.get("text"), str), data
        if data.get("secret") is not None:
            secret = data["secret"]
            of, kind = agent.kind(str(secret.get("kind")))
            assert of == "secrets", "a question makes a secret of a kind of secret"
            if kind.get("oauth"):
                # a question that connects an account: no fields and no keys, and a member answers by connecting one
                assert "fields" not in data and "keys" not in secret, data
                asked = list(self.provider.declared(kind, oauth=True))
            else:
                asked = [f["id"] for f in kind.get("fields") or data.get("fields") or []]
            given = await answered(self.sinks.form, kind["id"], {"fields": asked, "given": secret.get("keys") or {}})
            if not given:
                raise Refusal("stopped", "The question was taken back: nobody answered.")
            fields = {**(secret.get("keys") or {}), **given}
            keys, values = self.provider.split(kind if kind.get("fields") else {**kind, "fields": data["fields"]},
                                               fields, oauth=bool(kind.get("oauth")))
            ref = self.provider.ref("secret")
            self.provider.kept(of, kind)[ref] = {"keys": keys, "values": values}
            return {"id": ref}
        fields = data.get("fields") or []
        assert 1 <= len(fields) <= 50 and all(f.get("type") in ("string", "select", "select_many", "file", "secret")
                                              for f in fields), fields
        if called is not None and not called.attended:
            raise Refusal("stopped", "The question was taken back: nobody is there.")
        if len(fields) == 1:
            field = fields[0]
            expects = {"select": "choice", "file": "file"}.get(field["type"], "text")
            answer = await answered(self.sinks.ask, data["text"], field.get("options") or [], expects)
            if answer is None:
                raise Refusal("stopped", "The question was taken back: nobody answered.")
            return {field["id"]: answer}
        answer = await answered(self.sinks.ask, data["text"], fields, "fields")
        if answer is None:
            raise Refusal("stopped", "The question was taken back: nobody answered.")
        return dict(answer)

    async def show_progress(self, agent: Installed, called: Optional[Called], data: dict) -> dict:
        assert set(data) <= {"text"} and "\n" not in data.get("text", ""), data
        self.progress.append(data.get("text", ""))
        await answered(self.sinks.progress, data.get("text", ""))
        return {}

    async def screen(self, agent: Installed, called: Optional[Called], data: dict) -> dict:
        assert set(data) <= {"file", "width", "height"}, data
        if data.get("file") is not None:
            picture = self.files[data["file"]]["content"]
            assert len(picture) <= 1024 * 1024 and picture.startswith((b"\x89PNG", b"\xff\xd8\xff")), "a picture"
            assert all(type(data.get(side)) is int and 1 <= data[side] <= 4096 for side in ("width", "height"))
        self.screens.append(data or None)
        await answered(self.sinks.screen, called.id if called else None, data or None)
        return {}

    async def wait(self, agent: Installed, called: Optional[Called], data: dict) -> dict:
        assert set(data) == {"seconds"}, data
        return {"seconds": min(int(data["seconds"]), 3600)}


__all__ = ["Agents", "Chat", "ChatSinks", "Installed", "Place", "REPOSITORY", "ROOT", "Records", "Refusal", "Way",
           "probe", "requirements", "run", "stands_for", "way_out"]
