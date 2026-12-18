"""Reproduce the interactive review from both the shop and the published download."""

import json
import re
import runpy
import shlex
from pathlib import Path
from zipfile import ZipFile

from snowgate import cli

ROOT = Path(__file__).resolve().parents[1]
SITE = ROOT / "site/demo"


def test_all_review_revisions_match_the_cli():
    generator = runpy.run_path(str(ROOT / "scripts/render_review.py"))
    current = (SITE / "shop.js").read_text(encoding="utf-8")
    assert current == generator["render"](), "Run uv run python scripts/render_review.py"
    shop = json.loads(current.split("const shop = ")[1].removesuffix(";\n"))
    assert len(shop["outcomes"]) == 2 ** len(shop["models"])
    assert all(model["diff"] for model in shop["models"])
    # The challenge must have a solution that keeps three edits. A budget
    # failure and a severity failure must not collapse into the same check.
    assert any(
        i.bit_count() == 3 and not result["failed"] for i, result in enumerate(shop["outcomes"])
    )
    assert any(r["failed"] != r["rulesFailed"] for r in shop["outcomes"])


def test_download_replays_the_original_budget_check_and_readme(tmp_path, monkeypatch):
    files = {
        "prod/manifest.json": "base_manifest.json",
        "target/manifest.json": "head_manifest.json",
        "history.json": "history.json",
        "explain.json": "explain.json",
    }
    with ZipFile(SITE / "shop.zip") as archive:
        assert sorted(archive.namelist()) == sorted(files)
        for name, fixture in files.items():
            assert archive.read(name) == (ROOT / "tests/fixtures/demo" / fixture).read_bytes()
        archive.extractall(tmp_path)
    monkeypatch.chdir(tmp_path)
    for path, expected in ((SITE / "index.html", 1), (ROOT / "README.md", 0)):
        match = re.search(r"^snowgate check ([^<\n]+)", path.read_text(encoding="utf-8"), re.M)
        assert match
        report = tmp_path / "check.md"
        assert cli.main(["check", *shlex.split(match[1]), "--output", str(report)]) == expected
        markdown = report.read_text(encoding="utf-8")
        assert "SG001" in markdown and "fct_orders" in markdown
        if expected == 1:
            assert markdown == (ROOT / "docs/demo-comment.md").read_text(encoding="utf-8")
            assert json.loads(Path("forecast.json").read_text(encoding="utf-8"))["gate"]["failed"]
        else:
            assert "cost change not sized" in markdown
