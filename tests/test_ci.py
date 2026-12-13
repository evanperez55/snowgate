from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from snowgate.ci import (
    MAX_SPLITS,
    RESULT_LIMIT,
    CiBuild,
    builds_from_rows,
    builds_from_run_results,
    ci_sql,
    dump_builds,
    measure,
    run_window,
    shared_seconds,
    stale_reads,
)
from snowgate.history import SHARING_EXPONENT, parse_ts

A, B = "model.p.a", "model.p.b"


def _result(uid, seconds=5.0, query_id="q-main", status="success", start="12:00:00"):
    return {
        "unique_id": uid,
        "status": status,
        "execution_time": seconds,
        "adapter_response": {"query_id": query_id} if query_id else {},
        "timing": [
            {
                "name": "execute",
                "started_at": f"2026-12-08T{start}.000000Z",
                "completed_at": "2026-12-08T12:00:10.000000Z",
            }
        ],
    }


def _row(node, query_id, session, kind, ms, size="X-Small", start="12:00:01"):
    return {
        "node_id": node,
        "query_id": query_id,
        "session_id": session,
        "query_type": kind,
        "start_time": f"2026-12-08 {start} +0000",
        "end_time": "2026-12-08 12:00:09 +0000",
        "execution_time": ms,
        "warehouse_name": "CI_WH",
        "warehouse_size": size,
        "execution_status": "SUCCESS",
        "scanned": 40,
    }


def test_run_results_give_wall_clock_for_successful_models_only():
    data = {
        "results": [
            _result(A, 5.0),
            _result(B, 7.0, status="error"),
            _result("test.p.t", 1.0),
        ]
    }
    builds = builds_from_run_results(data)
    assert list(builds) == [A]
    # Three nodes executed for the same 10 s: each is discounted for sharing with two.
    shared = pytest.approx(5 / 3**SHARING_EXPONENT)
    assert builds[A] == CiBuild(A, 5.0, "run results", shared_seconds=shared)
    start, end = run_window(data)
    assert (start.second, end.second) == (0, 10)


def test_rows_count_only_in_this_runs_sessions():
    # Production ran model A in the same minute on another session: not this CI build.
    data = {"results": [_result(A, query_id="q-ctas")]}
    rows = [
        _row(A, "q-view", 11, "CREATE_VIEW", 200, size=None),
        _row(A, "q-ctas", 11, "CREATE_TABLE_AS_SELECT", 4000),
        _row(A, "q-prod", 99, "CREATE_TABLE_AS_SELECT", 90000, size="Large"),
        _row(B, "q-other", 11, "CREATE_TABLE_AS_SELECT", 3000),
    ]
    (build,) = builds_from_rows(rows, data).values()
    assert build.seconds == pytest.approx(4.2)
    assert (build.warehouse, build.warehouse_size, build.full_build) == ("CI_WH", "XSMALL", True)
    assert build.source == "query history"


def test_a_merge_is_not_a_full_build():
    data = {"results": [_result(A, query_id="q-merge")]}
    rows = [
        _row(A, "q-tmp", 5, "CREATE_TABLE_AS_SELECT", 1000),
        _row(A, "q-merge", 5, "MERGE", 2000),
    ]
    assert builds_from_rows(rows, data)[A].full_build is False


def test_without_query_ids_rows_match_on_dbts_timing():
    data = {"results": [_result(A, query_id=None)]}
    rows = [
        _row(A, "q1", 5, "CREATE_TABLE_AS_SELECT", 4000, start="12:00:02"),
        _row(A, "q0", 4, "CREATE_TABLE_AS_SELECT", 9000, start="11:30:00"),  # an earlier run
    ]
    assert builds_from_rows(rows, data)[A].seconds == pytest.approx(4.0)


def test_ci_sql_takes_datetimes_and_a_source():
    sql = ci_sql(
        datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc),
        datetime(2026, 12, 8, 12, 5, tzinfo=timezone.utc),
        "snowflake.information_schema.query_history",
    )
    assert "table(snowflake.information_schema.query_history(" in sql
    assert "'2026-12-08 12:00:00 +0000'::timestamp_ltz" in sql
    assert f"result_limit => {RESULT_LIMIT}" in sql


class _Cursor:
    def __init__(self, rows, fail):
        self.rows, self.fail = rows, fail
        self.description = [(name,) for name in (rows[0] if rows else {})]

    def execute(self, sql):
        if self.fail and self.fail(sql):
            raise RuntimeError("002003: Object does not exist\nmore")

    def fetchall(self):
        return [tuple(r.values()) for r in self.rows]

    def close(self):
        pass


class _Connection:
    def __init__(self, rows, fail=None):
        self.rows, self.fail = rows, fail

    def cursor(self):
        return _Cursor(self.rows, self.fail)


