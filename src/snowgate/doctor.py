"""`snowgate doctor`: check the setup before the first pull request.

Each piece of evidence snowgate prices from needs something from Snowflake: a grant, a
warehouse, dbt's node_id comment on its queries, compiled SQL in the manifest. When one
is missing, `snowgate check` can only say "not sized". This runs one small read-only
query per piece and says what works, what does not, and the fix.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

from .explain import SnowflakeExplainer
from .history import parse_ts
from .manifest import Model

OK, WARN, FAIL = "ok", "warn", "fail"
GRANT = "grant imported privileges on database snowflake to role {role};"
# How many models EXPLAIN is tried on: enough to show the grants work, cheap to run.
EXPLAIN_SAMPLE = 3
DYNAMIC = "dynamic_table"


@dataclass
class Check:
    name: str
    status: str  # OK, WARN or FAIL
    detail: str
    fix: str = ""


# dbt's queries in the window: how many, for how many models. The node_id lookup is the
# one HISTORY_SQL uses.
DBT_QUERIES_SQL = r"""
-- snowgate doctor: are dbt's queries tagged with node_id?
select
    count(*) as queries,
    count(distinct coalesce(
        try_parse_json(
            regexp_substr(query_text, '/\\*\\s*(\\{{[^*]*\\}})\\s*\\*/', 1, 1, 'e', 1)
        ):node_id::string,
        try_parse_json(query_tag):node_id::string
    )) as models
from snowflake.account_usage.query_history
where start_time >= dateadd(day, -{days}, current_timestamp())
  and execution_status = 'SUCCESS'
  and (contains(query_text, '"node_id"') or contains(query_tag, '"node_id"'))
