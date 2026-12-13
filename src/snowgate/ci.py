"""What the changed models took to build in the pull request's own CI run.

A dbt CI job (`dbt build --select state:modified+ --defer ...`) runs the PR's models for
real before the merge. Its `target/run_results.json` names each model's query, and
Snowflake's INFORMATION_SCHEMA.QUERY_HISTORY reports queries with no delay, so
`snowgate check --ci-run-results` can price a changed model from its measured execution
time instead of from EXPLAIN's bytes. Without a connection (or when the role cannot see
the CI user's queries) it falls back to dbt's own wall-clock time per model.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .history import SHARE_CTES, SHARING_EXPONENT, _is_full_build, parse_ts
from .rules import normalize_size

CI_VERSION = 1
# INFORMATION_SCHEMA.QUERY_HISTORY returns at most this many rows per call.
RESULT_LIMIT = 10000


@dataclass
class CiBuild:
    """One model's build in the CI run."""

    unique_id: str
    # Execution seconds of its queries (query history), or dbt's wall-clock time.
    seconds: float
    source: str  # "query history" or "run results"
    warehouse: str | None = None
    warehouse_size: str | None = None
    # CREATE TABLE AS and nothing incremental; None when only dbt's timing is known.
    full_build: bool | None = None
    # `seconds` discounted for the queries executing on the warehouse at each moment
    # (from dbt's timing: for the nodes dbt was running then), as HISTORY_SQL does for
    # production. This is what compares with production, where the model shares the
    # warehouse differently.
    shared_seconds: float | None = None
    # Relations in the build's own schema that it read and did not make (`stale_reads`).
    leftovers: list[str] = field(default_factory=list)


def load_run_results(path: str | Path) -> dict[str, Any]:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if "builds" not in data and "results" not in data:
        raise ValueError(f"{path}: not a dbt run_results.json (no 'results')")
    return data


def saved_builds(data: dict[str, Any]) -> dict[str, CiBuild] | None:
    """Builds from a file written by `dump_builds`, or None for a dbt run_results.json."""
    if data.get("snowgate_ci") != CI_VERSION:
        return None
    return {uid: CiBuild(**b) for uid, b in (data.get("builds") or {}).items()}


def dump_builds(builds: dict[str, CiBuild]) -> str:
    payload = {
        "snowgate_ci": CI_VERSION,
        "builds": {uid: asdict(b) for uid, b in sorted(builds.items())},
    }
    return json.dumps(payload, indent=2)


def _model_results(data: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        r
        for r in data.get("results") or []
        if str(r.get("unique_id") or "").startswith("model.") and r.get("status") == "success"
    ]


def _execute_span(result: dict[str, Any]) -> tuple[datetime, datetime] | None:
    for t in result.get("timing") or []:
        if t.get("name") == "execute" and t.get("started_at") and t.get("completed_at"):
            start, end = parse_ts(t["started_at"]), parse_ts(t["completed_at"])
            return (start, end) if end > start else None
    return None


def shared_seconds(spans: list[tuple[datetime, datetime]]) -> list[float]:
    """Each span's length with every moment divided by n ** SHARING_EXPONENT, n = the
    spans open then."""
    events = sorted(
        [(a, 1, i) for i, (a, _) in enumerate(spans)]
        + [(b, -1, i) for i, (_, b) in enumerate(spans)],
        key=lambda e: (e[0], e[1]),
    )
    out = [0.0] * len(spans)
    live: set[int] = set()
    previous: datetime | None = None
    for moment, kind, index in events:
        if previous is not None and live and moment > previous:
            part = (moment - previous).total_seconds() / len(live) ** SHARING_EXPONENT
            for i in live:
                out[i] += part
        if kind == 1:
            live.add(index)
        else:
            live.discard(index)
        previous = moment
    return out


