from __future__ import annotations

import csv
from datetime import datetime, timedelta, timezone

import pytest

from snowgate.history import aggregate, history_sql, load_history, parse_ts, rows_from_csv


@pytest.mark.parametrize(
    "text, expected",
    [
        ("2026-11-01 10:00:00.123 -0700", datetime(2026, 11, 1, 17, 0, 0, 123000, timezone.utc)),
        ("2026-11-01T10:00:00Z", datetime(2026, 11, 1, 10, tzinfo=timezone.utc)),
        ("2026-11-01 10:00:00", datetime(2026, 11, 1, 10, tzinfo=timezone.utc)),
        ("2026-11-01 10:00:00.5+05:30", datetime(2026, 11, 1, 4, 30, 0, 500000, timezone.utc)),
    ],
)
def test_parse_ts(text, expected):
    assert parse_ts(text) == expected


def test_parse_ts_rejects_garbage():
    with pytest.raises(ValueError):
        parse_ts("yesterday")


def _row(node, start, seconds, credits, bytes_=1e9, size="Medium", wh="WH"):
    end = start + timedelta(seconds=seconds)
    return {
        "node_id": node,
        "start_time": start.isoformat(),
        "end_time": end.isoformat(),
        "credits": credits,
        "bytes_scanned": bytes_,
        "warehouse_name": wh,
        "warehouse_size": size,
    }


def test_aggregate_groups_queries_into_runs():
    t0 = datetime(2026, 11, 1, tzinfo=timezone.utc)
    rows = []
    for hour in range(4):  # 4 runs, each = temp view + merge, seconds apart
        start = t0 + timedelta(hours=hour)
        rows.append(_row("model.p.f", start, 2, 0.0))
        rows.append(_row("model.p.f", start + timedelta(seconds=3), 60, 0.1, bytes_=2e9))
    rows.append(_row("test.p.not_a_model", t0, 1, 5.0))
    rows.append(_row("", t0, 1, 5.0))
    history = aggregate(rows, window_days=2)
    (m,) = history.models.values()
    assert m.runs == 4
    assert m.runs_per_day == 2.0
    assert m.credits_per_run == pytest.approx(0.1)
    assert m.bytes_per_run == pytest.approx(3e9)
    assert m.warehouse_size == "MEDIUM"
    assert m.monthly_credits() == pytest.approx(2.0 * 30 * 0.1)
    assert history.credits_per_tb["MEDIUM"] == pytest.approx(0.4 / (12e9 / 1e12))


def test_long_query_does_not_split_a_run():
    t0 = datetime(2026, 11, 1, tzinfo=timezone.utc)
    rows = [
        _row("model.p.f", t0, 3600, 1.0),  # one-hour merge
        _row("model.p.f", t0 + timedelta(seconds=3605), 5, 0.0),  # cleanup right after
    ]
    assert aggregate(rows, window_days=1).models["model.p.f"].runs == 1


def test_history_roundtrip(tmp_path):
    t0 = datetime(2026, 11, 1, tzinfo=timezone.utc)
    history = aggregate([_row("model.p.f", t0, 10, 0.2)], window_days=30, generated_at="now")
    path = tmp_path / "h.json"
    path.write_text(history.to_json(), encoding="utf-8")
    loaded = load_history(path)
    assert loaded.models == history.models
    assert loaded.credits_per_tb == history.credits_per_tb
    assert loaded.window_days == 30


def test_rows_from_snowsight_csv(tmp_path):
    path = tmp_path / "export.csv"
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            [
                "NODE_ID",
                "QUERY_ID",
                "START_TIME",
                "END_TIME",
                "BYTES_SCANNED",
                "WAREHOUSE_NAME",
                "WAREHOUSE_SIZE",
                "CREDITS",
            ]
        )
        writer.writerow(
            [
                "model.p.f",
                "q1",
                "2026-11-01 10:00:00.000 -0700",
                "2026-11-01 10:01:00.000 -0700",
                "1000",
                "WH",
                "X-Small",
                "0.01",
            ]
        )
    rows = rows_from_csv(path)
    history = aggregate(rows, window_days=1)
    assert history.models["model.p.f"].warehouse_size == "XSMALL"


