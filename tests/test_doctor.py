from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from snowgate import cli
from snowgate.doctor import FAIL, OK, WARN, render, run_checks
from snowgate.manifest import Model

PLAN = json.dumps({"GlobalStats": {"bytesAssigned": 1000}, "Operations": [[]]})


class _Cursor:
    def __init__(self, conn):
        self.conn = conn
        self.row = ()

    def execute(self, sql):
        self.conn.statements.append(sql)
        for needle, answer in self.conn.answers.items():
            if needle in sql:
                if isinstance(answer, Exception):
                    raise answer
                self.row = answer
                return
        raise AssertionError(f"unexpected query: {sql[:80]}")

    def fetchone(self):
        return self.row

    def close(self):
        pass


class _Connection:
    """Answers by a substring of the SQL; an Exception answer is raised."""

    def __init__(self, **overrides):
        self.statements: list[str] = []
        self.closed = False
        self.answers = {
            "current_user()": ("SNOWGATE_CI", "SNOWGATE", "SNOWGATE_WH"),
            "account_usage.query_history": (1200, 14),
            "query_attribution_history": (900, datetime.now(timezone.utc) - timedelta(hours=3)),
            "warehouse_events_history": (1,),
            "dynamic_table_refresh_history": (1,),
            "information_schema.query_history": (3,),
            "EXPLAIN USING JSON": (PLAN,),
            **overrides,
        }

    def cursor(self):
        return _Cursor(self)

    def close(self):
        self.closed = True


def _model(name, materialized="table", compiled="select 1"):
    return Model(
        f"model.p.{name}", name, materialized, "select 1", compiled,
        {"materialized": materialized}, (), "", "",
    )  # fmt: skip


def _by_name(checks):
    return {c.name: c for c in checks}


def test_a_working_setup_is_ready():
    manifest = {m.unique_id: m for m in (_model("a"), _model("b"), _model("v", "view"))}
    checks = run_checks(_Connection(), manifest)
    assert [c.status for c in checks] == [OK] * 6  # no dynamic tables: that check is left out
    named = _by_name(checks)
    assert "1,200 queries for 14 models" in named["dbt queries in the history"].detail
    assert "3.0 hours old" in named["Cost per query"].detail
    assert "works on 2 of 2" in named["EXPLAIN on your models"].detail
    text = render(checks, True)
    assert text.endswith("Ready.\n") and "FAIL" not in text


def test_missing_grant_names_the_grant_for_this_role():
    denied = RuntimeError("002003 (02000): SQL compilation error:\nObject does not exist")
    conn = _Connection(
        **{"account_usage.query_history": denied, "query_attribution_history": denied}
    )
    checks = _by_name(run_checks(conn))
    for name in ("dbt queries in the history", "Cost per query"):
        assert checks[name].status == FAIL
        assert (
            checks[name].fix == "grant imported privileges on database snowflake to role SNOWGATE;"
        )
        assert "\n" not in checks[name].detail
    assert "2 check(s) failed" in render(list(checks.values()), False)


def test_no_node_id_in_any_query_is_a_failure_with_the_cause():
    check = _by_name(run_checks(_Connection(**{"account_usage.query_history": (0, 0)})))[
        "dbt queries in the history"
    ]
    assert check.status == FAIL and "query-comment" in check.fix


def test_no_warehouse_stops_before_the_queries_that_need_one():
    conn = _Connection(**{"current_user()": ("U", "R", None)})
    (check,) = run_checks(conn)
    assert check.status == FAIL and "no warehouse" in check.detail
    assert len(conn.statements) == 1


def test_optional_evidence_is_a_warning_that_says_what_is_lost():
    denied = RuntimeError("not authorized")
    conn = _Connection(
        **{"warehouse_events_history": denied, "dynamic_table_refresh_history": denied}
    )
    checks = _by_name(run_checks(conn))  # no manifest: dynamic tables are checked
    assert checks["Warehouse idle time"].status == WARN
    assert "priced without idle time" in checks["Warehouse idle time"].detail
    assert checks["Dynamic tables"].status == WARN
    text = render(list(checks.values()), False)
    assert "Ready, with 2 warning(s)" in text and "--manifest" in text


def test_seeing_only_your_own_queries_is_not_a_failure():
    check = _by_name(run_checks(_Connection(**{"information_schema.query_history": (1,)})))[
        "CI build timing (--ci-run-results)"
    ]
    assert check.status == OK and "monitor on warehouse" in check.fix
    assert "to change that: grant monitor" in render([check], True)


def test_a_manifest_without_compiled_sql_says_to_compile():
    manifest = {"model.p.a": _model("a", compiled=None)}
    check = _by_name(run_checks(_Connection(), manifest))["EXPLAIN on your models"]
    assert check.status == FAIL and "dbt compile" in check.fix


def test_explain_denied_names_the_privileges():
    denied = RuntimeError("SQL access control error: Insufficient privileges\nmore")
    manifest = {"model.p.a": _model("a")}
    check = _by_name(run_checks(_Connection(**{"EXPLAIN USING JSON": denied}), manifest))[
        "EXPLAIN on your models"
    ]
    assert check.status == FAIL and "Insufficient privileges" in check.detail
    assert "SELECT on the tables" in check.fix


def test_cli_exit_codes(monkeypatch, capsys):
    conn = _Connection()
    monkeypatch.setattr(cli, "snowflake_connection", lambda: conn)
    assert cli.main(["doctor"]) == cli.EXIT_OK
    assert conn.closed and "Ready." in capsys.readouterr().out
    broken = _Connection(**{"query_attribution_history": RuntimeError("no")})
    monkeypatch.setattr(cli, "snowflake_connection", lambda: broken)
    assert cli.main(["doctor"]) == cli.EXIT_ERROR


def test_missing_connection_variables_are_named(monkeypatch, capsys):
    for name in ("SNOWFLAKE_ACCOUNT", "SNOWFLAKE_USER", "SNOWFLAKE_PASSWORD"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("SNOWFLAKE_PRIVATE_KEY_PATH", raising=False)
    assert cli.main(["doctor"]) == cli.EXIT_ERROR
    out = capsys.readouterr().out
    assert "[FAIL] Connection: SNOWFLAKE_ACCOUNT, SNOWFLAKE_USER, SNOWFLAKE_PASSWORD not set" in out
    # The same message, not a bare KeyError, from every command that connects.
    assert cli.main(["history", "--snowflake", "--output", "x.json"]) == cli.EXIT_ERROR
    assert "SNOWFLAKE_ACCOUNT" in capsys.readouterr().err


def test_a_missing_connector_says_how_to_install_it(monkeypatch):
    # CI installs no Snowflake connector and this machine has one: both paths are forced
    # here, so neither test depends on which environment runs it.
    import sys

    for name in ("SNOWFLAKE_ACCOUNT", "SNOWFLAKE_USER", "SNOWFLAKE_PASSWORD"):
        monkeypatch.setenv(name, "x")
    monkeypatch.delenv("SNOWFLAKE_PRIVATE_KEY_PATH", raising=False)
    monkeypatch.setitem(sys.modules, "snowflake", None)
    monkeypatch.setitem(sys.modules, "snowflake.connector", None)
    # A RuntimeError, like every other connection failure: exit 3 from a command, a
    # failed Connection check in doctor. (It was SystemExit with a message: exit 1.)
    with pytest.raises(RuntimeError, match=r"pip install 'snowgate\[snowflake\]'"):
        cli.snowflake_connection()