def builds_from_run_results(data: dict[str, Any]) -> dict[str, CiBuild]:
    """dbt's wall-clock seconds per successfully built model: queueing and dbt's own
    bookkeeping included, the kind of run (full or incremental) unknown. The shared
    seconds discount that for the nodes (models, tests, seeds) dbt was executing at once."""
    spans = {
        str(r.get("unique_id")): span
        for r in data.get("results") or []
        if (span := _execute_span(r)) is not None
    }
    shares = dict(zip(spans, shared_seconds(list(spans.values())), strict=True))
    out: dict[str, CiBuild] = {}
    for r in _model_results(data):
        seconds = float(r.get("execution_time") or 0.0)
        if seconds <= 0:
            continue
        uid = r["unique_id"]
        shared = None
        if uid in spans:
            length = (spans[uid][1] - spans[uid][0]).total_seconds()
            shared = seconds * shares[uid] / length
        out[uid] = CiBuild(uid, seconds, "run results", shared_seconds=shared)
    return out


def stale_reads(data: dict[str, Any]) -> dict[str, list[str]]:
    """Relations each model's build read from the build's own schema without this run
    having made them: {unique_id: ["SCHEMA.NAME", ...]}.

    With `--defer` and no `--favor-state`, dbt reads a model the build does not select
    from the CI schema whenever a relation of that name is there, in preference to
    production's. A table left by an earlier build (another commit of the same pull
    request, another pull request) may hold other data, and the build then measures
    that. Found on the test account: a leftover upstream table ten times the size of
    production's made the model reading it forecast at four times its cost.

    Read from dbt's own record: `relation_name` says what each node built and
    `compiled_code` what it read. Older run_results.json files carry neither; they give
    no findings. A model reading its own table (an incremental run) is not a finding."""

    def norm(text: str) -> str:
        return text.replace('"', "").upper()

    results = [r for r in data.get("results") or [] if r.get("status") == "success"]
    built = {norm(r["relation_name"]) for r in results if r.get("relation_name")}
    schemas = {rel.rsplit(".", 1)[0] for rel in built if "." in rel}
    found: dict[str, list[str]] = {}
    for r in _model_results(data):
        code = norm(r.get("compiled_code") or "")
        read = {
            f"{schema}.{name}"
            for schema in schemas
            for name in re.findall(rf"(?<![\w$.]){re.escape(schema)}\.([A-Z_][\w$]*)", code)
        }
        if read - built:
            # Without the database: SCHEMA.NAME is what a reviewer looks for.
            found[r["unique_id"]] = sorted(".".join(x.split(".")[-2:]) for x in read - built)
    return found


def run_window(data: dict[str, Any]) -> tuple[datetime, datetime] | None:
    """From the first model's start to the last one's end, in dbt's own timing."""
    stamps = [
        parse_ts(t[key])
        for r in _model_results(data)
        for t in r.get("timing") or []
        for key in ("started_at", "completed_at")
        if t.get(key)
    ]
    return (min(stamps), max(stamps)) if stamps else None


# The CI run's queries, as HISTORY_SQL reads production's: one row per successful query
# that carries dbt's node_id comment (or query tag). {source} is the table function,
# qualified with a database when the session has none.
# The function applies its limit before any filter, so `scanned` counts every query it
# returned, and the newest one always comes back (position 1) to carry that count even
# when no dbt query is among them: at the limit, the window holds more than was read.
# share_seconds: as in HISTORY_SQL, over every query the role can see in the window.
CI_SQL = r"""
-- snowgate: queries of the pull request's CI build.
with h as (
    select
        coalesce(
            try_parse_json(
                regexp_substr(query_text, '/\\*\\s*(\\{{[^*]*\\}})\\s*\\*/', 1, 1, 'e', 1)
            ):node_id::string,
            try_parse_json(query_tag):node_id::string
        ) as node_id,
        query_id,
        session_id,
        query_type,
        start_time,
        end_time,
        execution_time,
        warehouse_name,
        warehouse_size,
        execution_status,
        count(*) over () as scanned,
        row_number() over (order by end_time desc) as position
    from table({source}(
        end_time_range_start => '{start}'::timestamp_ltz,
        end_time_range_end => '{end}'::timestamp_ltz,
        result_limit => {limit}))
),
busy as (
    select
        query_id,
        warehouse_name,
        dateadd(millisecond, -execution_time, end_time) as exec_start,
        end_time
    from h
    where warehouse_size is not null and execution_time > 0
),
{share}
select h.node_id, h.query_id, h.session_id, h.query_type, h.start_time, h.end_time,
       h.execution_time, h.warehouse_name, h.warehouse_size, h.execution_status, h.scanned,
       coalesce(s.share_seconds, 0) as share_seconds
from h
left join share s
    on s.query_id = h.query_id
where h.position = 1 or (h.execution_status = 'SUCCESS' and h.node_id is not null)
""".strip()
# A window that hits the limit is halved, at most this many times (64 slices).
MAX_SPLITS = 6

