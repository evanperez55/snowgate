from __future__ import annotations

from dataclasses import replace

import pytest

from snowgate.ci import CiBuild
from snowgate.estimate import Estimator, estimate_all, totals
from snowgate.explain import FileExplainer, NullExplainer, Plan
from snowgate.history import DynamicTableCost, History, ModelCost, WarehouseUsage
from snowgate.manifest import Change, Model

from .conftest import DEMO_SIZES


def _by_name(estimates):
    return {e.name: e for e in estimates}


def test_demo_estimates(demo_changes, demo_history, demo_paths):
    est = _by_name(
        estimate_all(
            demo_changes,
            Estimator(demo_history, FileExplainer(demo_paths["explain"]), DEMO_SIZES),
        )
    )
    # fct_orders: 24 runs/day * 0.15 credits = 108 credits/month today; a full rebuild
    # assigns 600 GB instead of 12 GB (50x). No full build in the history, so bytes are
    # only an upper bound: range 1x..50x, point at the log-scale middle (sqrt 50).
    fct = est["fct_orders"]
    assert fct.baseline_credits == pytest.approx(108)
    assert fct.credits_low == pytest.approx(0)
    assert fct.credits_high == pytest.approx(108 * 49)
    assert fct.credits_point == pytest.approx(108 * (50**0.5 - 1))
    assert fct.confidence == "explain"
    assert "upper bound" in fct.basis

    # Removed model saves exactly its measured cost.
    assert est["legacy_region_report"].credits_point == pytest.approx(-24 * 30 * 0.04)

    # Warehouse MEDIUM -> XLARGE, no SQL change: between 1x and 4x today's 24 credits.
    dim = est["dim_customers"]
    assert (dim.credits_low, dim.credits_point, dim.credits_high) == pytest.approx((0, 36, 72))

    # New table: 50 GB/run at 9 credits/TB, median frequency 24/day.
    matrix = est["customer_region_matrix"]
    assert matrix.credits_point == pytest.approx(0.05 * 9 * 24 * 30)

    # SQL change scans 9.5 GB vs 8 GB.
    agg = est["agg_daily_revenue"]
    assert agg.credits_point == pytest.approx(36 * (9.5 / 8 - 1))


def test_without_explain_sql_changes_are_not_sized(demo_changes, demo_history):
    est = _by_name(estimate_all(demo_changes, Estimator(demo_history, NullExplainer(), DEMO_SIZES)))
    assert not est["fct_orders"].sized
    assert "EXPLAIN" in est["fct_orders"].basis
    assert not est["customer_region_matrix"].sized
    # Removal and warehouse change only need history.
    assert est["legacy_region_report"].sized
    assert est["dim_customers"].sized


def test_without_history_nothing_is_priced_but_views_are_free(demo_changes, demo_paths):
    est = estimate_all(demo_changes, Estimator(None, FileExplainer(demo_paths["explain"])))
    tot = totals(est)
    assert tot.point == 0
    assert tot.sized == 0


def _model(uid="model.p.m", materialized="table", raw="select 1", deps=(), **config):
    return Model(
        uid,
        uid.rsplit(".", 1)[-1],
        materialized,
        raw,
        raw,
        {"materialized": materialized, **config},
        tuple(deps),
        "",
        "",
    )


def _history(**models):
    return History(
        window_days=30,
        models={
            uid: ModelCost(uid, int(r * 30), r, c, b, "WH", "MEDIUM")
            for uid, (r, c, b) in models.items()
        },
        credits_per_tb={"MEDIUM": 10.0},
    )


class _Bytes:
    def __init__(self, **values):
        self.values = values

    def bytes_for(self, model, side):
        return self.values.get(f"{model.name}_{side}")


def test_table_to_view_removes_build_cost():
    h = _history(**{"model.p.m": (24, 0.1, 1e9)})
    change = Change(
        "modified",
        _model(),
        _model(materialized="view"),
        False,
        {"materialized": ("table", "view")},
    )
    (e,) = estimate_all([change], Estimator(h))
    assert (e.credits_low, e.credits_point, e.credits_high) == pytest.approx((-72, -72, 0))


def test_new_model_inherits_parent_frequency():
    h = _history(**{"model.p.parent": (96, 0.01, 1e9), "model.p.other": (1, 0.01, 1e9)})
    change = Change("added", None, _model(deps=["model.p.parent"]))
    (e,) = estimate_all([change], Estimator(h, _Bytes(m_head=100e9)))
    # 0.1 TB * 10 credits/TB * 96 runs/day * 30
    assert e.credits_point == pytest.approx(0.1 * 10 * 96 * 30)
    assert "parent" in e.basis


def _sized_history(**models):
    """uid -> (runs/day, credits/run, bytes scanned/run, warehouse, size)."""
    return History(
        window_days=30,
        models={uid: ModelCost(uid, int(v[0] * 30), *v) for uid, v in models.items()},
        # bytes_scanned rate: what the fallback would use
        credits_per_tb={"XSMALL": 10.0, "SMALL": 500.0},
    )


def test_new_model_rate_is_calibrated_in_explain_bytes():
    # Measured 2026-12-06: EXPLAIN assigned 2-11x the bytes a table model scanned, so a
    # bytes_scanned rate times EXPLAIN bytes overstated new tables. Peers fix the unit.
    h = _sized_history(**{
        "model.p.a": (24, 0.002, 1e9, "XS", "XSMALL"),
        "model.p.b": (24, 0.001, 1e9, "XS", "XSMALL"),
    })  # fmt: skip
    peers = {"model.p.a": _model("model.p.a"), "model.p.b": _model("model.p.b")}
    explain = _Bytes(a_base=4e9, b_base=1e9, m_head=10e9)
    change = Change("added", None, _model(deps=["model.p.a"]))
    (e,) = estimate_all([change], Estimator(h, explain, peers=peers))
    rate = 0.003 / (5e9 / 1e12)  # 0.6 credits per EXPLAIN TB
    assert e.credits_point == pytest.approx(10e9 / 1e12 * rate * 24 * 30)
    assert "EXPLAIN on 2 table models" in e.basis and "XSMALL" in e.basis


