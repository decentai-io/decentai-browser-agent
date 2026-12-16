"""The source a deployment reads, built from the agent's directory (decentai docs/6-api/14-agents.md):

    python -m publish.build --out catalog --carried <directory> [agent ...]

The agent's package, for each CPU architecture, is a zip that a sandbox runs on its base python-3.14
(docs/4-agent/01-agent.md#the-package): ``manifest.json`` at its top, and under ``app/`` what runs: ``start.py``,
a copy of the manifest for this repository's ``standard`` library, that library, the agent's code under
``agents/<id>/``, the wheels its ``requirements.txt`` pins, unpacked under ``site/``, a native one of that
architecture's, and what ``--carried`` holds for it and that architecture (the browser's Chromium, under
``app/chromium/``: publish/chromium.sh). The same files make the same bytes, so a version once published is never
different: a build that would change one refuses. A package is held to a sandbox's least limits: 1 GiB, 2 GiB
unpacked, 100,000 entries.

Run it in Docker from a clean export (publish/build.sh). It needs pip and the network to fetch wheels.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

REPOSITORY = Path(__file__).resolve().parents[1]
#: Each CPU architecture, as a source names it, and as a wheel's platform names it.
MACHINES = {"x86_64": "x86_64", "arm64": "aarch64"}
FIXED_TIME = (1980, 1, 1, 0, 0, 0)
TEXT = (".py", ".yaml", ".yml", ".json", ".md", ".txt", ".html", ".css", ".js", ".csv", ".toml", ".cfg")
#: What every sandbox accepts at least (docs/4-agent/01-agent.md, "The rules for every entry").
MAX_PACKAGE_BYTES = 1024 ** 3
MAX_UNPACKED_BYTES = 2 * 1024 ** 3
MAX_ENTRIES = 100_000
START = b'''"""An agent's run, as the sandbox starts it (``python3 -I /app/start.py``): its code, the standard library
and its dependencies beside this."""

import json
import sys
from pathlib import Path

APP = Path(__file__).resolve().parent
sys.path[0:0] = [str(APP / "site"), str(APP)]

from standard import Program  # noqa: E402

Program(json.loads((APP / "manifest.json").read_text(encoding="utf-8"))).run()
'''


class BuildError(RuntimeError):
    """What stops a build, for whoever runs it."""


class Wheels:
    """An agent's pinned dependencies, as wheels for Python 3.14 on a glibc host: every one pinned, and nothing
    unpinned pulled in."""

    PLATFORMS = [f"manylinux_2_{minor}" for minor in range(17, 42)] + ["manylinux2014", "manylinux2010", "manylinux1"]

    @classmethod
    def fetched(cls, requirements: Path, machine: str, into: Path) -> list[Path]:
        pins = [line.strip() for line in requirements.read_text().splitlines() if line.strip()]
        if not pins:
            return []
        command = [sys.executable, "-m", "pip", "download", "--quiet", "--no-input", "--disable-pip-version-check",
                   "--only-binary=:all:", "--python-version=3.14", "--implementation=cp", "--abi=cp314",
                   *[f"--platform={p}_{machine}" for p in cls.PLATFORMS], f"--dest={into}", "-r", str(requirements)]
        done = subprocess.run(command, capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=3600)
        if done.returncode != 0:
            raise BuildError(f"{requirements}: no wheels for {machine}: {done.stderr.strip()[-500:]}")
        wheels = sorted(into.glob("*.whl"))
        named = {wheel.name.split("-")[0].lower().replace("_", "-") for wheel in wheels}
        pinned = {pin.split("==")[0].strip().lower().replace("_", "-") for pin in pins}
        if named != pinned:
            raise BuildError(f"{requirements}: pin these too, or drop them: {sorted(named ^ pinned)}")
        return wheels

    @staticmethod
    def unpacked(wheel: Path):
        """A wheel's files as installed, each with whether it runs: ``.data`` purelib and platlib at the top."""
        with zipfile.ZipFile(wheel) as unpacking:
            for item in unpacking.infolist():
                path = PurePosixPath(item.filename)
                if item.filename.endswith("/") or path.is_absolute() or ".." in path.parts:
                    continue
                if path.parts[0].endswith(".data"):
                    if len(path.parts) < 3 or path.parts[1] not in ("purelib", "platlib"):
                        continue
                    path = PurePosixPath(*path.parts[2:])
                yield path.as_posix(), unpacking.read(item), bool(item.external_attr >> 16 & 0o100)


