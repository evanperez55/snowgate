"""Historical cost per dbt model, from Snowflake's ACCOUNT_USAGE views.

Two ways in:
  1. `snowgate history --snowflake`: runs HISTORY_SQL with snowflake-connector-python.
  2. `snowgate sql history` prints HISTORY_SQL; run it in Snowsight, download the CSV,
     then `snowgate history --from-csv results.csv`. No credentials leave the browser.

Either way the result is one row per dbt model query; `aggregate` groups those into
runs and writes a small JSON file that `snowgate check` reads.
"""

from __future__ import annotations

import csv
import json
import re
from collections import defaultdict
from collections.abc import Iterable, Iterator
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .manifest import object_key
from .rules import normalize_size

HISTORY_VERSION = 1

# One row per successful query that dbt ran for a model. dbt prepends a JSON comment
# with node_id to every query by default; projects that put node_id in the query tag
# instead are covered by the query_tag branch.
# Credits come from QUERY_ATTRIBUTION_HISTORY: compute attributed to the query, without
# warehouse idle time. It has no rows for short queries and, as measured on a real account
# (2026-12-05), none for dbt's bookkeeping statements (BEGIN, COMMIT, DESCRIBE, USE, DROP,
# CREATE VIEW), some of them 0.4-0.7 s long. attribution_through is the newest row's
# end_time: runs that ended later are still waiting on Snowflake's lag.
# share_seconds ("warehouse seconds"): the query's execution time with every moment
# divided by n ** SHARING_EXPONENT, n = the queries executing on that warehouse then. A
# query that shares the warehouse runs longer for the same work, so execution seconds
# from a busy production run and from a quiet CI build do not compare.
# Measured 2026-12-09 on the test account (XSMALL, 17 builds of unchanged models with
# unchanged inputs, each at least 2 s, against their runs in a 16-model, 4-thread
# production job): built alone they took 0.38-0.78x the production execution seconds, so
# raw seconds are wrong; dividing by n they read 1.28-1.94x, so an even split overcorrects
# (one query alone does not use the whole warehouse). The exponent is the one that made
# all three kinds of build agree with production: at 0.75 the 17 read 0.93-1.56x, median
# 1.06 (alone 1.06, four at a time 1.05, inside a state:modified+ build 1.04).
SHARING_EXPONENT = 0.75
# SHARE_CTES computes it for the queries in a CTE named `busy` (query_id, warehouse_name,
# exec_start, end_time) without a range join: `before` is the running total of (segment
# length / queries executing) up to each start or end event, so a query's share is the
# total at its end minus the total at its start.
SHARE_CTES = """
ev as (
    select warehouse_name, query_id, exec_start as t, 1 as d from busy
    union all
    select warehouse_name, query_id, end_time as t, -1 as d from busy
),
seg as (
    select
        ev.*,
        sum(d) over (
            partition by warehouse_name order by t, d, query_id
            rows between unbounded preceding and current row
        ) as executing,
        lead(t) over (partition by warehouse_name order by t, d, query_id) as t_next
    from ev
),
f as (
    select
        seg.*,
        coalesce(
            sum(iff(
                executing > 0,
                datediff(millisecond, t, t_next) / pow(executing, {exponent}),
                0
            )) over (
                partition by warehouse_name order by t, d, query_id
                rows between unbounded preceding and 1 preceding
            ),
            0
        ) as before
    from seg
),
share as (
    select
        query_id,
        (max(iff(d = -1, before, null)) - max(iff(d = 1, before, null))) / 1000
            as share_seconds
    from f
    group by query_id
)
""".strip().replace("{exponent}", str(SHARING_EXPONENT))
HISTORY_SQL = r"""
-- snowgate: per-query cost of dbt models, {label}.
with q as (
    select
        qh.query_id,
        coalesce(
            try_parse_json(
                regexp_substr(qh.query_text, '/\\*\\s*(\\{{[^*]*\\}})\\s*\\*/', 1, 1, 'e', 1)
            ):node_id::string,
            try_parse_json(qh.query_tag):node_id::string
        ) as node_id,
        qh.session_id,
        qh.query_type,
        qh.start_time,
        qh.end_time,
        qh.bytes_scanned,
        qh.execution_time,
        qh.warehouse_name,
        qh.warehouse_size
    from snowflake.account_usage.query_history qh
    where {window}
      and qh.execution_status = 'SUCCESS'
      and (contains(qh.query_text, '"node_id"') or contains(qh.query_tag, '"node_id"'))
),
busy as (
    -- every query that executed on a warehouse the models ran on, failed ones included
    select
        qh.query_id,
        qh.warehouse_name,
        dateadd(millisecond, -qh.execution_time, qh.end_time) as exec_start,
        qh.end_time
    from snowflake.account_usage.query_history qh
    where {window}
      and qh.warehouse_size is not null
      and qh.execution_time > 0
      and qh.warehouse_name in (select warehouse_name from q where node_id like 'model.%')
),
{share}
select
    q.node_id,
    q.query_id,
    q.session_id,
    q.query_type,
    q.start_time,
    q.end_time,
    q.bytes_scanned,
    q.execution_time,
    q.warehouse_name,
    q.warehouse_size,
    coalesce(a.credits_attributed_compute, 0)
        + coalesce(a.credits_used_query_acceleration, 0) as credits,
    coalesce(s.share_seconds, 0) as share_seconds,
    w.attribution_through
from q
left join snowflake.account_usage.query_attribution_history a
    on a.query_id = q.query_id
left join share s
    on s.query_id = q.query_id
cross join (
    select max(end_time) as attribution_through
    from snowflake.account_usage.query_attribution_history
) w
where q.node_id like 'model.%'
order by q.node_id, q.start_time
""".strip()