def test_history_sql_braces_and_days():
    sql = history_sql(14)
    assert "dateadd(day, -14" in sql
    assert r"'/\\*\\s*(\\{[^*]*\\})\\s*\\*/'" in sql
    assert "{days}" not in sql


def test_window_must_be_positive():
    with pytest.raises(ValueError):
        aggregate([], window_days=0)


def test_history_sql_time_window_is_normalized_to_utc():
    since = datetime(2026, 12, 1, 6, 0, tzinfo=timezone(timedelta(hours=-6)))
    until = datetime(2026, 12, 1, 18, 0, tzinfo=timezone.utc)
    sql = history_sql(30, since, until)
    assert "qh.start_time >= '2026-12-01 12:00:00 +0000'::timestamp_tz" in sql
    assert "qh.start_time < '2026-12-01 18:00:00 +0000'::timestamp_tz" in sql
    assert "dateadd(day" not in sql


@pytest.mark.parametrize("bad", [(None, "x"), ("x", None), ("later", "earlier")])
def test_history_sql_rejects_bad_windows(bad):
    t = datetime(2026, 12, 1, tzinfo=timezone.utc)
    values = {"x": t, "later": t + timedelta(hours=1), "earlier": t, None: None}
    with pytest.raises(ValueError):
        history_sql(30, values[bad[0]], values[bad[1]])


def test_fractional_window_rates():
    t0 = datetime(2026, 11, 1, tzinfo=timezone.utc)
    rows = [_row("model.p.f", t0 + timedelta(hours=h), 10, 0.1) for h in range(3)]
    history = aggregate(rows, window_days=0.25)  # 3 runs in 6 hours
    assert history.models["model.p.f"].runs_per_day == pytest.approx(12)


def test_back_to_back_invocations_split_by_session():
    t0 = datetime(2026, 11, 1, tzinfo=timezone.utc)
    rows = []
    for run in range(3):  # three dbt invocations seconds apart
        start = t0 + timedelta(seconds=40 * run)
        for k in range(2):
            row = _row("model.p.f", start + timedelta(seconds=10 * k), 5, 0.1)
            row["session_id"] = 1000 + run
            rows.append(row)
    assert aggregate(rows, window_days=1).models["model.p.f"].runs == 3


def test_same_session_queries_stay_one_run():
    t0 = datetime(2026, 11, 1, tzinfo=timezone.utc)
    rows = []
    for k in range(3):
        row = _row("model.p.f", t0 + timedelta(seconds=20 * k), 5, 0.1)
        row["session_id"] = "42"
        rows.append(row)
    assert aggregate(rows, window_days=1).models["model.p.f"].runs == 1


def test_history_sql_selects_session():
    assert "qh.session_id" in history_sql(30) and "q.session_id" in history_sql(30)


def _session_run(node, start, session, credits, through, qtype=None):
    rows = []
    for k in range(2):
        row = _row(node, start + timedelta(seconds=10 * k), 5, credits)
        row["session_id"] = session
        row["attribution_through"] = through
        if qtype:
            row["query_type"] = qtype
        rows.append(row)
    return rows


T0 = datetime(2026, 12, 5, tzinfo=timezone.utc)
LATER = (T0 + timedelta(days=1)).isoformat()  # attribution watermark after every run


def test_runs_after_the_attribution_watermark_are_left_out_not_free():
    # Seen on a real account: QUERY_ATTRIBUTION_HISTORY lags hours behind QUERY_HISTORY,
    # and the left join turned the missing rows into 0 credits.
    through = (T0 + timedelta(seconds=30)).isoformat()
    rows = _session_run("model.p.f", T0, 1, 0.5, through)
    rows += _session_run("model.p.f", T0 + timedelta(minutes=1), 2, 0.0, through)
    h = aggregate(rows, window_days=1)
    m = h.models["model.p.f"]
    assert m.runs == 2 and m.runs_per_day == 2
    assert m.credits_per_run == pytest.approx(1.0)  # the run before the watermark only
    assert h.pending == {"model.p.f": 1}


