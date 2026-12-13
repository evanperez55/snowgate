from __future__ import annotations

from pathlib import Path

import pytest

from snowgate.history import load_history
from snowgate.manifest import diff_manifests, load_manifest

DEMO = Path(__file__).parent / "fixtures" / "demo"


@pytest.fixture
def demo_paths() -> dict[str, Path]:
    return {
        "base": DEMO / "base_manifest.json",
        "head": DEMO / "head_manifest.json",
        "history": DEMO / "history.json",
        "explain": DEMO / "explain.json",
    }


@pytest.fixture
def demo_changes(demo_paths):
    return diff_manifests(load_manifest(demo_paths["base"]), load_manifest(demo_paths["head"]))


@pytest.fixture
def demo_history(demo_paths):
    return load_history(demo_paths["history"])


DEMO_SIZES = {"TRANSFORM_WH": "MEDIUM", "TRANSFORM_XL_WH": "XLARGE"}