""".strip()

ATTRIBUTION_SQL = """
-- snowgate doctor: is per-query cost readable, and how far behind is it?
select count(*) as queries, max(end_time) as latest
from snowflake.account_usage.query_attribution_history
where start_time >= dateadd(day, -{days}, current_timestamp())
""".strip()

VISIBLE_USERS_SQL = """
-- snowgate doctor: whose queries does this role see with no lag?
select count(distinct user_name) as users
from table(snowflake.information_schema.query_history(result_limit => 1000))
""".strip()


def _first_line(exc: Exception) -> str:
    return str(exc).splitlines()[0][:200] if str(exc) else type(exc).__name__


def _row(connection: Any, sql: str) -> tuple[Any, ...]:
    cursor = connection.cursor()
    try:
        cursor.execute(sql)
        return tuple(cursor.fetchone() or ())
    finally:
        cursor.close()


def _session(connection: Any) -> tuple[Check, str]:
    try:
        user, role, warehouse = _row(
            connection, "select current_user(), current_role(), current_warehouse()"
        )
    except Exception as exc:  # noqa: BLE001 - every failure becomes a line of the report
        return Check("Connection", FAIL, _first_line(exc)), "<role>"
    if not warehouse:
        return (
            Check(
                "Connection",
                FAIL,
                f"user {user}, role {role}, no warehouse: the cost history query needs one",
                "set SNOWFLAKE_WAREHOUSE, or a default warehouse on the user, and grant "
                "the role USAGE on it",
            ),
            str(role),
        )
    return Check("Connection", OK, f"user {user}, role {role}, warehouse {warehouse}"), str(role)


def _dbt_queries(connection: Any, days: int, role: str) -> Check:
    name = "dbt queries in the history"
    try:
        queries, models = _row(connection, DBT_QUERIES_SQL.format(days=days))
    except Exception as exc:  # noqa: BLE001
        return Check(name, FAIL, _first_line(exc), GRANT.format(role=role))
    if not queries:
        return Check(
            name,
            FAIL,
            f"no query in the last {days} days carries dbt's node_id",
            "keep dbt's default query-comment (it adds node_id to every query), or put "
            "node_id in the query tag; if dbt has not run in that time, pass a longer --days",
        )
    return Check(name, OK, f"{queries:,} queries for {models:,} models in the last {days} days")


def _attribution(connection: Any, days: int, role: str) -> Check:
    name = "Cost per query"
    try:
        queries, latest = _row(connection, ATTRIBUTION_SQL.format(days=days))
    except Exception as exc:  # noqa: BLE001
        return Check(name, FAIL, _first_line(exc), GRANT.format(role=role))
    if not queries or latest is None:
        return Check(
            name,
            WARN,
            f"QUERY_ATTRIBUTION_HISTORY has no rows for the last {days} days: models "
            "cannot be priced until it does (it lags by up to about 8 hours)",
        )
    hours = (datetime.now(timezone.utc) - parse_ts(latest)).total_seconds() / 3600
    return Check(
        name, OK, f"QUERY_ATTRIBUTION_HISTORY readable, newest row {max(hours, 0):.1f} hours old"
    )


def _optional_view(connection: Any, view: str, name: str, without: str, role: str) -> Check:
    try:
        _row(connection, f"select 1 from snowflake.account_usage.{view} limit 1")
    except Exception as exc:  # noqa: BLE001
        return Check(
            name, WARN, f"{_first_line(exc)}. Without it, {without}", GRANT.format(role=role)
        )
    return Check(name, OK, f"{view.upper()} readable")


def _ci_visibility(connection: Any) -> Check:
    name = "CI build timing (--ci-run-results)"
    try:
        (users,) = _row(connection, VISIBLE_USERS_SQL)
    except Exception as exc:  # noqa: BLE001
        return Check(
            name,
            WARN,
            f"{_first_line(exc)}. --ci-run-results will use dbt's own timing per model",
        )
    if users and users > 1:
        return Check(name, OK, f"this role sees the recent queries of {users} users")
    return Check(
        name,
        OK,
        "this role sees only its own queries. Enough when dbt's CI build connects as this "
        "user; otherwise --ci-run-results falls back to dbt's own timing",
        "grant monitor on warehouse <ci warehouse> to role <this role>;",
    )


def _explain(connection: Any, manifest: dict[str, Model]) -> Check:
    name = "EXPLAIN on your models"
    built = [m for m in manifest.values() if m.materialized in ("table", "incremental")]
    compiled = sorted((m for m in built if (m.compiled_code or "").strip()), key=lambda m: m.name)
    if not compiled:
        return Check(
            name,
            FAIL,
            "no table or incremental model in the manifest has compiled SQL",
            "build the manifest with `dbt compile` (dbt parse and dbt ls leave compiled SQL out)",
        )
    explainer = SnowflakeExplainer(connection)
    sample = compiled[:EXPLAIN_SAMPLE]
    worked = [m for m in sample if explainer.bytes_for(m, "head") is not None]
    missing = len(built) - len(compiled)
    note = f"; {missing} models have no compiled SQL" if missing else ""
    if not worked:
        error = next(iter(explainer.errors.values()), "EXPLAIN returned no plan")
        return Check(
            name,
            FAIL,
            f"failed on {', '.join(m.name for m in sample)}: {error}",
            "EXPLAIN needs the privileges of the query: USAGE on the databases and "
            "schemas and SELECT on the tables these models read (docs/snowflake-setup.md)",
        )
    detail = f"works on {len(worked)} of {len(sample)} models tried{note}"
    if len(worked) < len(sample) or missing:
        failed = next(iter(explainer.errors.values()), "")
        return Check(name, WARN, detail + (f" ({failed})" if failed else ""))
    return Check(name, OK, detail)


def run_checks(
    connection: Any, manifest: dict[str, Model] | None = None, days: int = 7
) -> list[Check]:
    session, role = _session(connection)
    checks = [session]
    if session.status == FAIL:
        return checks
    checks.append(_dbt_queries(connection, days, role))
    checks.append(_attribution(connection, days, role))
    checks.append(
        _optional_view(
            connection,
            "warehouse_events_history",
            "Warehouse idle time",
            "a model moved to a warehouse nothing else uses is priced without idle time",
            role,
        )
    )
    if manifest is None or any(m.materialized == DYNAMIC for m in manifest.values()):
        checks.append(
            _optional_view(
                connection,
                "dynamic_table_refresh_history",
                "Dynamic tables",
                "dynamic tables are not sized",
                role,
            )
        )
    checks.append(_ci_visibility(connection))
    if manifest is not None:
        checks.append(_explain(connection, manifest))
    return checks


MARKS = {OK: "ok  ", WARN: "warn", FAIL: "FAIL"}


def render(checks: list[Check], manifest_given: bool) -> str:
    lines = ["snowgate doctor", ""]
    for c in checks:
        lines.append(f"[{MARKS[c.status]}] {c.name}: {c.detail}")
        if c.fix and c.status != OK:
            lines.append(f"       fix: {c.fix}")
        elif c.fix:
            lines.append(f"       to change that: {c.fix}")
    failed = sum(c.status == FAIL for c in checks)
    warned = sum(c.status == WARN for c in checks)
    lines.append("")
    if failed:
        lines.append(f"{failed} check(s) failed: snowgate cannot price changes until fixed.")
    elif warned:
        lines.append(f"Ready, with {warned} warning(s): the cases named above are not sized.")
    else:
        lines.append("Ready.")
    if not manifest_given and not failed:
        lines.append("Pass --manifest target/manifest.json to also check EXPLAIN on your models.")
    return "\n".join(lines) + "\n"
