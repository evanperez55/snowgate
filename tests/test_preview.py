"""The preview must always track the original held-out readings, including misses."""

import json
import re
import runpy
import shlex
from pathlib import Path

from snowgate import cli

ROOT = Path(__file__).resolve().parents[1]


def test_preview_matches_published_benchmark():
    script = ROOT / "scripts/render_benchmark.py"
    generator = runpy.run_path(str(script))
    source = generator["OUTPUT"].read_text(encoding="utf-8")
    assert source == generator["render"]()
    rows = json.loads(source.split("const benchmark = ")[1].removesuffix(";\n"))
    assert len(rows) == 19
    assert sum(r["ci"]["status"] == "inside" for r in rows) == 16
    assert sum(r["explain"]["status"] == "floor" for r in rows) == 4
    assert sum(r["explain"]["status"] == "not sized" for r in rows) == 1
    assert next(r for r in rows if r["pr"] == "e")["actual"] == 0.00551


def test_trial_command_produces_local_report_without_pricing(tmp_path, monkeypatch):
    page = (ROOT / "site/trial/index.html").read_text(encoding="utf-8")
    command = re.search(r"^(snowgate check .*?)</code>", page, re.MULTILINE)
    assert command
    monkeypatch.chdir(tmp_path)
    for folder, fixture in (("prod", "base"), ("target", "head")):
        (tmp_path / folder).mkdir()
        data = (ROOT / f"tests/fixtures/demo/{fixture}_manifest.json").read_bytes()
        (tmp_path / folder / "manifest.json").write_bytes(data)
    assert cli.main(shlex.split(command[1])[1:]) == 0
    report = json.loads((tmp_path / "forecast.json").read_text(encoding="utf-8"))
    assert any(f["rule_id"] == "SG001" for f in report["findings"])
    assert report["estimates"] and all(e["credits_month"] is None for e in report["estimates"])
