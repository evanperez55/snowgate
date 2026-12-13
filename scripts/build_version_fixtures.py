"""Compile the demo dbt project with another dbt version and save its manifests.

snowgate reads `manifest.json`, whose layout changed across dbt releases (v6 in dbt 1.2,
v12 since 1.8; `raw_sql` / `compiled_sql` before 1.3). tests/test_dbt_versions.py checks
that the manifests saved here give the report the dbt 1.12 demo manifests give.

Run it with the dbt version to test on the PATH, outside the project environment:

    uv run --no-project --python 3.11 --with "dbt-core==1.7.*" --with "dbt-duckdb==1.7.*" \
        python scripts/build_version_fixtures.py 1.7

Writes tests/fixtures/dbt-versions/<label>/{base,head}_manifest.json, trimmed to the
model nodes like the demo fixtures. Standard library only, so any Python dbt runs on can
run it.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SHOP = ROOT / "examples" / "shop"
OVERLAY = ROOT / "examples" / "shop-pr"
OUT = ROOT / "tests" / "fixtures" / "dbt-versions"

# raw_sql / compiled_sql are what dbt before 1.3 called raw_code / compiled_code.
KEEP_NODE_KEYS = (
    "resource_type",
    "name",
    "unique_id",
    "config",
    "raw_code",
    "compiled_code",
    "raw_sql",
    "compiled_sql",
    "depends_on",
    "original_file_path",
    "checksum",
)
KEEP_CONFIG_KEYS = (
    "materialized",
    "incremental_strategy",
    "unique_key",
    "snowflake_warehouse",
    "cluster_by",
    "automatic_clustering",
    "full_refresh",
    "incremental_predicates",
    "enabled",
    "tags",
)


def compile_project(project: Path) -> dict:
    cmd = ["dbt", "compile", "--project-dir", str(project), "--profiles-dir", str(project)]
    # profiles.yml uses a relative DuckDB path, so run from inside the project.
    subprocess.run(cmd, check=True, cwd=project, capture_output=True)
    return json.loads((project / "target" / "manifest.json").read_text(encoding="utf-8"))


def trim(manifest: dict) -> dict:
    nodes = {}
    for uid, node in manifest["nodes"].items():
        if node.get("resource_type") != "model":
            continue
        slim = {k: node[k] for k in KEEP_NODE_KEYS if k in node}
        slim["config"] = {k: node["config"].get(k) for k in KEEP_CONFIG_KEYS}
        slim["depends_on"] = {"nodes": node["depends_on"]["nodes"]}
        slim["original_file_path"] = slim["original_file_path"].replace("\\", "/")
        nodes[uid] = slim
    meta = manifest.get("metadata", {})
    return {
        "metadata": {
            "dbt_version": meta.get("dbt_version"),
            "dbt_schema_version": meta.get("dbt_schema_version"),
        },
        "nodes": dict(sorted(nodes.items())),
    }


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__)
        return 2
    dest = OUT / argv[0]
    dest.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        base_dir, head_dir = Path(tmp) / "base", Path(tmp) / "head"
        ignore = shutil.ignore_patterns("target", "logs", "dbt_packages")
        shutil.copytree(SHOP, base_dir, ignore=ignore)
        shutil.copytree(SHOP, head_dir, ignore=ignore)
        for src in (OVERLAY / "models").rglob("*.sql"):
            target = head_dir / src.relative_to(OVERLAY)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, target)
        for line in (OVERLAY / "DELETED").read_text(encoding="utf-8").splitlines():
            if line.strip():
                (head_dir / line.strip()).unlink()
        for name, project in (("base", base_dir), ("head", head_dir)):
            manifest = trim(compile_project(project))
            path = dest / f"{name}_manifest.json"
            with open(path, "w", encoding="utf-8", newline="") as fh:
                json.dump(manifest, fh, indent=2)
                fh.write("\n")
            version = manifest["metadata"]["dbt_version"]
            print(
                f"wrote {path.relative_to(ROOT)} (dbt {version}, {len(manifest['nodes'])} models)"
            )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
