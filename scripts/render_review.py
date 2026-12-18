"""Build the no-install review and CLI starter ZIP: uv run python scripts/render_review.py."""

import json
import tempfile
from difflib import unified_diff
from pathlib import Path
from zipfile import ZipFile, ZipInfo

from snowgate import cli
from snowgate.report import _money

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests/fixtures/demo"
SITE = ROOT / "site/demo"
FILES = {
    "prod/manifest.json": "base_manifest.json",
    "target/manifest.json": "head_manifest.json",
    "history.json": "history.json",
    "explain.json": "explain.json",
}
LIMIT = 500
PRICE = 3


def package(path: Path) -> None:
    # Fixed timestamps and stored entries make the artifact reproducible.
    with ZipFile(path, "w") as archive:
        for name, fixture in FILES.items():
            info = ZipInfo(name)
            info.create_system = 3
            archive.writestr(info, (FIXTURES / fixture).read_bytes())


def check(head: Path, *, rules_only: bool = False) -> dict:
    report = head.with_name("report.json")
    args = [
        "check",
        "--base", str(FIXTURES / "base_manifest.json"),
        "--head", str(head),
        "--format", "json",
        "--output", str(report),
    ]  # fmt: skip
    pricing = [
        "--history", str(FIXTURES / "history.json"),
        "--explain-file", str(FIXTURES / "explain.json"),
        "--warehouse-size", "TRANSFORM_WH=MEDIUM",
        "--warehouse-size", "TRANSFORM_XL_WH=XLARGE",
        "--credit-price", str(PRICE),
        "--fail-above", str(LIMIT),
    ]  # fmt: skip
    args += ["--fail-on", "high"] if rules_only else pricing
    code = cli.main(args)
    if code not in (0, 1):
        raise ValueError(f"Demo check exited {code}")
    data = json.loads(report.read_text(encoding="utf-8"))
    if data["lower_bounds"] or (data["sized"] if rules_only else data["unsized"]):
        raise ValueError("Unexpected pricing evidence in the sample")
    return data


def diff(base: dict, head: dict, uid: str) -> list[str]:
    before = base["nodes"].get(uid, {}).get("raw_code", "")
    after = head["nodes"].get(uid, {}).get("raw_code", "")
    lines = unified_diff(before.splitlines(), after.splitlines(), n=0, lineterm="")
    return [line for line in list(lines)[2:] if line.startswith(("+", "-"))]


def findings(report: dict, uid: str) -> list[dict]:
    return [
        {"id": f["rule_id"], "severity": f["severity"], "message": f["message"]}
        for f in report["findings"]
        if f["unique_id"] == uid
    ]


def render() -> str:
    base = json.loads((FIXTURES / "base_manifest.json").read_text(encoding="utf-8"))
    head = json.loads((FIXTURES / "head_manifest.json").read_text(encoding="utf-8"))
    models = []
    outcomes = []
    with tempfile.TemporaryDirectory() as folder:
        path = Path(folder) / "head.json"
        path.write_bytes((FIXTURES / "head_manifest.json").read_bytes())
        full = check(path)
        rules = check(path, rules_only=True)
        edits = sorted(full["estimates"], key=lambda e: -e["usd_month"]["point"])
        if len(edits) != 6:
            raise ValueError("Review the shop scenario before changing the six model choices")
        for e in edits:
            uid = e["unique_id"]
            models.append(
                {
                    "name": e["name"],
                    "summary": e["summary"],
                    "amount": _money(e["usd_month"]["point"]),
                    "basis": e["basis"],
                    "diff": diff(base, head, uid),
                    "pricedRules": findings(full, uid),
                    "manifestRules": findings(rules, uid),
                }
            )
        # A bit per model, in display order. Replay the CLI rather than adding
        # rounded amounts in JavaScript or assuming independent model costs.
        for mask in range(1 << len(edits)):
            nodes = base["nodes"].copy()
            selected = []
            for i, edit in enumerate(edits):
                if mask & (1 << i):
                    uid = edit["unique_id"]
                    selected.append(edit)
                    if uid in head["nodes"]:
                        nodes[uid] = head["nodes"][uid]
                    else:
                        del nodes[uid]
            path.write_text(json.dumps({**head, "nodes": nodes}), encoding="utf-8", newline="")
            result = check(path)
            manifest = check(path, rules_only=True)
            if sorted(result["estimates"], key=lambda e: -e["usd_month"]["point"]) != selected:
                raise ValueError(f"Per-model evidence changed in revision {mask}")
            for data, source in ((result, full), (manifest, rules)):
                ids = {e["unique_id"] for e in selected}
                if data["findings"] != [f for f in source["findings"] if f["unique_id"] in ids]:
                    raise ValueError(f"Findings changed in revision {mask}")
            forecast = result["total_usd_month"]
            outcomes.append(
                {
                    "point": _money(forecast["point"]),
                    "low": _money(forecast["low"]),
                    "high": _money(forecast["high"]),
                    "failed": result["gate"]["failed"],
                    "rulesFailed": manifest["gate"]["failed"],
                }
            )
    payload = {"limit": LIMIT, "price": PRICE, "models": models, "outcomes": outcomes}
    return "// Generated by scripts/render_review.py\nconst shop = " + json.dumps(payload) + ";\n"


if __name__ == "__main__":
    SITE.mkdir(exist_ok=True)
    (SITE / "shop.js").write_text(render(), encoding="utf-8", newline="")
    package(SITE / "shop.zip")
