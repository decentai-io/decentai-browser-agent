"""catalog/catalog.json is a source's answer (decentai docs/6-api/13-agents.md): it offers the agent at its
directory's version and manifest, and names packages that are the bytes they say (each at its version's release, as
built in catalog/), each a zip with manifest.json and app/ at its top, which the api node's check passes, within a
sandbox's least limits."""

import hashlib
import json
import zipfile

import pytest

from publish.build import MAX_ENTRIES, MAX_PACKAGE_BYTES, MAX_UNPACKED_BYTES, Catalog
from tests.engine import manifest_check
from tests.harness import REPOSITORY, ROOT

CATALOG = REPOSITORY / "catalog"
FOLDERS = sorted(path for path in ROOT.iterdir() if (path / "manifest.json").is_file())


def manifest(folder):
    return json.loads((folder / "manifest.json").read_text(encoding="utf-8"))


def built(entry, file):
    """The file a version's release offers, as the build left it in catalog/<id>/<version>/."""
    agent_id, version = entry["manifest"]["agent_id"], entry["manifest"]["agent_version"]
    name = file["url"].rsplit("/", 1)[1]
    assert file["url"] == f"{Catalog.RELEASES}/v{version}/{name}"
    return CATALOG / agent_id / version / name


def test_the_catalog_offers_every_agent_as_its_directory_says():
    catalog = json.loads((CATALOG / "catalog.json").read_text(encoding="utf-8")) \
        if (CATALOG / "catalog.json").is_file() else {}
    if catalog.get("schema") != "decentai-v1" or any(
            not (CATALOG / folder.name / manifest(folder)["agent_version"]).is_dir() for folder in FOLDERS):
        pytest.skip("the catalog isn't built for this version: publish/build.sh")
    check, _ = manifest_check()
    assert len(catalog["agents"]) <= 1000 and len((CATALOG / "catalog.json").read_bytes()) <= 8 * 1024 * 1024
    offered = {entry["manifest"]["agent_id"]: entry for entry in catalog["agents"]}
    assert sorted(offered) == [folder.name for folder in FOLDERS]
    for folder in FOLDERS:
        entry = offered[folder.name]
        assert entry["manifest"] == manifest(folder)
        assert set(entry["packages"]) == {"x86_64", "arm64"}
        assert len(entry.get("readme", "").encode()) <= 64 * 1024
        for file in [*entry["packages"].values(), *([entry["samples"]] if "samples" in entry else [])]:
            body = built(entry, file).read_bytes()
            assert (len(body), "sha256:" + hashlib.sha256(body).hexdigest()) == (file["size"], file["digest"])
        for package in entry["packages"].values():
            assert package["size"] <= MAX_PACKAGE_BYTES
            with zipfile.ZipFile(built(entry, package)) as unpacked:
                names = unpacked.namelist()
                assert {name.split("/")[0] for name in names} == {"manifest.json", "app"}
                assert len(names) <= MAX_ENTRIES
                assert sum(info.file_size for info in unpacked.infolist()) <= MAX_UNPACKED_BYTES
                assert json.loads(unpacked.read("manifest.json")) == entry["manifest"]
                assert check.read(unpacked.read("manifest.json")) == entry["manifest"]
                assert "app/start.py" in names
                # The Chromium it carries, where the agent looks for it, its program one that runs.
                chrome = [info for info in unpacked.infolist()
                          if info.filename.startswith("app/chromium/browsers/") and info.filename.endswith("/chrome")]
                assert chrome and chrome[0].external_attr >> 16 & 0o100
                assert "app/chromium/fonts.conf" in names