def _write(tmp_path, data):
    path = tmp_path / "run_results.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_measure_prefers_the_query_history(tmp_path):
    path = _write(tmp_path, {"results": [_result(A, 9.0, "q-ctas"), _result(B, 3.0, "q-b")]})
    rows = [_row(A, "q-ctas", 11, "CREATE_TABLE_AS_SELECT", 4000)]
    # The first source needs a current database; the second is qualified.
    conn = _Connection(rows, fail=lambda sql: "table(information_schema" in sql)
    builds, notes = measure(path, conn)
    assert (builds[A].seconds, builds[A].source) == (4.0, "query history")
    # B's queries were not visible: dbt's own timing, and the report says so.
    assert (builds[B].seconds, builds[B].source) == (3.0, "run results")
    assert "1 of 2 models" in notes[0]


def test_measure_falls_back_when_the_history_cannot_be_read(tmp_path):
    path = _write(tmp_path, {"results": [_result(A, 9.0)]})
    builds, notes = measure(path, _Connection([], fail=lambda sql: True))
    assert builds[A].source == "run results"
    assert "could not read the query history" in notes[0]
    assert "more" not in notes[0]  # first line of the error only


def test_saved_builds_round_trip(tmp_path):
    builds = {A: CiBuild(A, 4.2, "query history", "CI_WH", "XSMALL", True)}
    path = tmp_path / "ci.json"
    path.write_text(dump_builds(builds), encoding="utf-8")
    assert measure(path) == (builds, [])


def test_other_json_is_rejected(tmp_path):
    path = tmp_path / "manifest.json"
    path.write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="run_results"):
        measure(path)


class _BusyAccount:
    """A query history where every lookup longer than `fits` seconds hits the limit. The
    dbt rows are returned by whichever lookup covers their second of the window."""

    def __init__(self, rows, fits):
        self.rows, self.fits, self.lookups = rows, fits, []

    def cursor(self):
        return self

    def execute(self, sql):
        stamps = [s.split("'")[1] for s in sql.splitlines() if "end_time_range_" in s]
        a, b = (datetime.strptime(s, "%Y-%m-%d %H:%M:%S %z") for s in stamps)
        self.lookups.append((a, b))
        full = (b - a).total_seconds() > self.fits
        inside = [r for r in self.rows if a <= parse_ts(r["end_time"]) <= b]
        # At the limit the newest queries crowd dbt's out: only the sentinel comes back.
        sentinel = {**_row(None, "q-other", 1, "SELECT", 5), "scanned": RESULT_LIMIT}
        self.result = [sentinel] if full else [{**r, "scanned": 500} for r in inside]
        self.description = [(name,) for name in sentinel]

    def fetchall(self):
        return [tuple(r.values()) for r in self.result]

    def close(self):
        pass


def test_a_lookup_at_the_limit_is_split_until_the_window_is_read(tmp_path):
    # The build's queries end at 12:00:09; the lookup covers 11:59:30 to 12:02:10.
    path = _write(tmp_path, {"results": [_result(A, 9.0, "q-ctas")]})
    conn = _BusyAccount([_row(A, "q-ctas", 11, "CREATE_TABLE_AS_SELECT", 4000)], fits=45)
    builds, notes = measure(path, conn)
    assert (builds[A].seconds, builds[A].source) == (4.0, "query history")
    assert notes == []
    assert len(conn.lookups) > 3 and all((b - a).total_seconds() >= 1 for a, b in conn.lookups)


def test_an_account_too_busy_to_read_falls_back_and_says_so(tmp_path):
    path = _write(tmp_path, {"results": [_result(A, 9.0, "q-ctas")]})
    conn = _BusyAccount([_row(A, "q-ctas", 11, "CREATE_TABLE_AS_SELECT", 4000)], fits=0)
    builds, notes = measure(path, conn)
    assert builds[A].source == "run results"
    assert f"{2**MAX_SPLITS} lookups" in notes[0] and "MONITOR" not in notes[0]


def test_failed_and_untagged_queries_are_not_counted(tmp_path):
    path = _write(tmp_path, {"results": [_result(A, 9.0, "q-ctas")]})
    rows = [
        _row(A, "q-ctas", 11, "CREATE_TABLE_AS_SELECT", 4000),
        {**_row(A, "q-failed", 11, "CREATE_TABLE_AS_SELECT", 60000), "execution_status": "FAIL"},
        _row(None, "q-newest", 12, "SELECT", 7000),  # the row that carries the count
    ]
    builds, _ = measure(path, _Connection(rows))
    assert builds[A].seconds == 4.0


def test_shared_seconds_divide_each_moment_by_the_spans_open():
    def at(second):
        return datetime(2026, 12, 8, 12, 0, second, tzinfo=timezone.utc)

    # 0-10 alone for 4 s, with one other for 6 s; 4-10 always with one other; 20-23 alone.
    spans = [(at(0), at(10)), (at(4), at(10)), (at(20), at(23))]
    pair = 6 / 2**SHARING_EXPONENT
    assert shared_seconds(spans) == pytest.approx([4 + pair, pair, 3])
    assert shared_seconds([]) == []
    # Sharing costs less than an even split would: one query alone does not use it all.
    assert 6 / 2 < pair < 6


