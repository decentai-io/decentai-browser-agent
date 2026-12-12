import os
import sys

import pytest

from standard.net import BaseAddress
from tests.harness import ROOT, Agents, Installed, Place, stands_for  # noqa: F401

# The stubs serve plain http under the services' own names: a secret's base address may be one, here alone.
os.environ[BaseAddress.UNDER_TEST] = "1"
# The engine's checks are loaded from its checkout, which the tests never write in.
sys.dont_write_bytecode = True


@pytest.fixture
def agents():
    """Every agent, by its own id: each a run of its own, started at its first call, as a session starts one."""
    return Agents()


@pytest.fixture(autouse=True)
def _place():
    """Each test runs on one loop, with a network proxy of its own; its runs end with it."""
    place = Place()
    yield place
    place.end()


def resource(manifest: dict, kind: str, resource_id: str) -> dict:
    """One kind of record that the manifest declares, by "secrets" or "data", and its id."""
    return next(r for r in manifest["records"][kind] if r["id"] == resource_id)


def declaring(agent: Installed, hosts) -> Installed:
    """The agent as if its manifest declared these hosts, where a test's stub is not where the real service is."""
    return agent.declaring(hosts)