def history_sql(
    days: int = 30, since: datetime | None = None, until: datetime | None = None
) -> str:
    """The history query for the last `days` days, or for [since, until) when given.

    since/until are datetimes, never raw strings, so nothing user-typed reaches the SQL.
    """
    if since is not None or until is not None:
        if since is None or until is None or until <= since:
            raise ValueError("since and until must both be set, with until after since")
        a = since.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        b = until.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        window = (
            f"qh.start_time >= '{a} +0000'::timestamp_tz "
            f"and qh.start_time < '{b} +0000'::timestamp_tz"
        )
        label = f"from {a} to {b} UTC"
        return HISTORY_SQL.format(window=window, label=label, share=SHARE_CTES)
    window = f"qh.start_time >= dateadd(day, -{int(days)}, current_timestamp())"
    return HISTORY_SQL.format(window=window, label=f"last {int(days)} days", share=SHARE_CTES)


# Warehouse sessions and what the meter billed for them. Query attribution (above) leaves
# out the time a warehouse runs with nothing to do: after its last query it idles until
# auto-suspend, and the meter bills that too. A model alone on a warehouse pays for it on
# every run (measured 2026-12-06: ~10x the query's own credits on SMALL).
# - sessions: RESUME_WAREHOUSE -> next SUSPEND_WAREHOUSE in WAREHOUSE_EVENTS_HISTORY,
#   running at any time in the window (a busy warehouse can stay up for hours).
#   idle_seconds: median time from a session's last query end to its suspend.
# - metered_credits / metered_up_seconds: WAREHOUSE_METERING_HISTORY compute credits per
#   hour against the session time inside those hours. Their ratio is what an hour of
#   running costs on this account, generation and region included (a Gen2 warehouse
#   metered 1.35x the Gen1 list rate, 2026-12-06). Events start a day early so sessions
#   already running at the window's first hour count.
WAREHOUSE_SQL = r"""
-- snowgate: warehouse sessions and metered credits, {label}.
with ev as (
    select warehouse_name, timestamp as ts, event_name
    from snowflake.account_usage.warehouse_events_history
    where timestamp >= dateadd('day', -1, date_trunc('hour', {start}))
      and timestamp < dateadd('hour', 2, {end})
      and event_name in ('RESUME_WAREHOUSE', 'SUSPEND_WAREHOUSE')
),
paired as (
    select warehouse_name, event_name, ts as resumed,
           lead(ts) over (partition by warehouse_name order by ts) as suspended,
           lead(event_name) over (partition by warehouse_name order by ts) as next_event
    from ev
),
sessions as (
    select p.warehouse_name, p.resumed, p.suspended,
           max(q.end_time) as last_query_end,
           max(q.warehouse_size) as warehouse_size
    from paired p
    left join snowflake.account_usage.query_history q
        on q.warehouse_name = p.warehouse_name
       and q.start_time >= dateadd('day', -2, date_trunc('hour', {start}))
       and q.start_time < dateadd('hour', 2, {end})
       and q.end_time > p.resumed
       and q.end_time <= p.suspended
    where p.event_name = 'RESUME_WAREHOUSE' and p.next_event = 'SUSPEND_WAREHOUSE'
    group by 1, 2, 3
),
meter as (
    select warehouse_name, start_time as hour, credits_used_compute as credits
    from snowflake.account_usage.warehouse_metering_history
    where start_time >= date_trunc('hour', {start}) and start_time < {end}
),
overlap as (
    select m.warehouse_name, m.hour, m.credits,
           sum(datediff('millisecond', greatest(s.resumed, m.hour),
                        least(s.suspended, dateadd('hour', 1, m.hour)))) / 1000 as up_seconds
    from meter m
    join sessions s
        on s.warehouse_name = m.warehouse_name
       and s.resumed < dateadd('hour', 1, m.hour)
       and s.suspended > m.hour
    group by 1, 2, 3
),
rate as (
    select warehouse_name, sum(credits) as metered_credits,
           sum(up_seconds) as metered_up_seconds
    from overlap
    group by 1
)
select
    s.warehouse_name,
    count(*) as sessions,
    sum(datediff('millisecond', s.resumed, s.suspended)) / 1000 as up_seconds,
    median(datediff('millisecond', s.last_query_end, s.suspended)) / 1000 as idle_seconds,
    max(s.warehouse_size) as warehouse_size,
    max(r.metered_credits) as metered_credits,
    max(r.metered_up_seconds) as metered_up_seconds
from sessions s
left join rate r on r.warehouse_name = s.warehouse_name
where s.resumed < {end} and s.suspended > {start}
group by 1
order by 1
""".strip()