def test_new_model_without_warehouse_uses_the_default_warehouse_size():
    # The benchmark's new model ran on the profile's XS warehouse, but the old rule took
    # the size with the most spend: SMALL, priced by one tiny model at ~47 credits/TB.
    h = _sized_history(**{
        "model.p.a": (24, 0.001, 1e9, "XS", "XSMALL"),
        "model.p.big": (24, 0.05, 1e9, "S", "SMALL"),
    })  # fmt: skip
    peers = {
        "model.p.a": _model("model.p.a"),
        "model.p.big": _model("model.p.big", snowflake_warehouse="S"),
    }
    explain = _Bytes(a_base=1e9, big_base=1e9, m_head=1e9)
    (e,) = estimate_all([Change("added", None, _model())], Estimator(h, explain, peers=peers))
    assert e.credits_point == pytest.approx(0.001 * 24 * 30)  # a's rate, a's frequency
    assert "XSMALL" in e.basis


def test_incremental_models_do_not_calibrate_new_tables():
    # A MERGE costs ~10x a CREATE TABLE AS per byte, and EXPLAIN sees its incremental branch.
    h = _sized_history(**{
        "model.p.inc": (24, 0.5, 1e9, "XS", "XSMALL"),
        "model.p.a": (24, 0.001, 1e9, "XS", "XSMALL"),
    })  # fmt: skip
    peers = {"model.p.inc": _model("model.p.inc", "incremental"), "model.p.a": _model("model.p.a")}
    explain = _Bytes(inc_base=1e8, a_base=1e9, m_head=1e9)
    (e,) = estimate_all([Change("added", None, _model())], Estimator(h, explain, peers=peers))
    assert "EXPLAIN on 1 table model " in e.basis
    assert e.credits_point == pytest.approx(0.001 * 24 * 30)


def test_without_peers_the_history_rate_is_kept():
    h = _sized_history(**{"model.p.a": (24, 0.001, 1e9, "XS", "XSMALL")})
    (e,) = estimate_all([Change("added", None, _model())], Estimator(h, _Bytes(m_head=1e12)))
    assert e.credits_point == pytest.approx(10.0 * 24 * 30)  # bytes_scanned rate, XSMALL
    assert "EXPLAIN on" not in e.basis


def test_new_incremental_with_filter_is_bounded_by_full_scan():
    raw = "select * from s {% if is_incremental() %} where ts > 1 {% endif %}"
    h = _history(**{"model.p.x": (24, 0.01, 1e9)})
    change = Change("added", None, _model(materialized="incremental", raw=raw))
    (e,) = estimate_all([change], Estimator(h, _Bytes(m_head=100e9)))
    full = 0.1 * 10 * 24 * 30
    assert e.credits_high == pytest.approx(full)
    assert e.credits_point < e.credits_high
    assert "Upper bound" in e.basis


def test_unknown_new_warehouse_is_not_sized():
    h = _history(**{"model.p.m": (24, 0.1, 1e9)})
    change = Change(
        "modified",
        _model(snowflake_warehouse="A"),
        _model(snowflake_warehouse="B"),
        False,
        {"snowflake_warehouse": ("A", "B")},
    )
    (e,) = estimate_all([change], Estimator(h))
    assert not e.sized


def _move(old, new):
    return Change(
        "modified",
        _model(snowflake_warehouse=old),
        _model(snowflake_warehouse=new),
        False,
        {"snowflake_warehouse": (old, new)},
    )


def test_move_to_an_unused_warehouse_includes_its_resume_minimum():
    # Measured 2026-12-06: a 4-second model alone on SMALL billed ~10x its query cost,
    # because every run resumed the warehouse and idled until auto-suspend.
    h = _history(**{"model.p.m": (24, 0.005, 1e9)})
    sizes = {"WH": "MEDIUM", "SOLO": "LARGE"}
    (e,) = estimate_all([_move("WH", "SOLO")], Estimator(h, warehouse_sizes=sizes))
    monthly = 24 * 30 * 0.005
    assert e.credits_point == pytest.approx(monthly * 0.5)  # midpoint of 1x..2x
    # 24 runs/day * 30 * 60 s at 8 credits/hour, minus what it costs today
    assert e.credits_high == pytest.approx(24 * 30 * 60 / 3600 * 8 - monthly)
    assert "resume" in e.basis and "auto-suspend" in e.basis


def _with_sessions(h, **warehouses):
    """name -> (sessions, up s, idle s, size, metered credits, metered up s)."""
    h.warehouses = {
        n: WarehouseUsage(n, s, up, idle, size, mc, mu)
        for n, (s, up, idle, size, mc, mu) in warehouses.items()
    }
    return h


def _seconds(h, uid, seconds):
    h.models[uid].seconds_per_run = seconds
    return h


def test_move_to_an_unused_warehouse_prices_whole_sessions_from_the_meter():
    # Measured 2026-12-06: every run on SMALL was one session, the query plus ~60 s idle,
    # and the meter billed 1.35x list per hour of it (a Gen2 warehouse).
    h = _seconds(_history(**{"model.p.m": (24, 0.005, 1e9)}), "model.p.m", 20.0)
    _with_sessions(h, SOLO=(10, 1000, 60.0, "LARGE", 3.0, 1000.0))  # 10.8 credits/hour
    sizes = {"WH": "MEDIUM", "SOLO": "LARGE"}
    (e,) = estimate_all([_move("WH", "SOLO")], Estimator(h, warehouse_sizes=sizes))
    monthly, runs, rate = 24 * 30 * 0.005, 24 * 30, 3.0 / (1000 / 3600)
    fast, slow = runs * 70 / 3600 * rate, runs * 80 / 3600 * rate  # 20 s / 2x speedup .. 20 s
    assert e.credits_point == pytest.approx((fast + slow) / 2 - monthly)
    assert e.credits_high == pytest.approx(slow - monthly)
    assert e.credits_low == pytest.approx(0.0)  # the query alone, perfectly sped up
    assert "60 s idle until auto-suspend (measured on SOLO)" in e.basis
    assert "metered on SOLO" in e.basis