def test_bookkeeping_queries_without_attribution_rows_do_not_block_a_run():
    # Real account 2026-12-05: MERGE and CREATE TABLE AS get attribution rows; BEGIN,
    # COMMIT, DESCRIBE, CREATE VIEW, DROP and USE never do, even at 0.4-0.7 s. A rule
    # that waited for every query kept every incremental model pending forever.
    through = (T0 + timedelta(hours=1)).isoformat()
    merge = _session_run("model.p.f", T0, 1, 0.5, through, "MERGE")[:1]
    commit = _session_run("model.p.f", T0 + timedelta(seconds=20), 1, 0.0, through, "COMMIT")
    h = aggregate(merge + commit[:1], window_days=1)
    assert h.pending == {}
    assert h.models["model.p.f"].credits_per_run == pytest.approx(0.5)


def test_no_attribution_at_all_means_pending():
    h = aggregate(_session_run("model.p.f", T0, 1, 0.0, None), window_days=1)
    assert "model.p.f" not in h.models and h.pending == {"model.p.f": 1}
    assert h.credits_per_tb == {}


def test_exports_without_the_watermark_count_every_run():
    rows = _session_run("model.p.f", T0, 1, 0.5, None)
    for row in rows:
        del row["attribution_through"]
    h = aggregate(rows, window_days=1)
    assert h.pending == {} and h.models["model.p.f"].credits_per_run == pytest.approx(1.0)


def test_pending_round_trips(tmp_path):
    h = aggregate(_session_run("model.p.f", T0, 1, 0.0, ""), window_days=1)
    path = tmp_path / "h.json"
    path.write_text(h.to_json(), encoding="utf-8")
    assert load_history(path).pending == {"model.p.f": 1}


def test_history_sql_reports_the_attribution_watermark():
    sql = history_sql(30)
    assert "max(end_time) as attribution_through" in sql and "w.attribution_through" in sql


def test_seconds_per_run_from_execution_time():
    t0 = datetime(2026, 12, 5, tzinfo=timezone.utc)
    rows = _session_run("model.p.f", t0, 1, 0.5, LATER)
    rows += _session_run("model.p.f", t0 + timedelta(minutes=1), 2, 0.5, LATER)
    for row, ms in zip(rows, (1000, 500, 2000, 500), strict=True):
        row["execution_time"] = ms
    m = aggregate(rows, window_days=1).models["model.p.f"]
    assert m.seconds_per_run == pytest.approx(2.0)  # 4,000 ms over 2 runs


def test_seconds_per_run_unknown_without_column():
    t0 = datetime(2026, 12, 5, tzinfo=timezone.utc)
    m = aggregate(_session_run("model.p.f", t0, 1, 0.5, LATER), window_days=1).models["model.p.f"]
    assert m.seconds_per_run is None


def test_old_history_files_still_load(tmp_path):
    path = tmp_path / "h.json"
    path.write_text(
        '{"version": 1, "window_days": 30, "models": {"model.p.f": {"unique_id": "model.p.f",'
        ' "runs": 3, "runs_per_day": 0.1, "credits_per_run": 1.0, "bytes_per_run": null,'
        ' "warehouse": "WH", "warehouse_size": "SMALL"}}}',
        encoding="utf-8",
    )
    assert load_history(path).models["model.p.f"].seconds_per_run is None


def test_warehouse_follows_execution_time_when_credits_tie():
    # Seen on a real account: per run, dbt sent USE + SELECT on the default warehouse
    # (XS) and USE + CREATE TABLE AS on the configured one (S); with no credits yet,
    # counting queries picked XS.
    t0 = datetime(2026, 12, 5, tzinfo=timezone.utc)
    rows = []
    for wh, size, ms in (("XS_WH", "X-Small", 20), ("XS_WH", "X-Small", 5),
                         ("S_WH", "Small", 10), ("S_WH", "Small", 930)):  # fmt: skip
        row = _row("model.p.f", t0, 1, 0.0, size=size, wh=wh)
        row["session_id"] = 1
        row["execution_time"] = ms
        rows.append(row)
    m = aggregate(rows, window_days=1).models["model.p.f"]
    assert (m.warehouse, m.warehouse_size) == ("S_WH", "SMALL")