def warehouse_sql(
    days: int = 30, since: datetime | None = None, until: datetime | None = None
) -> str:
    """The warehouse-session query for the same window as `history_sql`."""
    if since is not None or until is not None:
        if since is None or until is None or until <= since:
            raise ValueError("since and until must both be set, with until after since")
        a = since.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        b = until.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        return WAREHOUSE_SQL.format(
            start=f"'{a} +0000'::timestamp_tz",
            end=f"'{b} +0000'::timestamp_tz",
            label=f"from {a} to {b} UTC",
        )
    return WAREHOUSE_SQL.format(
        start=f"dateadd(day, -{int(days)}, current_timestamp())",
        end="current_timestamp()",
        label=f"last {int(days)} days",
    )


def window_days_between(since: datetime, until: datetime) -> float:
    return (until - since).total_seconds() / 86400


@dataclass
class ModelCost:
    unique_id: str
    runs: int
    runs_per_day: float
    credits_per_run: float
    bytes_per_run: float | None
    warehouse: str | None
    warehouse_size: str | None
    # Warehouse execution seconds per run (QUERY_HISTORY.EXECUTION_TIME, which has no
    # attribution lag). None for older history files and CSVs without the column.
    seconds_per_run: float | None = None
    # Runs that rebuilt the whole table (CREATE TABLE AS with no MERGE/INSERT/DELETE):
    # the first build and --full-refresh of an incremental model, or every run of a
    # table model. Their measured cost sizes "this model becomes a full rebuild".
    full_runs: int = 0
    full_credits_per_run: float | None = None
    full_seconds_per_run: float | None = None
    # Warehouse seconds per run: execution time discounted for the queries sharing the
    # warehouse at each moment (HISTORY_SQL's share_seconds). None for history files and
    # CSVs from before the column existed.
    shared_seconds_per_run: float | None = None
    full_shared_seconds_per_run: float | None = None

    def monthly_credits(self) -> float:
        return self.runs_per_day * 30 * self.credits_per_run