def test_a_new_warehouse_borrows_the_accounts_idle_tail_and_meter_ratio():
    # The target has never run: its tail and rate come from the account's warehouses.
    h = _seconds(_history(**{"model.p.m": (24, 0.005, 1e9)}), "model.p.m", 4.0)
    _with_sessions(h, WH=(50, 9000, 50.0, "MEDIUM", 13.5, 9000.0))  # 5.4 = 4 x 1.35
    sizes = {"WH": "MEDIUM", "SOLO": "LARGE"}
    (e,) = estimate_all([_move("WH", "SOLO")], Estimator(h, warehouse_sizes=sizes))
    rate = 8 * 1.35
    slow = 24 * 30 * 60 / 3600 * rate  # 4 s + 50 s idle, billed the 60 s minimum
    assert e.credits_high == pytest.approx(slow - 24 * 30 * 0.005)
    assert "median of 1 warehouse(s) on this account" in e.basis
    assert "LARGE list x 1.35" in e.basis


def test_too_little_metered_time_says_nothing_about_the_rate():
    w = WarehouseUsage("W", 1, 100.0, 60.0, "SMALL", 0.1, 100.0)
    assert w.credits_per_hour() is None


def test_move_to_a_shared_warehouse_has_no_resume_cost():
    h = _history(**{"model.p.m": (24, 0.005, 1e9), "model.p.other": (24, 0.1, 1e9)})
    sizes = {"OLD": "SMALL", "WH": "LARGE"}
    (e,) = estimate_all([_move("OLD", "WH")], Estimator(h, warehouse_sizes=sizes))
    assert e.credits_high == pytest.approx(24 * 30 * 0.005 * 3)  # 4x credits/hour
    assert "resume" not in e.basis


def test_modified_model_without_history_is_sized_as_new_build():
    h = _history(**{"model.p.other": (24, 0.1, 1e9)})
    change = Change("modified", _model(raw="select 1"), _model(raw="select 2"), True)
    (e,) = estimate_all([change], Estimator(h, _Bytes(m_head=1e12)))
    assert e.sized and e.basis.startswith("No history")


def test_totals_skip_unsized():
    h = _history(**{"model.p.m": (24, 0.1, 1e9)})
    changes = [
        Change("removed", _model(), None),
        Change("added", None, _model(uid="model.p.n")),  # no EXPLAIN -> unsized
    ]
    tot = totals(estimate_all(changes, Estimator(h)))
    assert tot.sized == 1 and tot.unsized == 1
    assert tot.point == pytest.approx(-72)


def test_without_history_the_reason_is_history():
    change = Change("modified", _model(snowflake_warehouse="A"), _model(snowflake_warehouse="B"),
                    False, {"snowflake_warehouse": ("A", "B")})  # fmt: skip
    (e,) = estimate_all([change], Estimator(None))
    assert not e.sized and "no cost history" in e.basis


def test_model_missing_from_history_says_so():
    h = _history(**{"model.p.other": (24, 0.1, 1e9)})
    change = Change("modified", _model(raw="select 1"), _model(raw="select 2"), True)
    (e,) = estimate_all([change], Estimator(h))
    assert not e.sized and "no runs of this model" in e.basis


def test_pending_model_says_attribution_lag():
    h = _history()
    h.pending["model.p.m"] = 8
    change = Change("modified", _model(raw="select 1"), _model(raw="select 2"), True)
    (e,) = estimate_all([change], Estimator(h))
    assert not e.sized and "not attributed credits" in e.basis


def test_full_rebuild_uses_measured_full_builds():
    # Real account, 150M rows: first build 13.36 s; rebuild-every-run 13.47 s per run.
    h = _history(**{"model.p.m": (24, 0.10, 1e9)})
    h.models["model.p.m"].full_runs = 1
    h.models["model.p.m"].full_credits_per_run = 0.16
    base = _model(materialized="incremental", unique_key="id")
    head = _model(materialized="table")
    change = Change("modified", base, head, False, {"materialized": ("incremental", "table")})
    (e,) = estimate_all([change], Estimator(h, NullExplainer()))  # no EXPLAIN needed
    monthly = 24 * 30 * 0.10
    assert e.credits_point == pytest.approx(monthly * (1.6 - 1))
    assert e.confidence == "history" and "measured full builds" in e.basis


def test_full_rebuild_without_measurement_compares_explain_to_explain():
    h = _history(**{"model.p.m": (24, 0.10, 5e9)})  # history bytes must not be used
    base = _model(materialized="incremental", unique_key="id")
    head = _model(materialized="table")
    change = Change("modified", base, head, False, {"materialized": ("incremental", "table")})
    (e,) = estimate_all([change], Estimator(h, _Bytes(m_base=1e9, m_head=4e9)))
    monthly = 24 * 30 * 0.10
    assert (e.credits_low, e.credits_point, e.credits_high) == pytest.approx(
        (0, monthly * (2 - 1), monthly * (4 - 1))
    )


_FILTERED = (
    "select * from {{ ref('src') }}\n"
    "{% if is_incremental() %} where t > (select max(t) from {{ this }}) {% endif %}"
)


