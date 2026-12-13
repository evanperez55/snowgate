"""Bytes a query would scan, without running it.

Snowflake's `EXPLAIN USING JSON` compiles a query and reports `GlobalStats.bytesAssigned`
after partition pruning. It runs on cloud services only (no warehouse needed), which
makes it the closest Snowflake has to BigQuery's dry run.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

from .manifest import Model

Side = Literal["base", "head"]


class Explainer(Protocol):
    def bytes_for(self, model: Model, side: Side) -> int | None: ...


class NullExplainer:
    def bytes_for(self, model: Model, side: Side) -> int | None:
        return None


class FileExplainer:
    """Bytes read from a JSON file: {"model.x.y": {"base": 123, "head": 456}}.

    Used by tests and demos, and by teams that run EXPLAIN in their own tooling.
    """

    def __init__(self, path: str | Path):
        self.data: dict[str, dict[str, Any]] = json.loads(Path(path).read_text(encoding="utf-8"))

    def bytes_for(self, model: Model, side: Side) -> int | None:
        value = (self.data.get(model.unique_id) or {}).get(side)
        return int(value) if value is not None else None


def parse_explain_json(payload: str | dict[str, Any]) -> int | None:
    data = json.loads(payload) if isinstance(payload, str) else payload
    stats = data.get("GlobalStats") or data.get("globalStats") or {}
    value = stats.get("bytesAssigned")
    return int(value) if value is not None else None


# Operators that add no work of their own: output, scans (counted by bytes), filters, the
# bloom filter Snowflake places under a join, and CTE plumbing.
_PASSIVE = {"Result", "TableScan", "Filter", "JoinFilter", "WithClause", "WithReference"}


@dataclass
class Plan:
    """What EXPLAIN shows beyond total bytes: per table, the bytes assigned and how many
    columns the query reads from it; and how many operators of each kind the plan has."""

    bytes: int | None
    # table -> (bytes assigned, bytes assigned x columns read), summed over its scans.
    scans: dict[str, tuple[float, float]] = field(default_factory=dict)
    operators: dict[str, int] = field(default_factory=dict)
    # Aggregates over distinct values (COUNT(DISTINCT x), ...): no operator of their own
    # in the plan, and far more work per row than a sum over the same bytes.
    distinct: int = 0


_DISTINCT = re.compile(r"\(\s*DISTINCT\b", re.IGNORECASE)


def parse_plan(payload: str | dict[str, Any]) -> Plan:
    data = json.loads(payload) if isinstance(payload, str) else payload
    plan = Plan(parse_explain_json(data))
    for stage in data.get("Operations") or []:
        for op in stage:
            kind = str(op.get("operation") or "")
            plan.operators[kind] = plan.operators.get(kind, 0) + 1
            if kind == "Aggregate":
                plan.distinct += sum(
                    len(_DISTINCT.findall(str(e)))
                    for e in op.get("expressions") or []
                    if str(e).startswith("aggExprs")
                )
            if kind == "TableScan" and op.get("objects") and op.get("bytesAssigned") is not None:
                table = str(op["objects"][0])
                assigned = float(op["bytesAssigned"])
                columns = max(1, len(op.get("expressions") or []))
                b, w = plan.scans.get(table, (0.0, 0.0))
                plan.scans[table] = (b + assigned, w + assigned * columns)
    return plan


def compare_plans(base: Plan, head: Plan) -> tuple[float, list[str]] | None:
    """(column-weighted bytes ratio, work the head plan gains: operators and aggregates
    over distinct values), or None when either plan has no scans to compare.

    bytesAssigned counts whole micro-partitions, every column: a query that reads four
    columns instead of two is assigned the same bytes. Each table both plans scan is
    weighted by the columns read from it (head / base); tables only the head scans count
    as assigned."""
    base_bytes = sum(b for b, _ in base.scans.values())
    if not base.scans or not head.scans or base_bytes <= 0:
        return None
    weighted = 0.0
    for table, (assigned, by_columns) in head.scans.items():
        if table in base.scans and assigned > 0 and base.scans[table][0] > 0:
            b, w = base.scans[table]
            weighted += assigned * (by_columns / assigned) / (w / b)
        else:
            weighted += assigned
    gained = sorted(
        f"{kind} x{count - base.operators.get(kind, 0)}"
        for kind, count in head.operators.items()
        if kind not in _PASSIVE and count > base.operators.get(kind, 0)
    )
    if head.distinct > base.distinct:
        gained.append(f"distinct aggregate x{head.distinct - base.distinct}")
    return weighted / base_bytes, gained


class SnowflakeExplainer:
    """Runs EXPLAIN on each model's compiled SQL over a DB-API connection."""

    def __init__(self, connection: Any):
        self.connection = connection
        self._cache: dict[str, Plan | None] = {}
        self.errors: dict[str, str] = {}

    def bytes_for(self, model: Model, side: Side) -> int | None:
        plan = self.plan_for(model, side)
        return plan.bytes if plan else None

    def plan_for(self, model: Model, side: Side) -> Plan | None:
        sql = (model.compiled_code or "").strip().rstrip(";").strip()
        if not sql:
            return None
        if sql in self._cache:
            return self._cache[sql]
        try:
            cursor = self.connection.cursor()
            try:
                cursor.execute("EXPLAIN USING JSON " + sql)
                row = cursor.fetchone()
            finally:
                cursor.close()
            result = parse_plan(row[0]) if row else None
        except Exception as exc:  # noqa: BLE001 - a failed EXPLAIN means "not sized"
            self.errors[f"{model.unique_id}:{side}"] = str(exc).splitlines()[0][:200]
            result = None
        self._cache[sql] = result
        return result