# Less metered session time than this says too little about a warehouse's hourly rate.
MIN_METERED_SECONDS = 300.0


@dataclass
class WarehouseUsage:
    """One warehouse's sessions in the window (WAREHOUSE_SQL)."""

    name: str
    sessions: int
    up_seconds: float
    # Median seconds from a session's last query to its suspend: the idle tail.
    idle_seconds: float | None = None
    size: str | None = None
    metered_credits: float | None = None
    metered_up_seconds: float | None = None

    def credits_per_hour(self) -> float | None:
        """What an hour of this warehouse running cost, from the meter."""
        if not self.metered_credits or not self.metered_up_seconds:
            return None
        if self.metered_up_seconds < MIN_METERED_SECONDS:
            return None
        return self.metered_credits / (self.metered_up_seconds / 3600)


def warehouses_from_rows(rows: Iterable[dict[str, Any]]) -> dict[str, WarehouseUsage]:
    """WarehouseUsage per upper-cased name from WAREHOUSE_SQL rows (connector or CSV)."""

    def opt(value: Any) -> float | None:
        return None if value in (None, "") else float(value)

    out: dict[str, WarehouseUsage] = {}
    for row in rows:
        name = str(row.get("warehouse_name") or "").strip().upper()
        if not name:
            continue
        out[name] = WarehouseUsage(
            name=name,
            sessions=int(_num(row.get("sessions"))),
            up_seconds=_num(row.get("up_seconds")),
            idle_seconds=opt(row.get("idle_seconds")),
            size=normalize_size(row.get("warehouse_size")),
            metered_credits=opt(row.get("metered_credits")),
            metered_up_seconds=opt(row.get("metered_up_seconds")),
        )
    return out


# Dynamic tables refresh on Snowflake's schedule, outside dbt runs, so HISTORY_SQL never
# sees those queries. DYNAMIC_TABLE_REFRESH_HISTORY gives each refresh its query_id, and
# QUERY_ATTRIBUTION_HISTORY its credits. Refreshes that ended after attribution's newest
# row are counted as pending, not as free; covered_days is the window they leave.
DYNAMIC_SQL = r"""
-- snowgate: dynamic-table refreshes and their credits, {label}.
with w as (
    select max(end_time) as attribution_through
    from snowflake.account_usage.query_attribution_history
),
r as (
    select
        r.qualified_name,
        r.warehouse,
        r.target_lag_sec,
        r.refresh_action,
        coalesce(r.refresh_end_time <= w.attribution_through, false) as attributed,
        coalesce(a.credits_attributed_compute, 0)
            + coalesce(a.credits_used_query_acceleration, 0) as credits,
        w.attribution_through
    from snowflake.account_usage.dynamic_table_refresh_history r
    cross join w
    left join snowflake.account_usage.query_attribution_history a
        on a.query_id = r.query_id
    where r.state = 'SUCCEEDED'
      and r.refresh_start_time >= {start}
      and r.refresh_start_time < {end}
)
select
    qualified_name,
    max(warehouse) as warehouse,
    max(target_lag_sec) as target_lag_sec,
    count_if(attributed) as refreshes,
    count_if(attributed and refresh_action = 'NO_DATA') as no_data_refreshes,
    count_if(attributed and refresh_action in ('FULL', 'REINITIALIZE')) as full_refreshes,
    sum(iff(attributed, credits, 0)) as credits,
    sum(iff(attributed and refresh_action in ('FULL', 'REINITIALIZE'), credits, 0))
        as full_credits,
    count_if(not attributed) as pending,
    datediff('second', {start}, least({end}, max(attribution_through))) / 86400
        as covered_days
from r
group by 1
order by 1
""".strip()