def _removed_filter():
    base = _model(materialized="incremental", raw=_FILTERED, deps=["model.p.src"])
    head = _model(materialized="incremental", raw="select * from {{ ref('src') }}",
                  deps=["model.p.src"])  # fmt: skip
    return Change("modified", base, head, True)


def test_removed_filter_ignores_full_builds_and_uses_explain():
    # A first build is CREATE TABLE AS; a whole-source MERGE billed 1.7x, 9.1x and 10.5x
    # what it predicted (benchmark, 15M/45M/150M rows, 2026-12-06).
    h = _history(**{"model.p.m": (24, 0.10, 1e9)})
    h.models["model.p.m"].full_runs = 1
    h.models["model.p.m"].full_credits_per_run = 0.16
    (e,) = estimate_all([_removed_filter()], Estimator(h, _Bytes(m_base=1e9, m_head=16e9)))
    monthly = 24 * 30 * 0.10
    assert (e.credits_low, e.credits_point, e.credits_high) == pytest.approx(
        (0, monthly * (4 - 1), monthly * (16 - 1))
    )
    assert e.confidence == "explain"
    assert "merges the whole source" in e.basis and "measured full builds" not in e.basis


def test_removed_filter_without_explain_is_not_sized_from_full_builds():
    h = _history(**{"model.p.m": (24, 0.10, 1e9)})
    h.models["model.p.m"].full_runs = 1
    h.models["model.p.m"].full_credits_per_run = 0.16
    (e,) = estimate_all([_removed_filter()], Estimator(h, NullExplainer()))
    assert not e.sized and "full builds do not show that cost" in e.basis


@pytest.mark.parametrize("kind", ["added", "modified"])
def test_new_dynamic_tables_are_not_sized_from_dbt_runs(kind):
    # Snowflake refreshes them outside dbt runs (dbt-tpcdi, 2026-12-06): a cost from the
    # dbt run history would be invented, and a new one has no refreshes yet.
    h = _history(**{"model.p.m": (24, 0.1, 1e9)})
    table = _model()
    dynamic = _model(materialized="dynamic_table", target_lag="10 minutes")
    base, head = {"added": (None, dynamic), "modified": (table, dynamic)}[kind]
    config = {"materialized": ("table", "dynamic_table")} if kind == "modified" else {}
    (e,) = estimate_all([Change(kind, base, head, False, config)], Estimator(h, _Bytes(m_head=1e9)))
    assert not e.sized and "target_lag 10 minutes" in e.basis


# One day of refreshes: 100 with new data (1 of them FULL or REINITIALIZE), 40 with none
# (NO_DATA: no warehouse, no credits; real account, 2026-12-07).
_DT_DAY = DynamicTableCost(
    name="DB.S.M", refreshes=140, no_data_refreshes=40, full_refreshes=1, credits=1.49,
    full_credits=0.5, window_days=1.0, warehouse="WH_XS", target_lag_sec=600,
)  # fmt: skip


def _dt(**config):
    config.setdefault("target_lag", "10 minutes")
    return replace(_model(materialized="dynamic_table", **config), relation_name="db.s.m")


def _dt_history():
    h = _history(**{"model.p.other": (24, 0.1, 1e9)})
    h.dynamic_tables = {"DB.S.M": _DT_DAY}
    return h


def test_dynamic_table_without_refresh_history_says_so():
    change = Change("removed", _dt(), None, False)
    (e,) = estimate_all([change], Estimator(_history(**{"model.p.o": (24, 0.1, 1e9)})))
    assert not e.sized and "no dynamic-table refreshes" in e.basis


def test_removed_dynamic_table_saves_its_measured_refreshes():
    # Matched by relation name: dbt renders db.s.m, Snowflake reports DB.S.M.
    (e,) = estimate_all([Change("removed", _dt(), None, False)], Estimator(_dt_history()))
    assert e.credits_point == pytest.approx(-1.49 * 30)
    assert e.confidence == "history" and "140 refreshes" in e.basis


def test_shorter_target_lag_scales_refreshes_with_new_data():
    change = Change(
        "modified", _dt(), _dt(target_lag="1 minute"), False,
        {"target_lag": ("10 minutes", "1 minute")},
    )  # fmt: skip
    (e,) = estimate_all([change], Estimator(_dt_history()))
    # 100 refreshes with data a day; a 1-minute lag allows 1440: up to 14.4x as many.
    ratio = 1440 / 100
    monthly = 1.49 * 30
    assert (e.credits_low, e.credits_high) == pytest.approx((0, monthly * (ratio - 1)))
    assert e.credits_point == pytest.approx(monthly * (ratio**0.5 - 1))


def test_downstream_target_lag_is_not_sized():
    change = Change(
        "modified", _dt(), _dt(target_lag="downstream"), False,
        {"target_lag": ("10 minutes", "downstream")},
    )  # fmt: skip
    (e,) = estimate_all([change], Estimator(_dt_history()))
    assert not e.sized and "downstream" in e.basis


def test_refresh_mode_full_uses_the_measured_full_refresh():
    change = Change(
        "modified", _dt(), _dt(refresh_mode="full"), False, {"refresh_mode": (None, "full")}
    )
    (e,) = estimate_all([change], Estimator(_dt_history()))
    # Full refresh 0.5 credits; incremental (1.49 - 0.5) / 99 = 0.01: 50x.
    f = 0.5 / ((1.49 - 0.5) / 99)
    assert e.credits_point == pytest.approx(1.49 * 30 * (f - 1))
    assert "refresh_mode FULL" in e.basis


def test_dynamic_table_to_view_saves_its_refreshes():
    change = Change(
        "modified", _dt(), _model(materialized="view"), False,
        {"materialized": ("dynamic_table", "view")},
    )  # fmt: skip
    (e,) = estimate_all([change], Estimator(_dt_history()))
    assert e.credits_point == pytest.approx(-1.49 * 30)