def test_warehouse_follows_credits_first():
    t0 = datetime(2026, 12, 5, tzinfo=timezone.utc)
    a = _row("model.p.f", t0, 1, 0.9, wh="A")
    b = _row("model.p.f", t0, 1, 0.1, wh="B")
    a["execution_time"], b["execution_time"] = 100, 5000
    assert aggregate([a, b], window_days=1).models["model.p.f"].warehouse == "A"


def _typed_run(start, session, types_ms, credits_each=0.1):
    rows = []
    for k, (qtype, ms) in enumerate(types_ms):
        row = _row("model.p.f", start + timedelta(seconds=k), 1, credits_each)
        row.update(session_id=session, query_type=qtype, execution_time=ms)
        rows.append(row)
    return rows


def test_full_builds_are_measured_separately():
    # dbt on Snowflake: incremental runs MERGE from a temporary view; the first build
    # and --full-refresh are CREATE TABLE AS (statement types seen on a real account).
    t0 = datetime(2026, 12, 5, tzinfo=timezone.utc)
    rows = _typed_run(t0, 1, [("CREATE_TABLE_AS_SELECT", 4000)], credits_each=0.4)
    for i in range(3):
        rows += _typed_run(
            t0 + timedelta(minutes=1 + i),
            2 + i,
            [("CREATE_VIEW", 100), ("MERGE", 2000), ("COMMIT", 50)],
        )
    m = aggregate(rows, window_days=1).models["model.p.f"]
    assert m.runs == 4 and m.full_runs == 1
    assert m.full_credits_per_run == pytest.approx(0.4)
    assert m.full_seconds_per_run == pytest.approx(4.0)


def test_delete_insert_with_temp_table_is_not_a_full_build():
    t0 = datetime(2026, 12, 5, tzinfo=timezone.utc)
    rows = _typed_run(t0, 1, [("CREATE_TABLE_AS_SELECT", 500), ("DELETE", 300), ("INSERT", 400)])
    m = aggregate(rows, window_days=1).models["model.p.f"]
    assert m.full_runs == 0 and m.full_credits_per_run is None


def test_full_build_credits_wait_for_attribution():
    t0 = datetime(2026, 12, 5, tzinfo=timezone.utc)
    merge = _typed_run(t0, 2, [("MERGE", 2000)])
    full = _typed_run(t0 + timedelta(minutes=1), 1, [("CREATE_TABLE_AS_SELECT", 4000)])
    rows = merge + full
    for row in rows:
        row["attribution_through"] = (t0 + timedelta(seconds=30)).isoformat()
    m = aggregate(rows, window_days=1).models["model.p.f"]
    assert m.full_runs == 1 and m.full_credits_per_run is None
    assert m.full_seconds_per_run == pytest.approx(4.0)


def test_history_sql_selects_query_type():
    assert "qh.query_type" in history_sql(30) and "q.query_type" in history_sql(30)


def test_warehouse_sessions_round_trip_and_parse_csv_rows(tmp_path):
    from snowgate.history import History, warehouses_from_rows

    # A Snowsight CSV of `snowgate sql warehouses`: upper-case headers, text values.
    path = tmp_path / "w.csv"
    path.write_text(
        "WAREHOUSE_NAME,SESSIONS,UP_SECONDS,IDLE_SECONDS,WAREHOUSE_SIZE,"
        "METERED_CREDITS,METERED_UP_SECONDS\n"
        "snowgate_val_s,8,514.0,59.682,Small,0.437625,577.955\n"
        "BI_WH,3,90,,X-Small,,\n",
        encoding="utf-8",
    )
    usage = warehouses_from_rows(rows_from_csv(path))
    s = usage["SNOWGATE_VAL_S"]
    assert (s.sessions, s.size, s.idle_seconds) == (8, "SMALL", pytest.approx(59.682))
    assert s.credits_per_hour() == pytest.approx(0.437625 / (577.955 / 3600))
    assert usage["BI_WH"].idle_seconds is None and usage["BI_WH"].credits_per_hour() is None

    out = tmp_path / "h.json"
    out.write_text(History(1.0, warehouses=usage).to_json(), encoding="utf-8")
    assert load_history(out).warehouses == usage