def dynamic_sql(
    days: int = 30, since: datetime | None = None, until: datetime | None = None
) -> str:
    """The dynamic-table refresh query for the same window as `history_sql`."""
    if since is not None or until is not None:
        if since is None or until is None or until <= since:
            raise ValueError("since and until must both be set, with until after since")
        a = since.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        b = until.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        return DYNAMIC_SQL.format(
            start=f"'{a} +0000'::timestamp_tz",
            end=f"'{b} +0000'::timestamp_tz",
            label=f"from {a} to {b} UTC",
        )
    return DYNAMIC_SQL.format(
        start=f"dateadd(day, -{int(days)}, current_timestamp())",
        end="current_timestamp()",
        label=f"last {int(days)} days",
    )


@dataclass
class DynamicTableCost:
    """One dynamic table's refreshes in the window (DYNAMIC_SQL)."""

    name: str
    refreshes: int
    no_data_refreshes: int
    full_refreshes: int
    credits: float
    full_credits: float
    # Days of the window whose refreshes have credit attribution.
    window_days: float
    warehouse: str | None = None
    target_lag_sec: float | None = None
    pending: int = 0

    def monthly_credits(self) -> float | None:
        return self.credits / self.window_days * 30 if self.window_days > 0 else None

    def data_refreshes(self) -> int:
        """Refreshes that had new data to process (NO_DATA ones skip the work)."""
        return self.refreshes - self.no_data_refreshes

    def credits_per_incremental(self) -> float | None:
        n = self.data_refreshes() - self.full_refreshes
        return (self.credits - self.full_credits) / n if n > 0 else None

    def credits_per_full(self) -> float | None:
        return self.full_credits / self.full_refreshes if self.full_refreshes else None


def dynamic_tables_from_rows(rows: Iterable[dict[str, Any]]) -> dict[str, DynamicTableCost]:
    """DynamicTableCost per object_key(qualified_name) from DYNAMIC_SQL rows."""
    out: dict[str, DynamicTableCost] = {}
    for row in rows:
        key = object_key(str(row.get("qualified_name") or ""))
        if not key:
            continue
        lag = row.get("target_lag_sec")
        out[key] = DynamicTableCost(
            name=key,
            refreshes=int(_num(row.get("refreshes"))),
            no_data_refreshes=int(_num(row.get("no_data_refreshes"))),
            full_refreshes=int(_num(row.get("full_refreshes"))),
            credits=_num(row.get("credits")),
            full_credits=_num(row.get("full_credits")),
            window_days=_num(row.get("covered_days")),
            warehouse=(str(row.get("warehouse") or "").strip().upper() or None),
            target_lag_sec=None if lag in (None, "") else float(lag),
            pending=int(_num(row.get("pending"))),
        )
    return out


@dataclass
class History:
    window_days: float
    models: dict[str, ModelCost] = field(default_factory=dict)
    # Credits per terabyte scanned, by normalized warehouse size, measured on this account.
    credits_per_tb: dict[str, float] = field(default_factory=dict)
    generated_at: str | None = None
    # Models whose runs Snowflake has not attributed credits to yet (it lags by hours):
    # unique_id -> runs left out. Their cost is unknown, never zero.
    pending: dict[str, int] = field(default_factory=dict)
    # Warehouse sessions and metered rates (WAREHOUSE_SQL), by upper-cased name. Empty
    # when the history was built without them (CSV without --warehouses-csv, older files).
    warehouses: dict[str, WarehouseUsage] = field(default_factory=dict)
    # Dynamic-table refreshes (DYNAMIC_SQL), by object_key(qualified name). Empty when
    # the history was built without them.
    dynamic_tables: dict[str, DynamicTableCost] = field(default_factory=dict)

    def get(self, unique_id: str) -> ModelCost | None:
        return self.models.get(unique_id)

    def median_runs_per_day(self) -> float | None:
        values = sorted(m.runs_per_day for m in self.models.values())
        if not values:
            return None
        mid = len(values) // 2
        return values[mid] if len(values) % 2 else (values[mid - 1] + values[mid]) / 2

    def to_json(self) -> str:
        payload = {
            "version": HISTORY_VERSION,
            "window_days": self.window_days,
            "generated_at": self.generated_at,
            "credits_per_tb": self.credits_per_tb,
            "pending": dict(sorted(self.pending.items())),
            "models": {uid: asdict(m) for uid, m in sorted(self.models.items())},
        }
        if self.warehouses:
            payload["warehouses"] = {n: asdict(w) for n, w in sorted(self.warehouses.items())}
        if self.dynamic_tables:
            payload["dynamic_tables"] = {
                n: asdict(d) for n, d in sorted(self.dynamic_tables.items())
            }
        return json.dumps(payload, indent=2)