# A session without a current database cannot resolve INFORMATION_SCHEMA by itself.
SOURCES = ("information_schema.query_history", "snowflake.information_schema.query_history")


def ci_sql(start: datetime, end: datetime, source: str = SOURCES[0]) -> str:
    """The query-history lookup for [start, end]. Datetimes only: nothing typed by a user
    reaches the SQL."""

    def fmt(value: datetime) -> str:
        return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S +0000")

    return CI_SQL.format(
        source=source, start=fmt(start), end=fmt(end), limit=RESULT_LIMIT, share=SHARE_CTES
    )


def builds_from_rows(rows: Iterable[dict[str, Any]], data: dict[str, Any]) -> dict[str, CiBuild]:
    """Execution seconds per model from the CI run's query rows.

    Another dbt job may run the same models in the same minutes, so rows count only when
    they come from a session of this run: one that ran a query named in run_results.json
    (dbt-snowflake records each model's query_id). Without any such match (an adapter
    that records none), a model's rows count when they fall inside dbt's timing for it.
    """
    results = {r["unique_id"]: r for r in _model_results(data)}
    named = {
        (r.get("adapter_response") or {}).get("query_id")
        for r in results.values()
        if (r.get("adapter_response") or {}).get("query_id")
    }
    per_node: dict[str, list[dict[str, Any]]] = defaultdict(list)
    sessions: set[str] = set()
    for row in rows:
        node = str(row.get("node_id") or "")
        session = str(row.get("session_id") or "")
        if row.get("query_id") in named and session:
            sessions.add(session)
        if node in results:
            per_node[node].append(row)

    out: dict[str, CiBuild] = {}
    slack = timedelta(seconds=2)
    for node, node_rows in per_node.items():
        if sessions:
            mine = [r for r in node_rows if str(r.get("session_id") or "") in sessions]
        else:
            spans = [
                (parse_ts(t["started_at"]) - slack, parse_ts(t["completed_at"]) + slack)
                for t in results[node].get("timing") or []
                if t.get("started_at") and t.get("completed_at")
            ]
            mine = [
                r for r in node_rows if any(a <= parse_ts(r["start_time"]) <= b for a, b in spans)
            ]
        mine = [r for r in mine if r.get("warehouse_name") and r.get("execution_time") is not None]
        if not mine:
            continue
        weight: dict[tuple[str, str | None], float] = defaultdict(float)
        for r in mine:
            size = normalize_size(r.get("warehouse_size"))
            if size:  # statements that used the warehouse's compute
                weight[(str(r["warehouse_name"]), size)] += float(r["execution_time"])
        warehouse, size = max(weight, key=lambda k: weight[k]) if weight else (None, None)
        run = [{"type": str(r.get("query_type") or "").strip().upper() or None} for r in mine]
        out[node] = CiBuild(
            unique_id=node,
            seconds=sum(float(r["execution_time"]) for r in mine) / 1000,
            source="query history",
            warehouse=warehouse,
            warehouse_size=size,
            full_build=_is_full_build(run),
            shared_seconds=(
                sum(float(r["share_seconds"] or 0.0) for r in mine)
                if all("share_seconds" in r for r in mine)
                else None
            ),
        )
    return out


