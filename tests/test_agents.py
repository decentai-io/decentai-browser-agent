"""The agent: its run starts and finds every function of its manifest, its readme shows what to ask it, and its
manifest passes the engine's own check, with each dependency one exact version."""

import json
import re

from tests.engine import manifest_check
from tests.harness import Agents, probe, requirements

#: A prompt to try, as a readme lists it: a line `- **Title**: "the prompt"`.
TRY = re.compile(r'^- \*\*(.+?)\*\*: "(.+)"$', re.MULTILINE)


def test_the_repository_offers_one_agent_that_implements_its_manifest(agents):
    """The run started by itself stays: it found a method for every function of its manifest."""
    assert set(agents) == {"browser"}
    for agent_id in agents:
        assert probe(agents[agent_id]) == [], agent_id


def test_every_agent_explains_itself_by_example():
    """At least three prompts a member can send as they are, each with a title, in every readme: what the agent's
    page shows first."""
    for agent_id, folder in Agents().folders.items():
        tried = TRY.findall((folder / "README.md").read_text(encoding="utf-8"))
        assert len(tried) >= 3, f"{agent_id} offers {len(tried)} prompts to try"
        for title, prompt in tried:
            assert title.strip() and prompt.strip() and len(prompt) <= 500, agent_id


def test_every_manifest_passes_the_engines_check_and_pins_its_dependencies():
    manifest, refused = manifest_check()
    for agent_id, folder in Agents().folders.items():
        written = (folder / "manifest.json").read_bytes()
        try:
            found = manifest.read(written)
        except refused as wrong:
            raise AssertionError(f"{agent_id}: {getattr(wrong, 'detail', wrong)}") from None
        assert found["agent_id"] == agent_id
        assert json.loads(written) == found
        for requirement in requirements(folder):
            assert re.fullmatch(r"[A-Za-z0-9_.-]+==[A-Za-z0-9_.+-]+", requirement), (agent_id, requirement)