def zipped(entries: dict[str, tuple[bytes, bool]]) -> bytes:
    """The same entries make the same bytes: sorted, at one fixed time, Unix modes."""
    written = io.BytesIO()
    with zipfile.ZipFile(written, "w", zipfile.ZIP_DEFLATED) as archive:
        for name in sorted(entries):
            data, runs = entries[name]
            info = zipfile.ZipInfo(name, FIXED_TIME)
            info.create_system = 3
            info.external_attr = (0o100755 if runs else 0o100644) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, data)
    return written.getvalue()


def within_limits(name: str, entries: dict[str, tuple[bytes, bool]], body: bytes) -> None:
    """A package every sandbox takes: its size, its size unpacked, and its entries with the directories they name."""
    directories = {PurePosixPath(path).parent.as_posix() for path in entries} - {"."}
    unpacked = sum(len(data) for data, _ in entries.values())
    if len(body) > MAX_PACKAGE_BYTES:
        raise BuildError(f"{name} is {len(body)} bytes: a package is at most 1 GiB.")
    if unpacked > MAX_UNPACKED_BYTES:
        raise BuildError(f"{name} is {unpacked} bytes unpacked: a package is at most 2 GiB unpacked.")
    if len(entries) > MAX_ENTRIES or len(directories) > MAX_ENTRIES:
        raise BuildError(f"{name} has {len(entries)} entries in {len(directories)} directories: at most 100,000 each.")


def read(path: Path) -> bytes:
    """A file's bytes; a text file's with Unix line endings, wherever it was checked out."""
    data = path.read_bytes()
    return data.replace(b"\r\n", b"\n") if path.suffix.lower() in TEXT else data


def files(folder: Path, leave_out: set[str]) -> list[Path]:
    found = []
    for path in sorted(folder.rglob("*")):
        parts = path.relative_to(folder).parts
        if path.is_symlink():
            raise BuildError(f"{path} is a link: a package holds plain files only.")
        if path.is_file() and not leave_out.intersection(parts) and "__pycache__" not in parts \
                and path.suffix not in (".pyc", ".pyo"):
            found.append(path)
    return found


class Agent:
    """One agent's directory: its manifest, its package for each CPU architecture, its samples and its readme."""

    #: What describes the code or travels beside it, never in the package's app/.
    BESIDE = {"manifest.json", "README.md", "requirements.txt", "samples.json", "samples", "tests"}

    def __init__(self, folder: Path):
        self.folder = folder
        self.written = read(folder / "manifest.json")
        self.manifest = json.loads(self.written)
        self.id, self.version = self.manifest["agent_id"], self.manifest["agent_version"]
        if self.id != folder.name:
            raise BuildError(f"{folder} holds the agent {self.id}: a directory is named for its agent.")

    def package(self, machine: str, scratch: Path, carried: Path | None) -> bytes:
        entries = {"manifest.json": (self.written, False), "app/start.py": (START, False),
                   "app/manifest.json": (self.written, False)}
        for path in files(REPOSITORY / "standard", set()):
            entries[f"app/standard/{path.relative_to(REPOSITORY / 'standard').as_posix()}"] = (read(path), False)
        for path in files(self.folder, self.BESIDE):
            entries[f"app/agents/{self.id}/{path.relative_to(self.folder).as_posix()}"] = (read(path), False)
        if (self.folder / "requirements.txt").is_file():
            for wheel in Wheels.fetched(self.folder / "requirements.txt", MACHINES[machine], scratch / machine):
                for name, data, runs in Wheels.unpacked(wheel):
                    entries.setdefault(f"app/site/{name}", (data, runs))
        beside = carried / self.id / machine if carried else None
        if beside is not None and beside.is_dir():
            for path in files(beside, set()):
                entries[f"app/{path.relative_to(beside).as_posix()}"] = (path.read_bytes(),
                                                                         bool(path.stat().st_mode & 0o100))
        body = zipped(entries)
        within_limits(f"{self.id} {self.version} {machine}", entries, body)
        return body

    def samples(self) -> bytes | None:
        """samples.json and the files it names, zipped (docs/6-api/14-agents.md#samples)."""
        if not (self.folder / "samples.json").is_file():
            return None
        named = json.loads(read(self.folder / "samples.json"))
        entries = {"samples.json": (read(self.folder / "samples.json"), False)}
        for file in named.get("files") or []:
            entries[file["path"]] = (read(self.folder / file["path"]), False)
        return zipped(entries)

    @property
    def readme(self) -> str:
        found = self.folder / "README.md"
        text = read(found).decode("utf-8") if found.is_file() else ""
        if len(text.encode()) > 64 * 1024:
            raise BuildError(f"{found} is more than a source's readme holds (64 KiB): make it shorter.")
        return text


