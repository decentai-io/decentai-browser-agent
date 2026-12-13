"""One call, as a function sees it: its inputs, and what its run may ask its runtime for meanwhile, written for it
(decentai docs/7-runtime/10-what-a-run-asks-for.md): the session's model, the members, the agent's own records, and
files through the file proxy (docs/4-agent/03-how-a-run-talks.md)."""

from __future__ import annotations

import asyncio
import email.message
import json
import os
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from io import BytesIO
from pathlib import Path, PurePosixPath
from typing import Any

from .agent import ResourceDenied

#: How a file's first bytes say what it is, for a file that comes with no name.
BEGINNINGS = ((b"%PDF", "pdf"), (b"\x89PNG", "png"), (b"\xff\xd8\xff", "jpg"), (b"GIF8", "gif"),
              (b"RIFF", "webp"), (b"PK\x03\x04", "zip"), (b"\xd0\xcf\x11\xe0", "doc"), (b"{", "json"),
              (b"[", "json"), (b"<?xml", "xml"), (b"<!DOCTYPE html", "html"), (b"<html", "html"))
#: Inside a zip: the part that says it is an Office document.
OFFICE = (("word/", "docx"), ("xl/", "xlsx"), ("ppt/", "pptx"))


class Said(str):
    """The model's words, with why it stopped: ``stop`` is end, length (``cut``: the model ran out of length, so
    the words aren't whole), or refusal (``refused``: the runtime gave no words, and ``why`` says why)."""

    stop = "end"
    why = ""

    @property
    def refused(self) -> bool:
        return self.stop == "refusal"

    @property
    def cut(self) -> bool:
        return self.stop == "length"


