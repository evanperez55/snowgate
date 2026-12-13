"""Regenerate the published demo outputs from the real CLI.

Usage: uv run python scripts/render_demo.py
tests/test_docs.py fails when these files are stale.
"""

from __future__ import annotations

from pathlib import Path

from snowgate import cli

ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "tests" / "fixtures" / "demo"

CHECK_ARGS = [
    "check",
    "--base", str(DEMO / "base_manifest.json"),
    "--head", str(DEMO / "head_manifest.json"),
    "--history", str(DEMO / "history.json"),
    "--explain-file", str(DEMO / "explain.json"),
    "--warehouse-size", "TRANSFORM_WH=MEDIUM",
    "--warehouse-size", "TRANSFORM_XL_WH=XLARGE",
    "--fail-above", "500",
]  # fmt: skip

AUDIT_ARGS = [
    "audit",
    "--manifest", str(DEMO / "head_manifest.json"),
    "--history", str(DEMO / "history.json"),
]  # fmt: skip


def main() -> None:
    cli.main([*CHECK_ARGS, "--output", str(ROOT / "docs" / "demo-comment.md")])
    cli.main([*AUDIT_ARGS, "--output", str(ROOT / "docs" / "demo-audit.md")])
    print("wrote docs/demo-comment.md, docs/demo-audit.md")


if __name__ == "__main__":
    main()
