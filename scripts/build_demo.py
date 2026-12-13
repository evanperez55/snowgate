"""Compile the demo dbt project twice (main and the PR overlay) and save the manifests.

Usage: uv run --group demo python scripts/build_demo.py

Writes tests/fixtures/demo/{base,head}_manifest.json, trimmed to model nodes so the
fixtures stay small. The manifests are real dbt output, so the parser is tested against
what dbt actually emits, not hand-written JSON.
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
OUT = ROOT / "tests" / "fixtures" / "demo"

KEEP_NODE_KEYS = (
    "resource_type",
    "name",
    "unique_id",
    "config",
    "raw_code",
    "compiled_code",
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
    cmd = [
        "dbt",
        "compile",
        "--project-dir",
        str(project),
        "--profiles-dir",
        str(project),
        "--quiet",
    ]
    # profiles.yml uses a relative DuckDB path, so run from inside the project.
    subprocess.run(cmd, check=True, cwd=project)
    return json.loads((project / "target" / "manifest.json").read_text(encoding="utf-8"))


def trim(manifest: dict) -> dict:
    nodes = {}
    for uid, node in manifest["nodes"].items():
        if node.get("resource_type") != "model":
            continue
        slim = {k: node.get(k) for k in KEEP_NODE_KEYS}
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


def main() -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        base_dir = Path(tmp) / "base"
        head_dir = Path(tmp) / "head"
        ignore = shutil.ignore_patterns("target", "logs", "dbt_packages")
        shutil.copytree(SHOP, base_dir, ignore=ignore)
        shutil.copytree(SHOP, head_dir, ignore=ignore)
        for src in (OVERLAY / "models").rglob("*.sql"):
            dest = head_dir / src.relative_to(OVERLAY)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)
        for line in (OVERLAY / "DELETED").read_text(encoding="utf-8").splitlines():
            if line.strip():
                (head_dir / line.strip()).unlink()

        for name, project in (("base", base_dir), ("head", head_dir)):
            manifest = trim(compile_project(project))
            path = OUT / f"{name}_manifest.json"
            with open(path, "w", encoding="utf-8", newline="") as fh:
                json.dump(manifest, fh, indent=2)
                fh.write("\n")
            print(f"wrote {path.relative_to(ROOT)} ({len(manifest['nodes'])} models)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