def test_warehouse_sql_uses_the_history_window():
    from snowgate.history import warehouse_sql

    since = datetime(2026, 12, 6, 2, 21, 37, tzinfo=timezone.utc)
    sql = warehouse_sql(30, since, since + timedelta(minutes=16))
    assert "'2026-12-06 02:21:37 +0000'::timestamp_tz" in sql
    assert "'2026-12-06 02:37:37 +0000'::timestamp_tz" in sql
    assert "{" not in sql and "warehouse_events_history" in sql
    assert "dateadd(day, -7, current_timestamp())" in warehouse_sql(7)
    with pytest.raises(ValueError):
        warehouse_sql(30, since, since)


def test_dynamic_table_refreshes_round_trip_and_parse_rows(tmp_path):
    from snowgate.history import History, dynamic_tables_from_rows

    rows = [
        {
            "qualified_name": "SNOWGATE_VAL.DT_PROBE.AGG",
            "warehouse": "snowgate_val_xs",
            "target_lag_sec": "60",
            "refreshes": "10",
            "no_data_refreshes": "2",
            "full_refreshes": "1",
            "credits": "0.012",
            "full_credits": "0.004",
            "pending": "3",
            "covered_days": "0.01",
        },
        {"qualified_name": "", "refreshes": 1},
    ]
    dts = dynamic_tables_from_rows(rows)
    (dt,) = dts.values()
    assert dt.name == "SNOWGATE_VAL.DT_PROBE.AGG" and dt.warehouse == "SNOWGATE_VAL_XS"
    assert dt.data_refreshes() == 8 and dt.pending == 3
    assert dt.credits_per_full() == pytest.approx(0.004)
    assert dt.credits_per_incremental() == pytest.approx(0.008 / 7)
    assert dt.monthly_credits() == pytest.approx(0.012 / 0.01 * 30)
    path = tmp_path / "h.json"
    path.write_text(History(window_days=1, dynamic_tables=dts).to_json(), encoding="utf-8")
    assert load_history(path).dynamic_tables == dts


def test_dynamic_sql_uses_the_history_window():
    from snowgate.history import dynamic_sql

    sql = dynamic_sql(since=datetime(2026, 12, 1, tzinfo=timezone.utc),
                      until=datetime(2026, 12, 2, tzinfo=timezone.utc))  # fmt: skip
    assert "'2026-12-01 00:00:00 +0000'::timestamp_tz" in sql
    assert "dynamic_table_refresh_history" in sql and "query_attribution_history" in sql
    with pytest.raises(ValueError):
        dynamic_sql(since=datetime(2026, 12, 1, tzinfo=timezone.utc))


def test_shared_seconds_per_run_from_the_share_column():
    t0 = datetime(2026, 12, 5, tzinfo=timezone.utc)
    rows = _typed_run(t0, 1, [("CREATE_TABLE_AS_SELECT", 4000)], credits_each=0.4)
    rows += _typed_run(
        t0 + timedelta(minutes=1), 2, [("CREATE_VIEW", 100), ("MERGE", 2000), ("COMMIT", 50)]
    )
    for row, share in zip(rows, (1.5, 0.1, 0.9, ""), strict=True):
        row["share_seconds"] = share
    m = aggregate(rows, window_days=1).models["model.p.f"]
    assert m.shared_seconds_per_run == pytest.approx(2.5 / 2)
    assert m.full_shared_seconds_per_run == pytest.approx(1.5)


def test_shared_seconds_unknown_without_the_column():
    t0 = datetime(2026, 12, 5, tzinfo=timezone.utc)
    rows = _typed_run(t0, 1, [("CREATE_TABLE_AS_SELECT", 4000)], credits_each=0.4)
    m = aggregate(rows, window_days=1).models["model.p.f"]
    assert m.shared_seconds_per_run is None and m.full_shared_seconds_per_run is None


def test_history_sql_counts_every_query_on_the_models_warehouses():
    sql = history_sql(30)
    assert "{share}" not in sql and "s.share_seconds" in sql
    busy = sql.split("busy as (")[1].split("ev as (")[0]
    # Failed and non-dbt queries occupy the warehouse too.
    assert "execution_status" not in busy and "node_id like 'model.%'" in busy
    assert busy.count("qh.start_time >= dateadd(day, -30, current_timestamp())") == 1
