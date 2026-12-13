from __future__ import annotations

import json

import pytest

from snowgate.explain import (
    FileExplainer,
    Plan,
    SnowflakeExplainer,
    compare_plans,
    parse_explain_json,
    parse_plan,
)
from snowgate.manifest import Model

# Trimmed from EXPLAIN USING JSON on a real account (1.5B-row benchmark, 2026-12-08).
FCT = "SNOWGATE_VAL.BENCH_BASE_X100.FCT_ORDERS"
CUSTOMER = "SNOWFLAKE_SAMPLE_DATA.TPCH_SF10.CUSTOMER"


def _scan(table, columns, assigned):
    return {
        "id": 2,
        "operation": "TableScan",
        "objects": [table],
        "expressions": columns,
        "partitionsAssigned": 288,
        "partitionsTotal": 288,
        "bytesAssigned": assigned,
    }


def _plan(*ops):
    total = sum(op.get("bytesAssigned", 0) for op in ops)
    return {
        "GlobalStats": {"partitionsTotal": 288, "partitionsAssigned": 288, "bytesAssigned": total},
        "Operations": [[{"id": 0, "operation": "Result", "expressions": ["X"]}, *ops]],
    }


AGG = {"id": 1, "operation": "Aggregate", "expressions": ["aggExprs: [SUM(AMOUNT)]"]}
DAILY_BASE = _plan(AGG, _scan(FCT, ["AMOUNT", "ORDER_DATE"], 8905519104))
DAILY_HEAD = _plan(AGG, _scan(FCT, ["STATUS", "AMOUNT", "ORDER_DATE", "PRIORITY"], 8905519104))
SEGMENT_BASE = _plan(AGG, _scan(FCT, ["STATUS", "AMOUNT", "ORDER_DATE"], 8905519104))
SEGMENT_HEAD = _plan(
    AGG,
    {"id": 3, "operation": "InnerJoin", "expressions": ["joinKey: (C.C_CUSTKEY = O.CUSTOMER_ID)"]},
    _scan(CUSTOMER, ["C_CUSTKEY", "C_MKTSEGMENT"], 108249088),
    {"id": 5, "operation": "JoinFilter", "expressions": ["joinKey: (C.C_CUSTKEY = O.CUSTOMER_ID)"]},
    _scan(FCT, ["CUSTOMER_ID", "STATUS", "AMOUNT", "ORDER_DATE"], 8905519104),
)


def test_parse_plan_reads_bytes_scans_and_operators():
    assert parse_explain_json(json.dumps(DAILY_BASE)) == 8905519104
    plan = parse_plan(json.dumps(SEGMENT_HEAD))
    assert plan.bytes == 8905519104 + 108249088
    assert plan.scans[FCT] == (8905519104.0, 8905519104.0 * 4)
    assert plan.operators == {
        "Result": 1,
        "Aggregate": 1,
        "InnerJoin": 1,
        "TableScan": 2,
        "JoinFilter": 1,
    }
    assert parse_plan({}).bytes is None


def test_more_columns_over_the_same_bytes_weigh_more():
    # Same micro-partitions, four columns instead of two: EXPLAIN assigns the same bytes.
    ratio, gained = compare_plans(parse_plan(DAILY_BASE), parse_plan(DAILY_HEAD))
    assert ratio == pytest.approx(2.0)
    assert gained == []


def test_a_new_join_is_reported_and_its_table_counts_as_assigned():
    ratio, gained = compare_plans(parse_plan(SEGMENT_BASE), parse_plan(SEGMENT_HEAD))
    # fct_orders: 4 columns instead of 3; the customer table: its assigned bytes.
    assert ratio == pytest.approx((8905519104 * 4 / 3 + 108249088) / 8905519104)
    assert gained == ["InnerJoin x1"]  # the JoinFilter under it is not work of its own


def test_a_count_of_distinct_values_is_reported_as_gained_work():
    # benchmark2 pull request a: the same bytes, the same operators, two COUNT(DISTINCT)
    # added to the aggregate. It billed 13x; the plan's operator counts did not move.
    distinct = {
        "id": 1,
        "operation": "Aggregate",
        "expressions": [
            "aggExprs: [SUM(AMOUNT), COUNT(DISTINCT ORDER_ID), COUNT( distinct PART_ID)]",
            "groupKeys: [DISTINCT_ID]",
        ],
    }
    head = parse_plan(_plan(distinct, _scan(FCT, ["AMOUNT", "ORDER_DATE"], 8905519104)))
    assert head.distinct == 2  # the group key named DISTINCT_ID is not one
    assert parse_plan(DAILY_BASE).distinct == 0
    _, gained = compare_plans(parse_plan(DAILY_BASE), head)
    assert gained == ["distinct aggregate x2"]
    # Already there on both sides: nothing gained.
    assert compare_plans(head, head)[1] == []


def test_plans_without_scans_cannot_be_compared():
    assert compare_plans(Plan(None), parse_plan(DAILY_HEAD)) is None
    assert compare_plans(parse_plan(DAILY_BASE), Plan(None)) is None


def _model(sql="select 1"):
    return Model("model.p.m", "m", "table", sql, sql, {"materialized": "table"}, (), "", "")


class _Cursor:
    def __init__(self, conn):
        self.conn = conn

    def execute(self, sql):
        self.conn.statements.append(sql)
        if "boom" in sql:
            raise RuntimeError("SQL compilation error: boom\nline 2")

    def fetchone(self):
        return (json.dumps(DAILY_BASE),)

    def close(self):
        pass


class _Connection:
    def __init__(self):
        self.statements: list[str] = []

    def cursor(self):
        return _Cursor(self)


def test_snowflake_explainer_caches_by_sql_and_records_errors():
    conn = _Connection()
    explainer = SnowflakeExplainer(conn)
    assert explainer.bytes_for(_model("select 1;"), "base") == 8905519104
    assert explainer.plan_for(_model("select 1"), "head").scans[FCT][0] == 8905519104
    assert conn.statements == ["EXPLAIN USING JSON select 1"]  # one query for both
    assert explainer.bytes_for(_model("select boom"), "head") is None
    assert explainer.errors == {"model.p.m:head": "SQL compilation error: boom"}
    assert explainer.bytes_for(_model(""), "head") is None


def test_file_explainer(tmp_path):
    path = tmp_path / "explain.json"
    path.write_text(json.dumps({"model.p.m": {"base": 10, "head": "25"}}), encoding="utf-8")
    explainer = FileExplainer(path)
    assert (explainer.bytes_for(_model(), "base"), explainer.bytes_for(_model(), "head")) == (
        10,
        25,
    )
    assert not hasattr(explainer, "plan_for")  # bytes only: no plan comparison