def test_dynamic_table_sql_change_is_not_sized():
    change = Change("modified", _dt(), replace(_dt(), raw_code="select 2"), True)
    (e,) = estimate_all([change], Estimator(_dt_history()))
    assert not e.sized and "incremental refresh" in e.basis


# --- measured CI builds ------------------------------------------------------------------

INC_SQL = "select 1 {% if is_incremental() %} where d > (select max(d) from {{ this }}) {% endif %}"


def _cost(uid, credits, seconds, full_runs=0, full=None, warehouse="WH", size="XSMALL", runs=30):
    """30 runs in 30 days (1/day). full = (credits, seconds) per full build."""
    return ModelCost(
        uid, runs, runs / 30, credits, 1e9, warehouse, size, seconds,
        full_runs, full[0] if full else None, full[1] if full else None,
    )  # fmt: skip


def _ci_history(*costs):
    return History(window_days=30, models={c.unique_id: c for c in costs})


def _build(seconds, full=True, size="XSMALL", uid="model.p.m", source="query history"):
    return {uid: CiBuild(uid, seconds, source, "CI_WH", size, full)}


def test_measured_sql_change_uses_the_models_own_rate():
    # A table model: 30 full builds, 10 s and 0.004 credits each (1.44 credits/hour).
    h = _ci_history(_cost("model.p.m", 0.004, 10.0, full_runs=30))
    change = Change("modified", _model(), _model(raw="select 2"), True)
    (e,) = estimate_all([change], Estimator(h, ci=_build(15.0)))
    # 15 s at the same rate = 0.006 a run, +0.002 x 30 runs a month, +/- 50% of the new cost.
    assert e.confidence == "measured"
    assert e.credits_point == pytest.approx(0.06)
    assert e.credits_low == pytest.approx(0.006 * 30 * 0.5 - 0.12)
    assert e.credits_high == pytest.approx(0.006 * 30 * 1.5 - 0.12)
    assert "own full builds" in e.basis and "15 s on XSMALL" in e.basis


def test_measured_incremental_to_table_uses_the_full_build_rate():
    # Incremental runs bill half the credits per second of full builds on this warehouse
    # (measured at 1.5B rows): the model's own incremental rate would halve the forecast.
    h = _ci_history(
        _cost("model.p.m", 0.004, 30.0),  # incremental: 0.48 credits/hour
        _cost("model.p.t", 0.003, 10.0, full_runs=30),  # a table: 1.08 credits/hour
    )
    change = Change(
        "modified", _model(materialized="incremental", raw=INC_SQL), _model(), True,
        {"materialized": ("incremental", "table")},
    )  # fmt: skip
    (e,) = estimate_all([change], Estimator(h, ci=_build(120.0)))
    assert e.credits_point == pytest.approx((120 * 0.003 / 10 - 0.004) * 30)
    assert "full builds on WH, 1 model" in e.basis


def test_a_full_ci_build_does_not_price_incremental_runs():
    # CI built the incremental model from scratch; production runs it incrementally.
    h = _ci_history(_cost("model.p.m", 0.004, 30.0))
    inc = _model(materialized="incremental", raw=INC_SQL)
    change = Change("modified", inc, replace(inc, raw_code=INC_SQL + " -- more"), True)
    (e,) = estimate_all([change], Estimator(h, ci=_build(500.0, full=True)))
    assert e.confidence != "measured" and not e.sized  # no EXPLAIN here
    # An incremental CI run (dbt clone, then build) is the same kind of run.
    (e,) = estimate_all([change], Estimator(h, ci=_build(60.0, full=False)))
    assert e.confidence == "measured"
    assert e.credits_point == pytest.approx(0.004 * 30)  # twice the seconds, own rate


def test_measured_new_model_uses_the_warehouse_rate_and_parent_frequency():
    h = _ci_history(_cost("model.p.parent", 0.003, 10.0, full_runs=30))
    change = Change("added", None, _model(deps=["model.p.parent"]))
    (e,) = estimate_all([change], Estimator(h, ci=_build(20.0)))
    assert e.confidence == "measured" and e.baseline_credits is None
    assert e.credits_point == pytest.approx(20 * 0.0003 * 30)
    assert "most frequent parent" in e.basis


def test_measured_new_incremental_model_is_an_upper_bound():
    h = _ci_history(_cost("model.p.parent", 0.003, 10.0, full_runs=30))
    new = _model(materialized="incremental", raw=INC_SQL, deps=["model.p.parent"])
    (e,) = estimate_all([Change("added", None, new)], Estimator(h, ci=_build(20.0)))
    full = 20 * 0.0003 * 30
    assert e.credits_point == pytest.approx(full * 0.25)
    assert e.credits_high == pytest.approx(full * 1.5)
    assert "first (full) build" in e.basis


def test_measured_on_a_smaller_ci_warehouse_gives_a_range():
    h = _ci_history(_cost("model.p.m", 0.008, 10.0, full_runs=30, size="SMALL"))
    change = Change("modified", _model(), _model(raw="select 2"), True)
    (e,) = estimate_all([change], Estimator(h, ci=_build(40.0, size="XSMALL")))
    # On SMALL it takes between 20 s (2x faster) and 40 s: 0.016 to 0.032 a run.
    assert e.credits_low == pytest.approx(0.016 * 30 * 0.5 - 0.24)
    assert e.credits_high == pytest.approx(0.032 * 30 * 1.5 - 0.24)
    assert "production runs it on SMALL" in e.basis


def test_dbt_timing_without_query_history_is_used_for_tables():
    h = _ci_history(_cost("model.p.m", 0.004, 10.0, full_runs=30))
    change = Change("modified", _model(), _model(raw="select 2"), True)
    ci = {"model.p.m": CiBuild("model.p.m", 15.0, "run results")}
    (e,) = estimate_all([change], Estimator(h, ci=ci))
    assert e.confidence == "measured" and "run results" in e.basis
    assert "taken to be the size production uses" in e.basis


