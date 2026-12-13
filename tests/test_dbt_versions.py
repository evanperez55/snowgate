"""Manifests written by older dbt versions give the report dbt 1.12's give.

The fixtures are the demo project compiled by that dbt version
(scripts/build_version_fixtures.py). On 2026-12-13 every minor version from 1.2 to 1.11
was compiled and compared the same way; the oldest layout (v6, with `raw_sql`) and the
last one before v12 are kept here.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from snowgate import cli

ROOT = Path(__file__).resolve().parents[1]
VERSIONS = ROOT / "tests" / "fixtures" / "dbt-versions"


def _normalized(report: str) -> str:
    # dbt-duckdb before 1.4 names the database "main", later versions after the file
    # ("shop"): the one difference, and it is in the adapter, not in snowgate.
    return report.replace('"main"."main"', '"shop"."main"')


@pytest.mark.parametrize(
    "label, dbt_version, schema, sql_key",
    [("1.2", "1.2.", "v6", "raw_sql"), ("1.7", "1.7.", "v11", "raw_code")],
)
def test_an_older_manifest_gives_the_published_demo_report(
    demo_paths, tmp_path, label, dbt_version, schema, sql_key
):
    base, head = VERSIONS / label / "base_manifest.json", VERSIONS / label / "head_manifest.json"
    manifest = json.loads(base.read_text(encoding="utf-8"))
    # The fixture really is that version's layout, not a copy of the 1.12 one.
    assert manifest["metadata"]["dbt_version"].startswith(dbt_version)
    assert manifest["metadata"]["dbt_schema_version"].endswith(f"/{schema}.json")
    assert all(sql_key in node for node in manifest["nodes"].values())

    out = tmp_path / "report.md"
    code = cli.main(
        [
            "check",
            "--base", str(base),
            "--head", str(head),
            "--history", str(demo_paths["history"]),
            "--explain-file", str(demo_paths["explain"]),
            "--warehouse-size", "TRANSFORM_WH=MEDIUM",
            "--warehouse-size", "TRANSFORM_XL_WH=XLARGE",
            "--fail-above", "500",
            "--output", str(out),
        ]
    )  # fmt: skip
    assert code == cli.EXIT_GATE
    published = (ROOT / "docs" / "demo-comment.md").read_text(encoding="utf-8")
    assert _normalized(out.read_text(encoding="utf-8")) == published