def _window_rows(
    connection: Any, source: str, start: datetime, end: datetime, splits: int = 0
) -> tuple[list[dict[str, Any]], bool]:
    """dbt's successful queries that ended in [start, end], and whether some of the window
    could not be read. One lookup returns at most RESULT_LIMIT queries of every kind, the
    newest first, so a window that reaches the limit is halved and each half read again."""
    cursor = connection.cursor()
    try:
        cursor.execute(ci_sql(start, end, source))
        names = [d[0].lower() for d in cursor.description]
        rows = [dict(zip(names, r, strict=True)) for r in cursor.fetchall()]
    finally:
        cursor.close()
    dbt = [r for r in rows if r.get("node_id") and r.get("execution_status") == "SUCCESS"]
    scanned = max((int(r.get("scanned") or 0) for r in rows), default=0)
    if scanned < RESULT_LIMIT:
        return dbt, False
    middle = start + timedelta(seconds=int((end - start).total_seconds() // 2))
    if splits >= MAX_SPLITS or middle <= start:
        return dbt, True
    older, cut_older = _window_rows(connection, source, start, middle, splits + 1)
    newer, cut_newer = _window_rows(connection, source, middle, end, splits + 1)
    # A query that ended exactly at the middle is in both halves.
    by_id = {r["query_id"]: r for r in older + newer}
    return list(by_id.values()), cut_older or cut_newer


def measure(path: str | Path, connection: Any = None) -> tuple[dict[str, CiBuild], list[str]]:
    """Builds per model for a run_results.json (or a file saved by `dump_builds`), and
    notes for the report when the query history could not be used."""
    data = load_run_results(path)
    saved = saved_builds(data)
    if saved is not None:
        return saved, []
    builds = builds_from_run_results(data)
    notes: list[str] = []
    stale = stale_reads(data)
    if stale:
        names = "; ".join(
            f"`{uid.rsplit('.', 1)[-1]}` read {', '.join(f'`{rel}`' for rel in rels)}"
            for uid, rels in sorted(stale.items())[:5]
        )
        more = f"; and {len(stale) - 5} more" if len(stale) > 5 else ""
        notes.append(
            f"CI build: {len(stale)} model(s) read a relation in the build's own schema "
            f"that this run did not make ({names}{more}). dbt `--defer` reads a relation "
            "there in preference to production's, and one left by an earlier build may "
            "hold other data: the build then measures that. Add `--favor-state` to the "
            "build, or build into an empty schema."
        )
    builds, notes = _timed(data, builds, notes, connection)
    for uid, rels in stale.items():
        if uid in builds:
            builds[uid].leftovers = rels
    return builds, notes


def _timed(
    data: dict[str, Any], builds: dict[str, CiBuild], notes: list[str], connection: Any
) -> tuple[dict[str, CiBuild], list[str]]:
    """`builds` with Snowflake's own timing where the query history can be read."""
    window = run_window(data)
    if connection is None or window is None or not builds:
        return builds, notes
    start, end = window[0] - timedelta(seconds=30), window[1] + timedelta(seconds=120)
    rows: list[dict[str, Any]] | None = None
    truncated = False
    error = ""
    for source in SOURCES:
        try:
            rows, truncated = _window_rows(connection, source, start, end)
            break
        except Exception as exc:  # noqa: BLE001 - optional evidence: fall back to dbt's timing
            error = str(exc).splitlines()[0][:200]
    if rows is None:
        notes.append(
            f"CI build: could not read the query history ({error}); using dbt's own "
            "timing per model."
        )
        return builds, notes
    measured = builds_from_rows(rows, data)
    missing = sorted(set(builds) - set(measured))
    if missing:
        why = (
            f"the account ran more queries in those minutes than {2**MAX_SPLITS} lookups "
            f"of {RESULT_LIMIT:,} return"
            if truncated
            else "this role may not see the CI user's queries (it needs the same user, or "
            "MONITOR on the warehouse)"
        )
        notes.append(
            f"CI build: no queries found for {len(missing)} of {len(builds)} models "
            f"({why}); using dbt's own timing for those."
        )
    builds.update(measured)
    return builds, notes