def test_a_move_to_an_unused_warehouse_keeps_the_session_sizing():
    h = _ci_history(_cost("model.p.m", 0.004, 10.0, full_runs=30))
    change = Change(
        "modified", _model(snowflake_warehouse="WH"), _model(snowflake_warehouse="LONELY_WH"),
        False, {"snowflake_warehouse": ("WH", "LONELY_WH")},
    )  # fmt: skip
    sizes = {"WH": "XSMALL", "LONELY_WH": "SMALL"}
    (e,) = estimate_all([change], Estimator(h, None, sizes, ci=_build(6.0, size="SMALL")))
    assert e.confidence != "measured" and "runs no other model" in e.basis


def test_an_incremental_strategy_change_alone_is_not_sized():
    h = _ci_history(_cost("model.p.m", 0.004, 30.0))
    inc = _model(materialized="incremental", raw=INC_SQL)
    head = replace(inc, config={**inc.config, "incremental_strategy": "delete+insert"})
    strategy = {"incremental_strategy": (None, "delete+insert")}
    change = Change("modified", inc, head, False, strategy)
    (e,) = estimate_all([change], Estimator(h))
    assert not e.sized and "incremental_strategy changed" in e.basis
    # Next to a sized change, the basis says what is left out.
    change.config_changes["snowflake_warehouse"] = ("WH", "WH2")
    sizes = {"WH": "XSMALL", "WH2": "SMALL"}
    (e,) = estimate_all([change], Estimator(h, None, sizes))
    assert e.sized and "incremental_strategy also changed" in e.basis


def test_unique_key_follows_a_materialization_change():
    h = _ci_history(_cost("model.p.m", 0.004, 10.0, full_runs=30))
    change = Change(
        "modified", _model(), _model(materialized="view"), False,
        {"materialized": ("table", "view"), "unique_key": (None, "id")},
    )  # fmt: skip
    (e,) = estimate_all([change], Estimator(h))
    assert e.sized


# --- plan shape (EXPLAIN beyond bytes) ---------------------------------------------------


class _Plans:
    """An explainer that returns whole plans, as EXPLAIN on Snowflake does."""

    def __init__(self, base: Plan, head: Plan):
        self.plans = {"base": base, "head": head}

    def bytes_for(self, model, side):
        return self.plans[side].bytes

    def plan_for(self, model, side):
        return self.plans[side]


def _table_history():
    return _history(**{"model.p.m": (1, 0.1, 1e9)})  # 3 credits/month


def test_sql_change_is_weighted_by_the_columns_read():
    base = Plan(8_000, {"DB.S.T": (8_000.0, 16_000.0)}, {"TableScan": 1, "Aggregate": 1})
    head = Plan(8_000, {"DB.S.T": (8_000.0, 32_000.0)}, {"TableScan": 1, "Aggregate": 1})
    change = Change("modified", _model(), _model(raw="select 2"), True)
    (e,) = estimate_all([change], Estimator(_table_history(), _Plans(base, head)))
    # Same bytes, twice the columns: between 1x and 2x. Point 1.41x; range 0.5x to 3x.
    assert e.credits_point == pytest.approx(3 * (2**0.5 - 1))
    assert (e.credits_low, e.credits_high) == pytest.approx((3 * (0.5 - 1), 3 * (3 - 1)))
    assert "weighted by the columns it reads, 2.00x: priced between the two, 1.41x" in e.basis


def test_a_gained_join_widens_the_range():
    base = Plan(8_000, {"DB.S.T": (8_000.0, 16_000.0)}, {"TableScan": 1})
    head = Plan(
        8_800,
        {"DB.S.T": (8_000.0, 16_000.0), "DB.S.C": (800.0, 1_600.0)},
        {"TableScan": 2, "InnerJoin": 1, "JoinFilter": 1},
    )
    change = Change("modified", _model(), _model(raw="select 2"), True)
    (e,) = estimate_all([change], Estimator(_table_history(), _Plans(base, head)))
    # 1.1x the bytes; the join's work is not in them: 0.55x to 2.2x.
    assert e.credits_point == pytest.approx(3 * 0.1)
    assert (e.credits_low, e.credits_high) == pytest.approx((3 * (0.55 - 1), 3 * (2.2 - 1)))
    assert "gains InnerJoin x1" in e.basis
    # Two joins over the same bytes billed 2.5x, past the top of that range: a floor.
    assert e.floor and "a lower bound" in e.basis and "--ci-run-results" in e.basis


def test_a_gained_count_of_distinct_values_makes_the_forecast_a_lower_bound():
    base = Plan(8_000, {"DB.S.T": (8_000.0, 16_000.0)}, {"TableScan": 1, "Aggregate": 1})
    head = Plan(
        8_000, {"DB.S.T": (8_000.0, 16_000.0)}, {"TableScan": 1, "Aggregate": 1}, distinct=2
    )
    change = Change("modified", _model(), _model(raw="select 2"), True)
    (e,) = estimate_all([change], Estimator(_table_history(), _Plans(base, head)))
    assert e.credits_point == pytest.approx(0.0)  # bytes say: no change
    assert e.floor and "gains distinct aggregate x2" in e.basis
    assert totals([e]).floors == 1


def test_same_plan_shape_keeps_the_plain_bytes_ratio():
    base = Plan(8_000, {"DB.S.T": (8_000.0, 16_000.0)}, {"TableScan": 1})
    head = Plan(12_000, {"DB.S.T": (12_000.0, 24_000.0)}, {"TableScan": 1})
    change = Change("modified", _model(), _model(raw="select 2"), True)
    (e,) = estimate_all([change], Estimator(_table_history(), _Plans(base, head)))
    assert e.credits_point == pytest.approx(3 * 0.5)
    assert "weighted" not in e.basis and "gains" not in e.basis
    assert not e.floor and totals([e]).floors == 0