def test_run_results_without_execute_timing_have_no_shared_seconds():
    result = _result(A, 5.0)
    result["timing"] = []
    assert builds_from_run_results({"results": [result]})[A].shared_seconds is None


def test_query_rows_carry_shared_seconds():
    data = {"results": [_result(A, query_id="q1")]}
    rows = [
        _row(A, "q0", "s1", "CREATE_VIEW", 100) | {"share_seconds": 0.1},
        _row(A, "q1", "s1", "CREATE_TABLE_AS_SELECT", 8000) | {"share_seconds": 3.1},
    ]
    build = builds_from_rows(rows, data)[A]
    assert build.seconds == pytest.approx(8.1)
    assert build.shared_seconds == pytest.approx(3.2)
    # Rows from a lookup without the column (a saved file, an older query): unknown.
    old = [{k: v for k, v in r.items() if k != "share_seconds"} for r in rows]
    assert builds_from_rows(old, data)[A].shared_seconds is None


def test_ci_sql_shares_the_warehouse_among_every_query_it_sees():
    sql = ci_sql(parse_ts("2026-12-08 12:00:00"), parse_ts("2026-12-08 12:05:00"))
    assert "share_seconds" in sql and "from busy" in sql and "{share}" not in sql
    assert f"/ pow(executing, {SHARING_EXPONENT})" in sql and "{exponent}" not in sql
    # Every visible query counts toward the sharing, not only dbt's successful ones.
    busy = sql.split("busy as (")[1].split("ev as (")[0]
    assert "from h" in busy and "warehouse_size is not null" in busy
    assert "node_id" not in busy and "execution_status" not in busy


# --- a build that read a table it did not make ----------------------------------------------
# `dbt --defer` without `--favor-state` reads a relation in the CI schema when one is there.
# On the test account (2026-12-09) a `dim_customer` left by an earlier build, ten times the
# size of production's, made the model reading it forecast at 4x its cost.


def _built(uid, code, relation=None, status="success"):
    name = uid.rsplit(".", 1)[-1]
    return {
        **_result(uid, status=status),
        "relation_name": relation or f"DB.PR_42.{name}",
        "compiled_code": code,
    }


def test_stale_reads_finds_relations_the_run_did_not_make():
    data = {
        "results": [
            _built(A, "select * from DB.PR_42.dim_customer d join db.pr_42.agg on true"),
            _built(B, "select * from DB.PROD.fct"),
        ]
    }
    assert stale_reads(data) == {A: ["PR_42.AGG", "PR_42.DIM_CUSTOMER"]}


def test_stale_reads_allows_production_this_run_and_the_models_own_table():
    seed = {**_built("seed.p.s", ""), "compiled_code": None}
    data = {
        "results": [
            _built(A, "select * from DB.PROD.fct join DB.PR_42.s on true"),
            _built(B, "select * from DB.PR_42.a where d > (select max(d) from DB.PR_42.b)"),
            seed,  # dbt build made it in this run
            _result("test.p.t"),  # no relation, no compiled code
        ]
    }
    assert stale_reads(data) == {}


def test_stale_reads_reads_quoted_names_and_ignores_other_schemas():
    data = {
        "results": [
            _built(A, 'select * from "DB"."PR_42"."left_over" join DB.PR_42_OLD.x on true'),
            _built(B, "select 1", relation='"DB"."PR_42"."b"'),
        ]
    }
    assert stale_reads(data) == {A: ["PR_42.LEFT_OVER"]}


def test_stale_reads_does_not_count_a_failed_model_as_built():
    data = {
        "results": [
            _built(A, "select * from DB.PR_42.b"),
            _built(B, "select 1", status="error"),
        ]
    }
    assert stale_reads(data) == {A: ["PR_42.B"]}


def test_stale_reads_needs_dbts_compiled_code():
    # Older run_results.json files carry neither field: nothing to say.
    assert stale_reads({"results": [_result(A), _result(B)]}) == {}


def test_measure_reports_leftovers_and_marks_the_builds(tmp_path):
    data = {"results": [_built(A, "select * from DB.PR_42.dim_customer"), _built(B, "select 1")]}
    builds, notes = measure(_write(tmp_path, data))
    assert builds[A].leftovers == ["PR_42.DIM_CUSTOMER"] and builds[B].leftovers == []
    (note,) = notes
    assert "1 model(s) read a relation in the build's own schema" in note
    assert "`a` read `PR_42.DIM_CUSTOMER`" in note and "`--favor-state`" in note
    # Also when Snowflake's timing replaces dbt's.
    rows = [_row(A, "q-main", 11, "CREATE_TABLE_AS_SELECT", 4000)]
    builds, notes = measure(_write(tmp_path, data), _Connection(rows))
    assert builds[A].source == "query history"
    assert builds[A].leftovers == ["PR_42.DIM_CUSTOMER"]
    # And through a saved file.
    saved = tmp_path / "ci.json"
    saved.write_text(dump_builds(builds), encoding="utf-8")
    assert measure(saved)[0][A].leftovers == ["PR_42.DIM_CUSTOMER"]