class Files:
    """The file proxy, at FILES_URL: a file read by its id, and a file handed over, which is shared with the
    session's space. It is reached straight, never through the network proxy."""

    def __init__(self):
        self.address = os.environ.get("FILES_URL", "http://127.0.0.1:8005").rstrip("/")
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def read(self, file: str) -> bytes:
        return self.fetch(file)[0]

    def fetch(self, file: str) -> tuple[bytes, str, str]:
        """A file by its id: its bytes, its name and its type, as the file proxy says them. A name or a type that
        wasn't said is ""."""
        try:
            with self.opener.open(f"{self.address}/files/{urllib.parse.quote(file, safe='')}", timeout=600) as got:
                data = got.read()
                length = got.headers.get("Content-Length")
                said = email.message.Message()
                said["Content-Disposition"] = got.headers.get("Content-Disposition") or ""
                name = PurePosixPath(said.get_filename() or "").name
                kind = (got.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        except urllib.error.HTTPError as refused:
            raise ResourceDenied(self.refusal(refused), "unknown file") from None
        except OSError as failed:
            raise ResourceDenied(f"The file {file} couldn't be read: {failed}", "failed") from None
        if length is not None and len(data) != int(length):
            raise ResourceDenied(f"The file {file} broke off on its way: try again.", "failed")
        return data, name if name not in ("", ".", "..") else "", "" if kind == "application/octet-stream" else kind

    def hand_over(self, name: str, data: bytes) -> str:
        """The bytes handed over as a file named ``name``: its id."""
        asked = urllib.request.Request(f"{self.address}/files?name={urllib.parse.quote(name, safe='')}",
                                       data=data, method="POST", headers={"Content-Length": str(len(data))})
        try:
            with self.opener.open(asked, timeout=600) as got:
                return str(json.load(got)["file"])
        except urllib.error.HTTPError as refused:
            raise ResourceDenied(self.refusal(refused), "not allowed") from None
        except (OSError, ValueError, KeyError) as failed:
            raise ResourceDenied(f"The file {name} couldn't be handed over: {failed}", "failed") from None

    @staticmethod
    def refusal(refused: urllib.error.HTTPError) -> str:
        try:
            said = json.loads(refused.read() or b"{}")
            return str(said.get("detail") or said.get("error") or refused)
        except ValueError:
            return str(refused)

    @staticmethod
    def kind(data: bytes) -> str:
        """What a file is, by its first bytes: the extension it is named with."""
        found = next((kind for start, kind in BEGINNINGS if data.startswith(start)), "")
        if found == "webp" and data[8:12] != b"WEBP":
            found = ""
        if found == "zip":
            try:
                names = zipfile.ZipFile(BytesIO(data)).namelist()
                found = next((kind for part, kind in OFFICE if any(n.startswith(part) for n in names)), "zip")
            except zipfile.BadZipFile:
                pass
        if not found:
            try:
                text = data[:4096].decode("utf-8")
                found = "csv" if text.count(",") > text.count("\n") > 0 else "txt"
            except UnicodeDecodeError:
                found = "bin"
        return found


class Call:
    def __init__(self, program: Any, number: int, function: str, inputs: dict[str, Any]):
        self.program, self.id, self.function, self.inputs = program, number, function, inputs
        self.records = Records(self)
        self.screen = program.screen
        #: The files it handed over, each ``{"id", "name"}``: named in what it gives, under ``files``.
        self.files: list[dict[str, str]] = []
        self._written = 0

    async def asked(self, asked_for: str, data: dict[str, Any]) -> dict[str, Any]:
        """One ask of the run's: its answer, or ResourceDenied."""
        return await self.program.ask(asked_for, data)

    async def progress(self, text: str) -> None:
        """One line for the members: how far it is. Each replaces the one before."""
        await self.asked("progress", {"text": " ".join(str(text).split())})

    async def model(self, prompt: str, system: str | None = None, max_tokens: int | None = None,
                    pictures: list[bytes | str] | None = None, effort: str | None = None) -> Said:
        """The session's model: its text. Pictures are bytes, or paths in the home. The runtime takes a text and
        pictures only, so ``system`` comes first in the text, and ``max_tokens`` and ``effort`` aren't sent."""
        text = f"{system}\n\n{prompt}" if system else prompt
        files = [await self.hand_over_quietly(f"picture.{Files.kind(p)}", p) if isinstance(p, bytes)
                 else await self.hand_over_quietly(PurePosixPath(str(p)).name, Path(str(p)).read_bytes())
                 for p in pictures or []]
        try:
            answer = await self.asked("model", {"text": text, **({"files": files} if files else {})})
        except ResourceDenied as refused:
            if refused.code == "stopped":
                raise
            said = Said("")
            said.stop, said.why = "refusal", str(refused)
            return said
        said = Said(str(answer.get("text") or ""))
        if not said:
            # A runtime that doesn't yet say a refusal as one gives no words where the model, or its vendor,
            # refused: a model that answers has words.
            said.stop, said.why = "refusal", "The model gave no words."
        elif answer.get("end") == "length":
            said.stop = "length"
        return said

    async def say(self, text: str = "", table: dict[str, Any] | None = None,
                  chart: dict[str, Any] | None = None) -> None:
        """Words for the members, kept in the session. A table ({title, columns, rows}; rows may be mappings) is
        written in the words, as Markdown. A chart is written as its data."""
        parts = [text] if text else []
        if table is not None:
            parts.append(markdown_table(table))
        if chart is not None:
            parts.append("```json\n" + json.dumps(chart, ensure_ascii=False, indent=1) + "\n```")
        if parts:
            await self.asked("tell", {"text": "\n\n".join(parts)})

    async def ask(self, question: str, choices: list[str] | None = None, expects: str | None = None) -> str | None:
        """A member's answer: words, one of the choices, or a file's path in the home. None when the question was
        taken back, and so nobody answered."""
        expects = expects or ("choice" if choices else "text")
        field = {"id": "answer", "name": "Answer", "required": True,
                 "type": {"choice": "select", "file": "file"}.get(expects, "string"),
                 **({"options": [str(c) for c in choices]} if choices and expects == "choice" else {})}
        try:
            answer = (await self.asked("question", {"text": question, "fields": [field]})).get("answer")
        except ResourceDenied as refused:
            if refused.code == "stopped":
                return None
            raise
        if answer is None:
            return None
        if expects == "file":
            return str(await self.file(str(answer)))
        return str(answer)

    async def open(self, hosts: list[str], purpose: str, code: str = "", language: str = "python") -> list[str]:
        """No host is opened for one call: a run reaches the hosts of its manifest, and those its settings add."""
        raise ResourceDenied("No host can be opened for one call. A run reaches the hosts of its manifest, and the "
                             "hosts that the agent's settings add: " + ", ".join(hosts), "refused")

    def give(self, name: str, data: bytes | str) -> str:
        """A file handed over, shared with the session's space and named in what the call gives: its id."""
        name = PurePosixPath(str(name)).name or "file"
        file = Files().hand_over(name, data.encode() if isinstance(data, str) else bytes(data))
        self.files.append({"id": file, "name": name})
        return file

    async def hand_over_quietly(self, name: str, data: bytes) -> str:
        """A file handed over that the call doesn't give: a picture for the model, say. Its id."""
        return await asyncio.to_thread(Files().hand_over, name, data)

    async def file(self, given: str, resource: str | None = None, name: str = "") -> Path:
        """A file by its id, written in the home: its path. Named ``name``, or as the file is named, or by what its
        bytes say it is where it has no name. A path in the home that is there already is that file."""
        home = Path.cwd().resolve()
        path = (home / str(given)).resolve()
        if path.is_file() and path.is_relative_to(home):
            return path
        data, its_name, _ = await asyncio.to_thread(Files().fetch, str(given))
        safe = "".join(c if c.isalnum() or c in "-_" else "_" for c in str(given))[:64] or "file"
        named = PurePosixPath(str(name)).name if name else its_name or f"{safe}.{Files.kind(data)}"
        path = home / "in" / safe / named
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def written(self, name: str, data: bytes | str) -> str:
        """Bytes written in the home, under a directory of this call's own: the path, relative to the home."""
        self._written += 1
        path = PurePosixPath("out", str(self.id), str(self._written), PurePosixPath(str(name)).name or "file")
        (Path.cwd() / path).parent.mkdir(parents=True, exist_ok=True)
        (Path.cwd() / path).write_bytes(data.encode() if isinstance(data, str) else data)
        return path.as_posix()

    @staticmethod
    def kind(picture: bytes) -> str:
        return Files.kind(picture)


def markdown_table(table: dict[str, Any]) -> str:
    rows, columns = list(table.get("rows") or []), list(table.get("columns") or [])
    columns = columns or (list(rows[0]) if rows and isinstance(rows[0], dict) else [])
    rows = [["" if row.get(c) is None else row[c] for c in columns] if isinstance(row, dict) else list(row)
            for row in rows]

    def cell(value: Any) -> str:
        return str(value).replace("|", "\\|").replace("\n", " ")

    lines = [f"**{table['title']}**", ""] if table.get("title") else []
    if columns:
        lines += ["| " + " | ".join(cell(c) for c in columns) + " |", "|" + "---|" * len(columns)]
    lines += ["| " + " | ".join(cell(v) for v in row) + " |" for row in rows]
    return "\n".join(lines)


class Records:
    """The agent's own records, of the kinds its manifest declares. A record is given as ``{ref, fields}``: its id,
    and its ``keys`` and ``values`` together. Each field is written where its kind keeps it."""

    def __init__(self, call: Call):
        self.call = call

    def kinds(self) -> dict[str, dict[str, Any]]:
        declared = self.call.program.manifest.get("records") or {}
        return {kind["id"]: kind for kind in [*declared.get("secrets", []), *declared.get("data", [])]}

    def parted(self, kind: str, fields: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        """The fields, as ``keys`` and ``values``: by the storage that the kind gives each."""
        stored = {field["id"]: field.get("storage", "values") for field in self.kinds().get(kind, {}).get("fields", [])}
        keys = {name: value for name, value in fields.items() if stored.get(name) == "keys"}
        return keys, {name: value for name, value in fields.items() if name not in keys}

    async def list(self, resource: str, filters: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """Every record of the kind that matches ``filters`` by its keys, oldest first: each one read whole."""
        found, after = [], None
        while True:
            part = await self.call.asked("records:list", {"kind": resource, **({"keys": filters} if filters else {}),
                                                          **({"after": after} if after else {})})
            listed = part.get("records") or []
            for record in listed:
                found.append(await self.read(resource, record["id"]))
            if not part.get("more") or not listed:
                return found
            after = listed[-1]["id"]

    async def read(self, resource: str, ref: str | None = None) -> dict[str, Any]:
        if not ref:
            listed = (await self.call.asked("records:list", {"kind": resource})).get("records") or []
            if not listed:
                raise ResourceDenied(f"No {resource} is kept.", "not_found")
            ref = listed[0]["id"]
        record = await self.call.asked("records:read", {"kind": resource, "id": ref})
        return {"ref": record.get("id", ref), "fields": {**(record.get("keys") or {}), **(record.get("values") or {})}}

    async def create(self, resource: str, fields: dict[str, Any]) -> str:
        keys, values = self.parted(resource, fields)
        return str((await self.call.asked("records:create", {"kind": resource, "keys": keys, "values": values}))["id"])

    async def create_file(self, resource: str, name: str, data: bytes | str) -> str:
        """No file is a record: the file is handed over, and its id is given."""
        return self.call.give(name, data)

    async def update(self, resource: str, ref: str, fields: dict[str, Any]) -> dict[str, Any]:
        """The fields given changed, and the rest kept: the record is read, and written back whole."""
        record = await self.read(resource, ref)
        keys, values = self.parted(resource, {**record["fields"], **fields})
        await self.call.asked("records:change", {"kind": resource, "id": ref, "keys": keys, "values": values})
        return {"ref": ref}

    async def delete(self, resource: str, ref: str) -> bool:
        await self.call.asked("records:delete", {"kind": resource, "id": ref})
        return True

    async def secret(self, resource: str, ref: str | None = None) -> dict[str, Any]:
        """A secret's fields. With none kept yet, the members are asked for it: a connected account is connected
        by a member who answers the question, and any other secret is filled in."""
        if ref:
            return (await self.read(resource, ref))["fields"]
        listed = (await self.call.asked("records:list", {"kind": resource})).get("records") or []
        kind = self.kinds().get(resource, {})
        if not listed:
            named = str(kind.get("name") or resource)
            if kind.get("oauth"):
                provider = str(kind["oauth"].get("provider") or "").replace("_", " ").title() or named
                text = f"Connect a {provider} account, so that the agent can go on."
            else:
                text = f"{named}: fill it in, so that the agent can go on."
            made = await self.call.asked("question", {"text": text, "secret": {"kind": resource, "name": named}})
            return (await self.read(resource, made["id"]))["fields"]
        if len(listed) > 1:
            named = ", ".join(str(r["keys"].get("account") or r["id"]) for r in listed)
            raise ResourceDenied(f"Several are kept for {resource} ({named}): name one.", "invalid")
        return (await self.read(resource, listed[0]["id"]))["fields"]


class Screen:
    """The run's one screen (docs/7-runtime/10-what-a-run-asks-for.md, "The screen"): pictures shown to the members,
    each handed over through the file proxy and shown with ``screen``; what a member does on it comes back as
    ``input``: a pointer, keys, text, and the size they watch at. A picture is sent once the one before was passed
    on, so a slow connection gets fewer pictures, never old ones."""

    MAX_PICTURE_BYTES = 1024 * 1024
    MAX_SIDE = 4096
    #: What a member does that acts on the screen: a move of the pointer, or a size, acts on nothing.
    ACTING = frozenset(("pointer:down", "pointer:up", "pointer:wheel", "key:down", "key:up", "text:"))

    def __init__(self, program: Any):
        self.program = program
        self.open = False
        #: The newest size a member watches at, as ``(width, height)``; None until one is sent.
        self.size: tuple[int, int] | None = None
        self._took = False
        self._events: list[dict[str, Any]] = []
        self._arrived: asyncio.Event | None = None
        self._showing: asyncio.Lock | None = None

    async def show(self, image: bytes, width: int, height: int) -> bool:
        """One picture, JPEG or PNG; False when it is too large to show."""
        if not image or len(image) > self.MAX_PICTURE_BYTES or not (
                1 <= int(width) <= self.MAX_SIDE and 1 <= int(height) <= self.MAX_SIDE):
            return False
        self._showing = self._showing or asyncio.Lock()
        async with self._showing:
            file = await asyncio.to_thread(Files().hand_over, f"screen.{Files.kind(bytes(image))}", bytes(image))
            await self.program.ask("screen", {"file": file, "width": int(width), "height": int(height)})
        self.open = True
        return True

    @property
    def busy(self) -> bool:
        """Whether a picture is on its way now: the next one waits for it."""
        return self._showing is not None and self._showing.locked()

    async def close(self) -> None:
        if self.open:
            self.open = False
            await self.program.ask("screen", {})

    def receive(self, events: list[dict[str, Any]]) -> None:
        """What a member did on the screen, as the runtime sent it: in order. A size is kept apart."""
        for event in events:
            if not isinstance(event, dict):
                continue
            if event.get("type") == "size":
                try:
                    self.size = (int(event["width"]), int(event["height"]))
                except (KeyError, TypeError, ValueError):
                    pass
                continue
            self._events.append(dict(event))
            self._took = self._took or f"{event.get('type')}:{event.get('action') or ''}" in self.ACTING
        if self._arrived is not None:
            self._arrived.set()

    def took(self) -> bool:
        """Whether a member acted on the screen since this was last asked: pressed, wheeled, or typed."""
        took, self._took = self._took, False
        return took

    def waiting(self) -> bool:
        """Whether what a member did waits to be read."""
        return bool(self._events)

    def inputs(self) -> list[dict[str, Any]]:
        """What the members did since last asked, oldest first."""
        events, self._events = self._events, []
        return events

    async def wait_input(self, timeout: float = 1.0) -> list[dict[str, Any]]:
        if not self._events:
            self._arrived = asyncio.Event()
            try:
                await asyncio.wait_for(self._arrived.wait(), timeout)
            except asyncio.TimeoutError:
                pass
            finally:
                self._arrived = None
        return self.inputs()