def test_numbers_in_a_basis_never_use_exponents():
    from snowgate.estimate import _num

    assert [_num(v) for v in (0, 0.5, 1.19, 24, 99.6, 240, 1920.4, 0.0004)] == [
        "0", "0.5", "1.2", "24", "100", "240", "1,920", "0.0004",
    ]  # fmt: skip


def test_table_to_incremental_saves_at_most_the_bytes_ratio():
    # An incremental run reads 4% of the bytes, but also updates the existing table: the
    # cost left is between 4% and all of it, not 4% +/- 50%.
    h = _history(**{"model.p.m": (1, 0.1, 1e9)})  # 3 credits/month
    change = Change(
        "modified", _model(), _model(materialized="incremental", raw=INC_SQL), True,
        {"materialized": ("table", "incremental")},
    )  # fmt: skip
    (e,) = estimate_all([change], Estimator(h, _Bytes(m_base=1000, m_head=40)))
    assert (e.credits_low, e.credits_high) == pytest.approx((3 * (0.04 - 1), 0.0))
    assert e.credits_point == pytest.approx(3 * (0.2 - 1))
    assert "table -> incremental" in e.basis and "lower bound" in e.basis
    # No filter in effect (the incremental run reads as much): the plain comparison.
    (e,) = estimate_all([change], Estimator(h, _Bytes(m_base=1000, m_head=1000)))
    assert e.credits_point == pytest.approx(0.0) and "table -> incremental" not in e.basis


def _shared_build(seconds, shared, source="query history"):
    uid = "model.p.m"
    return {uid: CiBuild(uid, seconds, source, "CI_WH", "XSMALL", True, shared_seconds=shared)}


def test_measured_compares_warehouse_seconds_when_both_sides_have_them():
    # Production: 10 s of execution a run, but sharing the warehouse with two other
    # queries, so 4 warehouse seconds; 0.004 credits a run.
    cost = _cost("model.p.m", 0.004, 10.0, full_runs=30)
    cost.shared_seconds_per_run = cost.full_shared_seconds_per_run = 4.0
    change = Change("modified", _model(), _model(raw="select 2"), True)
    # CI built the unchanged work alone: 4 s, all of it its own.
    (e,) = estimate_all([change], Estimator(_ci_history(cost), ci=_shared_build(4.0, 4.0)))
    assert e.confidence == "measured"
    assert e.credits_point == pytest.approx(0.0)  # same work, same cost
    assert "credits per hour of warehouse time" in e.basis
    assert "allowing for" not in e.basis and "reads low" not in e.basis
    # In execution seconds the same build would have looked 60% cheaper.
    (raw,) = estimate_all([change], Estimator(_ci_history(cost), ci=_build(4.0)))
    assert raw.credits_point == pytest.approx(-0.072)


def test_measured_says_when_the_ci_build_shared_its_warehouse():
    cost = _cost("model.p.m", 0.004, 10.0, full_runs=30)
    cost.shared_seconds_per_run = cost.full_shared_seconds_per_run = 4.0
    change = Change("modified", _model(), _model(raw="select 2"), True)
    (e,) = estimate_all([change], Estimator(_ci_history(cost), ci=_shared_build(20.0, 8.0)))
    assert e.credits_point == pytest.approx(0.12)  # 8 warehouse seconds against 4
    assert "ran 20 s, 8 s after allowing for the queries running at once, on XSMALL" in e.basis


def test_measured_falls_back_to_execution_seconds_and_says_so():
    # A history from before the column (or a CSV export): no warehouse seconds.
    cost = _cost("model.p.m", 0.004, 10.0, full_runs=30)
    change = Change("modified", _model(), _model(raw="select 2"), True)
    (e,) = estimate_all([change], Estimator(_ci_history(cost), ci=_shared_build(15.0, 6.0)))
    assert e.credits_point == pytest.approx(0.06)  # 15 s against 10 s
    assert "credits per hour of execution" in e.basis
    assert "reads low when production runs more queries at once" in e.basis


# --- unchanged models downstream of a change ---------------------------------------------

UP, DOWN, FAR = "model.p.up", "model.p.down", "model.p.far"


def _downstream_case(ci_shared, prod_shared=10.0, ci_seconds=None, **build):
    """`up` changes; `down` reads it and is unchanged; `far` is unchanged and unrelated."""
    models = {
        UP: _model(UP),
        DOWN: _model(DOWN, deps=(UP, "source.p.raw.t")),
        FAR: _model(FAR),
    }
    head = dict(models, **{UP: _model(UP, raw="select 2")})
    costs = []
    for uid in models:
        cost = _cost(uid, 0.01, 25.0, full_runs=30)
        cost.shared_seconds_per_run = cost.full_shared_seconds_per_run = prod_shared
        costs.append(cost)
    fields = {"warehouse_size": "XSMALL", "full_build": True, "shared_seconds": ci_shared}
    fields.update(build)
    source = fields.pop("source", "query history")
    ci = {
        uid: CiBuild(uid, ci_seconds or ci_shared, source, "CI_WH", **fields) for uid in (DOWN, FAR)
    }
    changes = [Change("modified", models[UP], head[UP], True)]
    return Estimator(_ci_history(*costs), ci=ci).downstream(models, head, changes)


def test_downstream_model_that_got_slower_is_priced_at_its_own_rate():
    estimates, notes = _downstream_case(40.0, ci_seconds=60.0)
    (e,) = estimates  # `far` reads nothing that changed
    assert (e.unique_id, e.kind, e.confidence) == (DOWN, "downstream", "measured")
    assert e.summary == "Unchanged; reads `up`"
    # 4x the warehouse seconds at 0.01 credits a run, 1 run a day: 0.3 -> 1.2 a month.
    assert e.baseline_credits == pytest.approx(0.3)
    assert e.credits_point == pytest.approx(0.9)
    assert e.credits_low == pytest.approx(0.6 - 0.3)
    assert e.credits_high == pytest.approx(1.8 - 0.3)
    assert "ran 60 s, 40 s after allowing for" in e.basis and "against 10 s a run" in e.basis
    assert "4x" in e.basis and notes == []