def load_history(path: str | Path) -> History:
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if data.get("version") != HISTORY_VERSION:
        raise ValueError(f"{path}: unsupported history version {data.get('version')!r}")
    models = {uid: ModelCost(**m) for uid, m in (data.get("models") or {}).items()}
    return History(
        window_days=float(data["window_days"]),
        models=models,
        credits_per_tb={k: float(v) for k, v in (data.get("credits_per_tb") or {}).items()},
        generated_at=data.get("generated_at"),
        pending={k: int(v) for k, v in (data.get("pending") or {}).items()},
        warehouses={n: WarehouseUsage(**w) for n, w in (data.get("warehouses") or {}).items()},
        dynamic_tables={
            n: DynamicTableCost(**d) for n, d in (data.get("dynamic_tables") or {}).items()
        },
    )


# --- row parsing ---------------------------------------------------------------------

_TS = re.compile(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(\.\d+)?\s*(Z|[+-]\d{2}:?\d{2})?$")


def parse_ts(value: Any) -> datetime:
    """Parse the timestamp forms Snowsight CSVs and the Python connector produce."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    text = str(value).strip()
    m = _TS.match(text)
    if not m:
        raise ValueError(f"unrecognized timestamp: {text!r}")
    date, time, frac, tz = m.groups()
    micro = int(((frac or ".0")[1:] + "000000")[:6])
    dt = datetime.fromisoformat(f"{date}T{time}").replace(microsecond=micro)
    if tz in (None, "Z"):
        return dt.replace(tzinfo=timezone.utc)
    sign = 1 if tz[0] == "+" else -1
    digits = tz[1:].replace(":", "")
    offset = timedelta(hours=int(digits[:2]), minutes=int(digits[2:]))
    return dt.replace(tzinfo=timezone(sign * offset))


def _num(value: Any) -> float:
    if value is None or value == "":
        return 0.0
    return float(value)


_INCREMENTAL_TYPES = {"MERGE", "INSERT", "DELETE", "UPDATE", "MULTI_TABLE_INSERT"}


def _is_full_build(run: list[dict[str, Any]]) -> bool:
    types = {q["type"] for q in run if q["type"]}
    return "CREATE_TABLE_AS_SELECT" in types and not (types & _INCREMENTAL_TYPES)


def iter_csv(
    path: str | Path, require: tuple[str, ...] = (), timestamps: tuple[str, ...] = ()
) -> Iterator[dict[str, Any]]:
    """Rows of a Snowsight CSV export, keys lower-cased, one at a time: the history of a
    large account is millions of rows, and holding them all next to the aggregation's
    own records took 2.6 GB per million rows (0.7 GB when streamed; measured).

    `require` names columns the file must have: another file (or an export of another
    query) would otherwise read as an empty history, and every model would later show as
    "not sized". `timestamps` names columns that must hold timestamps: a spreadsheet that
    saves the file rewrites them ("12/10/2026 23:59") and drops the seconds that separate
    one run from the next."""
    with open(path, newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        columns = {(name or "").strip().lower() for name in reader.fieldnames or ()}
        missing = [c.upper() for c in require if c not in columns]
        if missing:
            raise ValueError(
                f"{path}: no column {', '.join(missing)}. Expected the CSV export, header "
                "row included, of the query `snowgate sql` prints."
            )
        for number, raw in enumerate(reader, start=2):  # line 1 is the header
            row = {(k or "").strip().lower(): v for k, v in raw.items()}
            for column in timestamps:
                value = row.get(column)
                if value in (None, ""):
                    continue
                try:
                    parse_ts(value)
                except ValueError:
                    raise ValueError(
                        f"{path}, line {number}: {column.upper()} is {value!r}, not a "
                        "timestamp like 2026-12-01 14:00:00.000 +0000. A spreadsheet "
                        "rewrites timestamps when it saves a CSV: use the file as Snowsight "
                        "downloaded it."
                    ) from None
            yield row


def rows_from_csv(
    path: str | Path, require: tuple[str, ...] = (), timestamps: tuple[str, ...] = ()
) -> list[dict[str, Any]]:
    """Every row of `iter_csv` at once, for the small exports (warehouses, dynamic tables)."""
    return list(iter_csv(path, require, timestamps))


# --- aggregation ---------------------------------------------------------------------


def aggregate(
    rows: Iterable[dict[str, Any]],
    window_days: float,
    gap_minutes: float = 10.0,
    generated_at: str | None = None,
) -> History:
    """Group per-query rows into model runs and average them.

    A model run issues several queries back to back (create temp view, merge, ...), all
    on one Snowflake session; each dbt invocation opens new sessions. So a new run starts
    when the session changes. Rows without a session id (older CSV exports) fall back to
    time: a new run starts when a query begins more than `gap_minutes` after the
    previous query for the same model ended.
    """
    if window_days <= 0:
        raise ValueError("window_days must be positive")
    per_node: dict[str, list[dict[str, Any]]] = defaultdict(list)
    has_shared = True
    has_watermark = False
    watermark: datetime | None = None
    for row in rows:
        if "attribution_through" in row:
            has_watermark = True
            value = row["attribution_through"]
            if value not in (None, ""):
                ts = parse_ts(value)
                watermark = ts if watermark is None else max(watermark, ts)
        node_id = (row.get("node_id") or "").strip()
        if not node_id.startswith("model."):
            continue
        if "share_seconds" not in row:
            has_shared = False
        per_node[node_id].append(
            {
                "start": parse_ts(row["start_time"]),
                "end": parse_ts(row["end_time"]),
                "credits": _num(row.get("credits")),
                "bytes": _num(row.get("bytes_scanned")),
                "ms": None
                if row.get("execution_time") in (None, "")
                else _num(row["execution_time"]),
                "warehouse": (row.get("warehouse_name") or None),
                "size": normalize_size(row.get("warehouse_size")),
                "session": str(row.get("session_id") or "").strip() or None,
                "type": (str(row.get("query_type") or "").strip().upper() or None),
                "shared": _num(row.get("share_seconds")),
            }
        )

    gap = timedelta(minutes=gap_minutes)
    models: dict[str, ModelCost] = {}
    pending: dict[str, int] = {}
    size_credits: dict[str, float] = defaultdict(float)
    size_bytes: dict[str, float] = defaultdict(float)
    full_size_credits: dict[str, float] = defaultdict(float)
    full_size_bytes: dict[str, float] = defaultdict(float)

    for node_id, queries in per_node.items():
        queries.sort(key=lambda q: q["start"])
        run_list: list[list[dict[str, Any]]] = []
        prev_end: datetime | None = None
        prev_session: str | None = None
        for q in queries:
            new_session = q["session"] is not None and q["session"] != prev_session
            if prev_end is None or new_session or q["start"] - prev_end > gap:
                run_list.append([])
            run_list[-1].append(q)
            prev_end = q["end"] if prev_end is None else max(prev_end, q["end"])
            prev_session = q["session"]
        runs = len(run_list)
        # Credits only from runs that ended by the attribution watermark: a newer run
        # would count as nearly free. Older queries without a row stay at 0 credits, as
        # Snowflake attributes them (bookkeeping statements never get rows). Exports
        # without the column (older CSVs) count every run.
        if has_watermark:
            complete = [
                run
                for run in run_list
                if watermark is not None and max(q["end"] for q in run) <= watermark
            ]
        else:
            complete = run_list
        if not complete:
            pending[node_id] = runs
            continue
        if len(complete) < runs:
            pending[node_id] = runs - len(complete)
        credits = sum(q["credits"] for run in complete for q in run)
        bytes_ = sum(q["bytes"] for q in queries)
        # Which warehouse a model runs on: the one with the most credits, then the most
        # execution time. dbt sends tiny bookkeeping queries (USE, SELECT) on the default
        # warehouse and builds on the configured one; queries under ~100 ms get no
        # attribution, so counting queries can pick the wrong one (seen on a real account).
        wh_weight: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0])
        sz_weight: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0])
        for run in complete:
            for q in run:
                if q["warehouse"]:
                    wh_weight[q["warehouse"]][0] += q["credits"]
                    wh_weight[q["warehouse"]][1] += q["ms"] or 0.0
                if q["size"]:
                    sz_weight[q["size"]][0] += q["credits"]
                    sz_weight[q["size"]][1] += q["ms"] or 0.0
                    size_credits[q["size"]] += q["credits"]
                    size_bytes[q["size"]] += q["bytes"]
        full = [run for run in run_list if _is_full_build(run)]
        complete_ids = {id(run) for run in complete}
        full_complete = [run for run in full if id(run) in complete_ids]
        for run in full_complete:
            for q in run:
                if q["size"]:
                    full_size_credits[q["size"]] += q["credits"]
                    full_size_bytes[q["size"]] += q["bytes"]
        full_ms = [q["ms"] for run in full for q in run if q["warehouse"]]
        models[node_id] = ModelCost(
            unique_id=node_id,
            runs=runs,
            runs_per_day=runs / window_days,
            credits_per_run=credits / len(complete),
            bytes_per_run=bytes_ / runs if bytes_ else None,
            seconds_per_run=(
                sum(q["ms"] for q in queries if q["warehouse"]) / 1000 / runs
                if all(q["ms"] is not None for q in queries if q["warehouse"])
                else None
            ),
            warehouse=max(wh_weight, key=lambda k: tuple(wh_weight[k])) if wh_weight else None,
            warehouse_size=(
                max(sz_weight, key=lambda k: tuple(sz_weight[k])) if sz_weight else None
            ),
            full_runs=len(full),
            full_credits_per_run=(
                sum(q["credits"] for run in full_complete for q in run) / len(full_complete)
                if full_complete
                else None
            ),
            full_seconds_per_run=(
                sum(full_ms) / 1000 / len(full)
                if full and all(ms is not None for ms in full_ms)
                else None
            ),
            shared_seconds_per_run=(
                sum(q["shared"] for q in queries if q["warehouse"]) / runs if has_shared else None
            ),
            full_shared_seconds_per_run=(
                sum(q["shared"] for run in full for q in run if q["warehouse"]) / len(full)
                if has_shared and full
                else None
            ),
        )

    # Credits per TB read, used to size new table models (which run CREATE TABLE AS).
    # Measured on a real account, MERGE costs ~10x more per byte read than CREATE TABLE
    # AS, so the rate comes from full builds where the window has any for that size.
    def _rate(credits: dict[str, float], bytes_: dict[str, float]) -> dict[str, float]:
        return {
            size: credits[size] / (bytes_[size] / 1e12)
            for size in credits
            if bytes_[size] > 0 and credits[size] > 0
        }

    credits_per_tb = _rate(size_credits, size_bytes)
    credits_per_tb.update(_rate(full_size_credits, full_size_bytes))
    return History(
        window_days=window_days,
        models=models,
        credits_per_tb=credits_per_tb,
        generated_at=generated_at,
        pending=pending,
    )