class Catalog:
    """catalog.json, the source's answer, and each version's files at <id>/<version>/, kept for good: uploaded as
    its GitHub release v<version>, since git takes no file over 100 MB, and named in catalog.json by the release's
    address."""

    RELEASES = "https://github.com/decentai-io/decentai-browser-agent/releases/download"

    def __init__(self, out: Path, carried: Path | None):
        self.out, self.carried = out, carried
        self.entries: list[dict] = []

    def add(self, agent: Agent) -> None:
        with tempfile.TemporaryDirectory(prefix="build-") as scratch:
            packages = {machine: self.kept(agent, f"{machine}.zip",
                                           agent.package(machine, Path(scratch), self.carried))
                        for machine in MACHINES}
        entry = {"manifest": agent.manifest, "packages": packages}
        samples = agent.samples()
        if samples is not None:
            entry["samples"] = self.kept(agent, "samples.zip", samples)
        if agent.readme:
            entry["readme"] = agent.readme
        self.entries.append(entry)

    def kept(self, agent: Agent, name: str, body: bytes) -> dict:
        path = self.out / agent.id / agent.version / name
        if path.exists() and path.read_bytes() != body:
            raise BuildError(f"{agent.id}/{agent.version}/{name} is published already with other bytes: raise "
                             f"{agent.id}'s version.")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(body)
        return {"url": f"{self.RELEASES}/v{agent.version}/{name}",
                "digest": f"sha256:{hashlib.sha256(body).hexdigest()}", "size": len(body)}

    def write(self, keep: list[dict]) -> Path:
        """catalog.json: these entries, and those kept of agents not built this time."""
        built = {entry["manifest"]["agent_id"] for entry in self.entries}
        entries = sorted([*self.entries, *[e for e in keep if e["manifest"]["agent_id"] not in built]],
                         key=lambda e: e["manifest"]["agent_id"])
        path = self.out / "catalog.json"
        path.write_text(json.dumps({"schema": "decentai-v1", "agents": entries}, indent=2, ensure_ascii=False)
                        + "\n", encoding="utf-8", newline="\n")
        return path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m publish.build", description=__doc__.split("\n\n")[0])
    parser.add_argument("agents", nargs="*", help="agents to build; every one when none is named")
    parser.add_argument("--out", default=str(REPOSITORY / "catalog"))
    parser.add_argument("--carried", help="a directory of <agent>/<architecture>/ trees each package carries in app/")
    asked = parser.parse_args(argv)
    out = Path(asked.out)
    folders = sorted(p for p in (REPOSITORY / "agents").iterdir() if (p / "manifest.json").is_file())
    folders = [f for f in folders if not asked.agents or f.name in asked.agents]
    previous = json.loads((out / "catalog.json").read_text(encoding="utf-8")) if (out / "catalog.json").exists() else {}
    keep = previous.get("agents", []) if previous.get("schema") == "decentai-v1" and asked.agents else []
    catalog = Catalog(out, Path(asked.carried) if asked.carried else None)
    try:
        for folder in folders:
            catalog.add(Agent(folder))
            print(f"{folder.name} {catalog.entries[-1]['manifest']['agent_version']}", flush=True)
    except BuildError as failed:
        print(f"Not built: {failed}", file=sys.stderr)
        return 1
    print(catalog.write(keep))
    return 0


if __name__ == "__main__":
    sys.exit(main())