def test_downstream_model_that_got_faster_is_a_saving():
    (e,), _ = _downstream_case(2.0)
    assert e.credits_point == pytest.approx(0.3 * 0.2 - 0.3)
    assert e.credits_high < 0


@pytest.mark.parametrize("ci_shared", [5.5, 10.0, 19.0])
def test_downstream_model_within_the_noise_is_counted_but_not_priced(ci_shared):
    estimates, notes = _downstream_case(ci_shared)
    assert estimates == []
    assert notes == [
        "1 unchanged model downstream of the changes ran within 2x of production in the "
        "CI build (or under 5 s): not counted as a change."
    ]


def test_downstream_small_models_are_not_priced_however_large_the_ratio():
    estimates, notes = _downstream_case(4.0, prod_shared=1.0)
    assert estimates == [] and len(notes) == 1


@pytest.mark.parametrize(
    "build",
    [
        {"source": "run results"},  # dbt's wall clock is not Snowflake's execution time
        {"full_build": False},
        {"full_build": None},
        {"warehouse_size": "MEDIUM"},  # production ran it on XSMALL
        {"shared_seconds": None},
    ],
)
def test_downstream_needs_a_like_for_like_build(build):
    assert _downstream_case(40.0, ci_seconds=40.0, **build) == ([], [])


def test_downstream_needs_warehouse_seconds_and_full_builds_in_the_history():
    assert _downstream_case(40.0, prod_shared=None) == ([], [])
    models = {UP: _model(UP), DOWN: _model(DOWN, materialized="incremental", deps=(UP,))}
    head = dict(models, **{UP: _model(UP, raw="select 2")})
    cost = _cost(DOWN, 0.01, 25.0)
    cost.shared_seconds_per_run = 10.0
    ci = {DOWN: CiBuild(DOWN, 40.0, "query history", "CI_WH", "XSMALL", True, 40.0)}
    changes = [Change("modified", models[UP], head[UP], True)]
    assert Estimator(_ci_history(cost), ci=ci).downstream(models, head, changes) == ([], [])


def test_downstream_follows_the_graph_through_unbuilt_models():
    mid = "model.p.mid"
    models = {
        UP: _model(UP),
        mid: _model(mid, materialized="view", deps=(UP,)),
        DOWN: _model(DOWN, deps=(mid,)),
    }
    new = "model.p.new"
    head = dict(models, **{UP: _model(UP, raw="select 2"), new: _model(new)})
    head[DOWN] = _model(DOWN, deps=(mid,))
    cost = _cost(DOWN, 0.01, 25.0, full_runs=30)
    cost.shared_seconds_per_run = cost.full_shared_seconds_per_run = 10.0
    ci = {DOWN: CiBuild(DOWN, 30.0, "query history", "CI_WH", "XSMALL", True, 30.0)}
    changes = [
        Change("modified", models[UP], head[UP], True),
        Change("added", None, head[new], sql_changed=True),
    ]
    (e,), _ = Estimator(_ci_history(cost), ci=ci).downstream(models, head, changes)
    assert e.summary == "Unchanged; reads `up`"


def test_changed_models_are_never_priced_twice():
    models = {UP: _model(UP), DOWN: _model(DOWN, deps=(UP,))}
    head = {UP: _model(UP, raw="select 2"), DOWN: _model(DOWN, raw="select 3", deps=(UP,))}
    cost = _cost(DOWN, 0.01, 25.0, full_runs=30)
    cost.shared_seconds_per_run = cost.full_shared_seconds_per_run = 10.0
    ci = {DOWN: CiBuild(DOWN, 40.0, "query history", "CI_WH", "XSMALL", True, 40.0)}
    changes = [
        Change("modified", models[UP], head[UP], True),
        Change("modified", models[DOWN], head[DOWN], True),
    ]
    assert Estimator(_ci_history(cost), ci=ci).downstream(models, head, changes) == ([], [])


# --- a CI build that read a leftover table ------------------------------------------------
# Found on the test account (2026-12-09): a table left in the CI schema by an earlier build,
# ten times the size of production's, made the model reading it forecast at 4x its cost.


def test_measured_basis_names_a_leftover_table_the_build_read():
    h = _ci_history(_cost("model.p.m", 0.004, 10.0, full_runs=30))
    change = Change("modified", _model(), _model(raw="select 2"), True)
    clean = _build(15.0)
    (e,) = estimate_all([change], Estimator(h, ci=clean))
    assert "assumes CI read the same data production does" in e.basis

    stale = _build(15.0)
    stale["model.p.m"].leftovers = ["CI.DIM_CUSTOMER"]
    (e,) = estimate_all([change], Estimator(h, ci=stale))
    assert "its CI build read `CI.DIM_CUSTOMER` in the build's own schema" in e.basis
    assert "`--favor-state`" in e.basis and "assumes CI read" not in e.basis
    assert e.confidence == "measured"  # still priced: the reviewer decides what it was


def test_downstream_basis_names_a_leftover_table_the_build_read():
    (e,), _ = _downstream_case(40.0, leftovers=["CI.A", "CI.B", "CI.C", "CI.D"])
    assert "Its CI build read `CI.A`, `CI.B`, `CI.C` and 1 more in the build's" in e.basis
    assert "Assumes CI read" not in e.basis
    (e,), _ = _downstream_case(40.0)
    assert "Assumes CI read the same data production does." in e.basis
