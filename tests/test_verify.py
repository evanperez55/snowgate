from __future__ import annotations

import json
from dataclasses import replace

import pytest

from snowgate import cli
from snowgate.history import History, ModelCost, load_history
from snowgate.verify import compare, render_markdown

from .test_report_and_cli import _args


def _cost(uid: str, credits_per_run: float, runs_per_day: float = 1.0) -> ModelCost:
    return ModelCost(
        unique_id=uid,
        runs=7,
        runs_per_day=runs_per_day,
        credits_per_run=credits_per_run,
        bytes_per_run=None,
        warehouse="WH",
        warehouse_size="MEDIUM",
    )


def _history(*costs: ModelCost) -> History:
    return History(window_days=7, models={c.unique_id: c for c in costs})


def _forecast(uid, kind="modified", point=30.0, low=15.0, high=60.0, sized=True):
    return {
        "credit_price": 3.0,
        "estimates": [
            {
                "unique_id": uid,
                "name": uid.rsplit(".", 1)[-1],
                "kind": kind,
                "summary": "s",
                "sized": sized,
                "credits_month": {"point": point, "low": low, "high": high} if sized else None,
            }
        ],
    }


# Before: 1 credit/run, 1 run/day = 30 credits/month.
@pytest.mark.parametrize(
    "after_per_run, status",
    [(2.0, "inside"), (1.5, "inside"), (1.2, "below"), (4.0, "above")],
)
def test_measured_change_against_the_forecast_range(after_per_run, status):
    uid = "model.p.m"
    (v,) = compare(_forecast(uid), _history(_cost(uid, 1.0)), _history(_cost(uid, after_per_run)))
    assert v.status == status
    assert v.actual == pytest.approx(30 * after_per_run - 30)


def test_added_model_costs_nothing_before_and_removed_nothing_after():
    uid = "model.p.new"
    (v,) = compare(_forecast(uid, "added", 30, 6, 150), _history(), _history(_cost(uid, 1.0)))
    assert v.before_month == 0 and v.status == "inside"
    # Removed: nothing after, in a week in which another model was measured.
    after = _history(_cost("model.p.other", 1.0))
    (v,) = compare(_forecast(uid, "removed", -30, -30, -30), _history(_cost(uid, 1.0)), after)
    assert v.after_month == 0 and v.status == "inside"


def test_missing_measurements_are_no_data_never_zero():
    uid = "model.p.m"
    (v,) = compare(_forecast(uid), _history(_cost(uid, 1.0)), _history())
    assert v.status == "no data" and v.actual is None


def test_unsized_forecasts_are_reported_not_judged():
    uid = "model.p.m"
    (v,) = compare(
        _forecast(uid, sized=False), _history(_cost(uid, 1.0)), _history(_cost(uid, 9.0))
    )
    assert v.status == "not sized"
    md = render_markdown([v], 3.0, "2026-12-01 14:00 UTC", _history(), _history())
    assert "No forecast could be checked yet" in md and "not sized" in md


def test_frequency_changes_count_too():
    # Same cost per run, twice as many runs: +30 credits/month, inside [15, 60].
    uid = "model.p.m"
    (v,) = compare(
        _forecast(uid), _history(_cost(uid, 1.0)), _history(_cost(uid, 1.0, runs_per_day=2))
    )
    assert v.status == "inside" and v.actual == pytest.approx(30)


def test_check_saves_a_forecast_that_verify_reads(demo_paths, tmp_path):
    forecast = tmp_path / "forecast.json"
    code = cli.main(
        _args(demo_paths, "--output", str(tmp_path / "c.md"), "--json-output", str(forecast))
    )
    assert code in (0, 1)
    assert (tmp_path / "c.md").read_text(encoding="utf-8").startswith("<!-- snowgate:report")
    data = json.loads(forecast.read_text(encoding="utf-8"))
    assert data["estimates"]

    # After the merge: every model in the demo costs exactly what was forecast.
    before = load_history(demo_paths["history"])
    after_models = dict(before.models)
    for e in data["estimates"]:
        b = before.models.get(e["unique_id"])
        if not e["sized"] or b is None or e["kind"] != "modified":
            continue
        target = b.monthly_credits() + e["credits_month"]["point"]
        after_models[e["unique_id"]] = replace(b, credits_per_run=target / (b.runs_per_day * 30))
    after = History(window_days=before.window_days, models=after_models)
    after_path = tmp_path / "after.json"
    after_path.write_text(after.to_json(), encoding="utf-8")

    out = tmp_path / "verify.md"
    code = cli.main(
        [
            "verify",
            "--forecast",
            str(forecast),
            "--merged-at",
            "2026-12-01 14:00:00 +0000",
            "--before",
            str(demo_paths["history"]),
            "--after",
            str(after_path),
            "--output",
            str(out),
        ]
    )
    assert code == 0
    md = out.read_text(encoding="utf-8")
    assert "snowgate verify" in md and "fct_orders" in md and "✅ inside" in md


def test_verify_needs_a_source_of_measurements(demo_paths, tmp_path, capsys):
    forecast = tmp_path / "f.json"
    cli.main(_args(demo_paths, "--format", "json", "--output", str(forecast)))
    merged = ["--merged-at", "2026-12-01 14:00:00 +0000"]
    code = cli.main(["verify", "--forecast", str(forecast), *merged])
    assert code == cli.EXIT_USAGE
    assert "--before and --after" in capsys.readouterr().err


def test_bad_merge_time_is_a_usage_error_not_a_crash(demo_paths, tmp_path, capsys):
    forecast = tmp_path / "f.json"
    cli.main(_args(demo_paths, "--format", "json", "--output", str(forecast)))
    code = cli.main(["verify", "--forecast", str(forecast), "--merged-at", "yesterday"])
    assert code == cli.EXIT_USAGE
    assert "--merged-at" in capsys.readouterr().err


def test_verify_rejects_a_markdown_report(demo_paths, tmp_path):
    md = tmp_path / "r.md"
    cli.main(_args(demo_paths, "--output", str(md)))
    md_as_json = tmp_path / "r.json"
    md_as_json.write_text(json.dumps({"not": "a report"}), encoding="utf-8")
    code = cli.main(
        ["verify", "--forecast", str(md_as_json), "--merged-at", "2026-12-01", "--before", "x"]
    )
    assert code == cli.EXIT_USAGE


@pytest.mark.parametrize(
    "days, text",
    [
        (7, "7 days"),
        (1.5, "1.5 days"),
        (0.25, "6 hours"),
        (0.0049, "7 minutes"),
        # Singular: a real comment read "7 days before and 1 hours after the merge".
        (1, "1 day"),
        (1 / 24, "1 hour"),
        (0.0001, "1 minute"),
    ],
)
def test_window_lengths_read_naturally(days, text):
    from snowgate.verify import _span

    assert _span(days) == text
