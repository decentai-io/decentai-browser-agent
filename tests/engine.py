"""The engine's own checks, from its checkout beside this repository (decentai/src/services/api/src). The engine is
closed source: where its checkout is not beside this one, the tests that need it are skipped."""

import sys

import pytest

from tests.harness import REPOSITORY

API_NODE = REPOSITORY.parent / "decentai" / "src" / "services" / "api" / "src"


def manifest_check():
    """The api node's Manifest, which checks a manifest whole as an install does: its `read(bytes)` refuses one that
    doesn't fit, with words that say which field and why."""
    if not (API_NODE / "api" / "core" / "manifest.py").is_file():
        pytest.skip("the engine's own checks need its checkout beside this repository")
    if str(API_NODE) not in sys.path:
        sys.path.append(str(API_NODE))
    from api.core.manifest import Manifest
    from api.core.refusal import Refused
    return Manifest, Refused
