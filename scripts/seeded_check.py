"""Seeded mistakes on real dbt models: does snowgate catch them?

For every real model where the mistake can be made, make it, diff against the original
manifest the way `snowgate check` does, and run the rules:
  SG001  an incremental model turned into a table
  SG002  the inline {% if is_incremental() %} ... {% endif %} filter deleted
  SG003  the ON condition of one inner join (condition on one line) deleted
Reports, per mistake: models tried, caught, missed (named), and models SG003 cannot read
(their SQL does not parse after Jinja flattening: a coverage gap, counted apart).
Read every miss: the edit is textual, so it can leave a real filter behind (a compound
`if is_incremental() and ...` guard, a filter in a macro). Results: docs/rule-testing.md.

Usage: uv run python scripts/seeded_check.py <manifest.json> [<manifest.json> ...]
"""

from __future__ import annotations

import re
import sys
from dataclasses import replace

import sqlglot

from snowgate.manifest import Model, diff_manifests, load_manifest
from snowgate.rules import analysis_sql, has_incremental_filter, run_rules

IF_INC = re.compile(r"\{%-?\s*if\s+is_incremental\s*\(\s*\)\s*-?%\}.*?\{%-?\s*endif\s*-?%\}", re.S)
# One line holding "... join <relation> on <condition>", next line not continuing it.
JOIN_ON = re.compile(
    r"^(?P<pre>[^\n]*\bjoin\b[^\n]*?)\s+on\s+(?P<cond>[^\n]+?)[ \t]*\r?$"
    r"(?!\r?\n\s*(?:and\b|or\b|\)|,))",
    re.I | re.M,
)
OTHER_JOIN = re.compile(
    r"\b(?:left|right|full|outer|cross|natural|asof|lateral|semi|anti)\s+join\b", re.I
)


def parses(sql: str) -> bool:
    try:
        return any(t is not None for t in sqlglot.parse(sql, read="snowflake"))
    except Exception:  # noqa: BLE001
        return False


def drop_one_join_condition(raw: str) -> str | None:
    for m in JOIN_ON.finditer(raw):
        pre, cond = m.group("pre"), m.group("cond")
        if "--" in pre:
            continue  # the "join" is in a SQL comment
        keyword = list(re.finditer(r"\bjoin\b", pre, re.I))[-1]
        tail = pre[max(0, keyword.start() - 12) : keyword.end()]
        if OTHER_JOIN.search(tail) or cond.count("(") != cond.count(")"):
            continue
        if re.search(r"--|\{%|\bon\b", cond, re.I):
            continue
        return raw[: m.start()] + pre + raw[m.end() :]
    return None


def mutations(model: Model):
    if model.materialized == "incremental":
        yield (
            "SG001",
            replace(model, materialized="table", config={**model.config, "materialized": "table"}),
        )
        # Only models the rules see as filtered: on one already unfiltered, SG002 fires
        # before the edit too, so a "catch" would prove nothing.
        if IF_INC.search(model.raw_code) and has_incremental_filter(model):
            yield "SG002", replace(model, raw_code=IF_INC.sub("", model.raw_code))
    mutated = drop_one_join_condition(model.raw_code)
    if mutated is not None:
        yield "SG003", replace(model, raw_code=mutated)


def run(path: str) -> None:
    base = load_manifest(path)
    tally: dict[str, dict[str, list[str]]] = {}
    for uid, model in base.items():
        for rule, head_model in mutations(model):
            t = tally.setdefault(rule, {"caught": [], "missed": [], "unreadable": [], "noise": []})
            if rule == "SG003" and not parses(analysis_sql(model)):
                t["unreadable"].append(model.name)
                continue
            if rule == "SG003" and not parses(analysis_sql(head_model)):
                t["unreadable"].append(model.name + " (after edit)")
                continue
            head = dict(base)
            head[uid] = head_model
            changes = diff_manifests(base, head)
            findings = run_rules(changes)
            want = [f for f in findings if f.rule_id == rule]
            if rule == "SG003":
                want = [f for f in want if f.severity == "medium"]
            (t["caught"] if want else t["missed"]).append(model.name)
            extra = sorted({f.rule_id for f in findings} - {rule})
            if extra:
                t["noise"].append(f"{model.name}: {','.join(extra)}")
    print(path)
    for rule in sorted(tally):
        t = tally[rule]
        tried = len(t["caught"]) + len(t["missed"])
        print(
            f"  {rule}: caught {len(t['caught'])} of {tried}; "
            f"SG003 cannot read {len(t['unreadable'])}; other rules also fired on {len(t['noise'])}"
        )
        for name in t["missed"][:8]:
            print(f"    missed: {name}")
        for line in t["noise"][:4]:
            print(f"    also fired: {line}")


if __name__ == "__main__":
    for p in sys.argv[1:]:
        run(p)
