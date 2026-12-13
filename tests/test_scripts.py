from __future__ import annotations

import argparse
import importlib.util
import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


replay_history = _load("replay_history")
validate = _load("validate")


def _est(summary="SQL changed", sized=True, baseline=None, **month):
    return {
        "summary": summary,
        "sized": sized,
        "baseline_credits_month": baseline,
        "credits_month": month or None,
    }


def test_score_scales_a_measured_baseline():
    r = validate.score(_est(baseline=30.0, point=30.0, low=0.0, high=60.0), 0.01, 0.015, 10)
    assert r["pred"] == pytest.approx({"point": 0.02, "low": 0.01, "high": 0.03})
    assert r["ratio"] == pytest.approx(0.75) and r["inside"] is True


def test_score_spreads_a_new_build_over_the_runs_per_day():
    r = validate.score(_est("New model", point=3.0, low=0.6, high=15.0), None, 0.02, 10)
    assert r["pred"]["point"] == pytest.approx(0.01)  # 3 credits / (10 runs x 30 days)
    assert r["ratio"] == pytest.approx(2.0) and r["inside"] is True


def test_score_counts_a_model_turned_view_as_no_build():
    est = _est("table -> view", baseline=30.0, point=-30.0, low=-30.0, high=0.0)
    r = validate.score(est, 0.01, None, 10)
    assert r["actual"] == 0.0 and r["inside"] is True and r["ratio"] is None


def test_score_holds_a_lower_bound_only_to_its_bottom():
    est = {**_est(baseline=30.0, point=30.0, low=0.0, high=60.0), "lower_bound": True}
    r = validate.score(est, 0.01, 0.2, 10)  # ten times the forecast: "or more" said so
    assert r["floor"] and r["inside"] is True and r["ratio"] == pytest.approx(10.0)
    assert validate.score(est, 0.01, 0.005, 10)["inside"] is False  # below the bottom
    plain = validate.score(_est(baseline=30.0, point=30.0, low=0.0, high=60.0), 0.01, 0.2, 10)
    assert not plain["floor"] and plain["inside"] is False


def test_score_leaves_an_unsized_estimate_unscored():
    r = validate.score(_est(sized=False), 0.01, 0.02, 10)
    assert r["pred"] is None and r["inside"] is None and r["ratio"] is None


# One state file holds one measurement. Re-running `base` used to keep the old PR window
# and prediction time, so a report could mix two measurements (found 2026-12-06).
_WINDOW = {"since": "2026-12-06 18:24:12 +0000", "until": "2026-12-06 18:25:45 +0000"}


class _Reached(Exception):
    """Raised by a stub once a step got past its guards."""


def _state(monkeypatch, tmp_path, state: dict | None) -> Path:
    path = tmp_path / "state.json"
    if state is not None:
        path.write_text(json.dumps(state), encoding="utf-8")
    monkeypatch.setattr(validate, "STATE", path)
    return path


def _args(**kw) -> argparse.Namespace:
    defaults = {"runs": 1, "overwrite": False, "force": False, "credits": "billed", "only": None}
    return argparse.Namespace(**{**defaults, "in_sample": False, "downstream": False, **kw})


def test_label_gives_a_repeat_measurement_its_own_files():
    try:
        validate.configure(3, "benchmark", "rerun")
        assert validate.STATE.name == "state-x3-rerun.json"
        assert validate.WORK.name == "work-x3-rerun"
        assert validate.RESULTS.name == "benchmark-results-x3-rerun.md"
        with pytest.raises(SystemExit):
            validate.configure(3, "benchmark", "../escape")
    finally:
        validate.configure(1)


def test_another_warehouse_gets_its_own_schemas_state_and_size(monkeypatch):
    # A MEDIUM measurement must not write over the XSMALL one, and snowgate must be told
    # the new warehouse's size.
    monkeypatch.delenv("SNOWGATE_BENCH_WAREHOUSE", raising=False)
    monkeypatch.delenv("SNOWGATE_BENCH_TAG", raising=False)
    try:
        validate.configure(1, "benchmark2", "a", "snowgate_val_m=medium")
        assert validate.STATE.name == "state-medium-a.json"
        assert validate.WORK.name == "work-medium-a"
        assert validate.RESULTS.name == "benchmark2-results-medium-a.md"
        assert validate.OVERLAY.parts[-2:] == ("prs", "a")
        assert validate.os.environ["SNOWGATE_BENCH_WAREHOUSE"] == "SNOWGATE_VAL_M"
        assert validate.os.environ["SNOWGATE_BENCH_TAG"] == "_MEDIUM"
        assert validate.SIZES[-2:] == ["--warehouse-size", "SNOWGATE_VAL_M=MEDIUM"]
        for bad in ("SNOWGATE_VAL_M", "SNOWGATE_VAL_M=HUGE", "a b=MEDIUM"):
            with pytest.raises(SystemExit):
                validate.configure(1, "benchmark2", "a", bad)
        with pytest.raises(SystemExit):
            validate.configure(1, "benchmark", None, "SNOWGATE_VAL_M=MEDIUM")
    finally:
        validate.configure(1)
    # Back to the default: nothing of the other warehouse is left behind.
    assert "SNOWGATE_BENCH_WAREHOUSE" not in validate.os.environ
    assert validate.SIZES == validate.BASE_SIZES and validate.WAREHOUSE is None
    profiles = (validate.ROOT / "examples" / "benchmark2" / "profiles.yml").read_text(
        encoding="utf-8"
    )
    assert profiles.count("env_var('SNOWGATE_BENCH_WAREHOUSE', 'SNOWGATE_VAL_XS')") == 3
    assert profiles.count("BENCH2{{ env_var('SNOWGATE_BENCH_TAG', '') }}_") == 3


def test_base_refuses_to_start_over_a_finished_measurement(monkeypatch, tmp_path):
    _state(monkeypatch, tmp_path, {"base": _WINDOW, "pr": _WINDOW})
    monkeypatch.setattr(validate, "ensure_source", lambda: pytest.fail("touched Snowflake"))
    with pytest.raises(SystemExit, match="--label NAME"):
        validate.cmd_base(_args())


def test_base_overwrite_drops_the_old_pr_window_and_predictions(monkeypatch, tmp_path):
    path = _state(
        monkeypatch,
        tmp_path,
        {"base": _WINDOW, "pr": _WINDOW, "predicted_at": {"billed": "x"}, "reported_at": "y"},
    )
    monkeypatch.setattr(validate, "ensure_source", lambda: None)
    monkeypatch.setattr(validate, "dbt", lambda *a: None)
    monkeypatch.setattr(validate, "settle", lambda: None)
    validate.cmd_base(_args(overwrite=True))
    assert set(json.loads(path.read_text(encoding="utf-8"))) == {"base"}


def test_phases_settle_so_the_meter_reads_each_alone(monkeypatch, tmp_path):
    # Back-to-back phases shared one warehouse session (15M and 45M, 2026-12-06), so the
    # meter could not tell the PR phase from the base phase.
    path = _state(monkeypatch, tmp_path, None)
    calls: list[str] = []
    monkeypatch.setattr(validate, "ensure_source", lambda: None)
    monkeypatch.setattr(validate, "dbt", lambda *a: calls.append(a[-1]))
    monkeypatch.setattr(validate, "settle", lambda: calls.append("settle"))
    monkeypatch.setattr(validate, "head_project", lambda only: tmp_path)
    validate.cmd_base(_args(only=["agg_customer_value"]))
    validate.cmd_pr(_args())
    # bootstrap, settle, measured run, settle; twice
    assert calls == ["--full-refresh", "settle", "base", "settle"] + [
        "--full-refresh", "settle", "pr", "settle"
    ]  # fmt: skip
    state = json.loads(path.read_text(encoding="utf-8"))
    assert state["only"] == ["agg_customer_value"]
    assert state["base"]["settled"] == state["pr"]["settled"] == validate.SETTLE_SECONDS


def test_head_project_can_apply_one_overlay_model(monkeypatch, tmp_path):
    project = tmp_path / "proj"
    (project / "models").mkdir(parents=True)
    (project / "pr" / "models").mkdir(parents=True)
    for name in ("a", "b"):
        (project / "models" / f"{name}.sql").write_text("base", encoding="utf-8")
        (project / "pr" / "models" / f"{name}.sql").write_text("pr", encoding="utf-8")
    monkeypatch.setattr(validate, "PROJECT", project)
    monkeypatch.setattr(validate, "OVERLAY", project / "pr")
    monkeypatch.setattr(validate, "WORK", tmp_path / "work")
    head = validate.head_project(["a"])
    assert (head / "models" / "a.sql").read_text(encoding="utf-8") == "pr"
    assert (head / "models" / "b.sql").read_text(encoding="utf-8") == "base"
    with pytest.raises(SystemExit, match="no PR overlay model"):
        validate.head_project(["c"])


def test_pr_needs_a_base_phase_and_will_not_replace_its_window(monkeypatch, tmp_path):
    _state(monkeypatch, tmp_path, None)
    with pytest.raises(SystemExit, match="run base first"):
        validate.cmd_pr(_args())
    _state(monkeypatch, tmp_path, {"base": _WINDOW, "pr": _WINDOW})
    with pytest.raises(SystemExit, match="--overwrite"):
        validate.cmd_pr(_args())


def test_report_refuses_without_predictions(monkeypatch, tmp_path):
    _state(monkeypatch, tmp_path, {"base": _WINDOW, "pr": _WINDOW, "predicted_at": {"proxy": "x"}})
    monkeypatch.setattr(validate, "require_attribution", lambda *a: pytest.fail("read results"))
    with pytest.raises(SystemExit, match="run predict first"):
        validate.cmd_report(_args())


def test_predict_after_a_report_must_say_it_is_in_sample(monkeypatch, tmp_path):
    _state(monkeypatch, tmp_path, {"base": _WINDOW, "pr": _WINDOW, "reported_at": "y"})

    def reached(*a):
        raise _Reached

    monkeypatch.setattr(validate, "require_attribution", reached)
    with pytest.raises(SystemExit, match="in-sample"):
        validate.cmd_predict(_args())
    with pytest.raises(_Reached):
        validate.cmd_predict(_args(in_sample=True))


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_replay_treats_a_root_commit_as_having_no_parent(tmp_path):
    # The HubSpot replay crashed on the project's first commit (2026-12-06).
    def git(*args):
        subprocess.run(
            ["git", "-C", str(tmp_path), "-c", "user.name=t", "-c", "user.email=t@t", *args],
            check=True,
            capture_output=True,
        )

    git("init", "-q")
    git("commit", "-q", "--allow-empty", "-m", "root")
    git("commit", "-q", "--allow-empty", "-m", "second")
    root = replay_history.git(tmp_path, "rev-parse", "HEAD~1")
    head = replay_history.git(tmp_path, "rev-parse", "HEAD")
    assert replay_history.first_parent(tmp_path, root) is None
    assert replay_history.first_parent(tmp_path, head) == root


compare_runs = _load("compare_runs")
_UID = "model.bench.fct_large_orders"


def _run_dir(root: Path, predicted_at: str, point: float, **state) -> Path:
    """A checkout's benchmark files at scale 1: one new model, base and PR histories."""
    from snowgate.history import History, ModelCost

    project = root / "examples" / "benchmark"
    work = project / "work"
    work.mkdir(parents=True)
    peer = ModelCost("model.bench.peer", 8, 10.0, 0.01, None, None, None)
    for variant in ("window", "with-full-build"):
        base = History(1.0, {peer.unique_id: peer}, generated_at="2026-12-06 08:00:00 +0000")
        (work / f"history-base-{variant}.json").write_text(base.to_json(), encoding="utf-8")
        est = {
            "unique_id": _UID,
            "name": "fct_large_orders",
            "summary": "New model",
            "sized": True,
            "baseline_credits_month": None,
            "credits_month": {"point": point, "low": point / 5, "high": point * 5},
        }
        (work / f"prediction-{variant}.json").write_text(
            json.dumps({"estimates": [est]}), encoding="utf-8"
        )
    actual = ModelCost(_UID, 8, 10.0, 0.01, None, None, None)
    pr = History(1.0, {_UID: actual}, generated_at="2026-12-06 12:00:00 +0000")
    (work / "history-pr.json").write_text(pr.to_json(), encoding="utf-8")
    full = {"base": _WINDOW, "pr": _WINDOW, "predicted_at": {"billed": predicted_at}, **state}
    (project / "state.json").write_text(json.dumps(full), encoding="utf-8")
    return root


def _runs(*specs: tuple[str, Path]):
    return [compare_runs.Run(n, p, "benchmark", 1, None) for n, p in specs]


def test_compare_scores_every_run_against_the_same_results(tmp_path):
    # 10 runs/day: 3 credits/month = 0.01 per run (in range); 300 = 1.0 per run (missed).
    good = _run_dir(tmp_path / "good", "2026-12-06 09:00:00 +0000", 3.0)
    bad = _run_dir(tmp_path / "bad", "2026-12-06 09:00:00 +0000", 300.0)
    runs = _runs(("good", good), ("bad", bad))
    actual, _ = compare_runs.check(runs, "billed")
    text = "\n".join(compare_runs.table(runs, "window", "billed", actual))
    assert "1.00x in range" in text and "0.01x **missed**" in text
    assert "- good: 1 of 1" in text and "- bad: 0 of 1" in text


def test_compare_refuses_predictions_made_after_the_results(tmp_path):
    before = _run_dir(tmp_path / "a", "2026-12-06 09:00:00 +0000", 3.0)
    after = _run_dir(tmp_path / "b", "2026-12-06 13:00:00 +0000", 3.0)
    with pytest.raises(SystemExit, match="after the results were read"):
        compare_runs.check(_runs(("a", before), ("b", after)), "billed")
    labeled = _run_dir(tmp_path / "c", "2026-12-06 13:00:00 +0000", 3.0, in_sample_at="x")
    compare_runs.check(_runs(("a", before), ("c", labeled)), "billed")


def test_compare_refuses_runs_of_different_measurements(tmp_path):
    a = _run_dir(tmp_path / "a", "2026-12-06 09:00:00 +0000", 3.0)
    other = {**_WINDOW, "until": "2026-12-06 18:30:00 +0000"}
    b = _run_dir(tmp_path / "b", "2026-12-06 09:00:00 +0000", 3.0, pr=other)
    with pytest.raises(SystemExit, match="different windows"):
        compare_runs.check(_runs(("a", a), ("b", b)), "billed")


def _manifest(path: Path, **models: str) -> Path:
    nodes = {
        f"model.p.{name}": {"name": name, "resource_type": "model", "config": {"materialized": m}}
        for name, m in models.items()
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"nodes": nodes}), encoding="utf-8")
    return path


def test_ci_clones_what_production_runs_incrementally(monkeypatch, tmp_path):
    # A from-scratch CI build of an incremental model says nothing about an incremental
    # run, so the benchmark's CI step clones those tables first, as dbt recommends.
    project, head = tmp_path / "proj", tmp_path / "head"
    _manifest(project / "target" / "manifest.json", fct="incremental", agg="table", t="table")
    _manifest(head / "target" / "manifest.json", fct="incremental", agg="incremental", t="table")
    (head / "target" / "run_results.json").write_text('{"results": []}', encoding="utf-8")
    path = _state(monkeypatch, tmp_path, {"base": _WINDOW})
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(validate, "PROJECT", project)
    monkeypatch.setattr(validate, "WORK", tmp_path / "work")
    monkeypatch.setattr(validate, "dbt", lambda project, *a: calls.append(a))
    monkeypatch.setattr(validate, "head_project", lambda only: head)
    names = ["agg", "fct", "new", "t"]
    monkeypatch.setattr(validate, "overlay_models", lambda only: [Path(f"{n}.sql") for n in names])
    validate.cmd_ci(_args())
    clone, run = calls[-2], calls[-1]
    assert clone[0] == "clone" and clone[clone.index("--select") + 1 : -2] == ("agg", "fct")
    assert (
        run[0] == "run"
        and "--full-refresh" not in run
        and "--defer" in run
        and "--favor-state" in run
    )
    assert json.loads(path.read_text(encoding="utf-8"))["ci"]["cloned"] == ["agg", "fct"]

    # Nothing to clone: every changed model builds from scratch.
    _manifest(head / "target" / "manifest.json", fct="table", agg="table", t="table")
    calls.clear()
    validate.cmd_ci(_args())
    assert [c[0] for c in calls] == ["compile", "parse", "run"] and "--full-refresh" in calls[-1]


def test_ci_downstream_builds_what_reads_the_changes_and_keeps_its_own_record(
    monkeypatch, tmp_path
):
    project, head = tmp_path / "proj", tmp_path / "head"
    _manifest(project / "target" / "manifest.json", fct="incremental", agg="table", far="table")
    path = _manifest(head / "target" / "manifest.json", fct="incremental", agg="table", far="table")
    data = json.loads(path.read_text(encoding="utf-8"))
    data["nodes"]["model.p.agg"]["depends_on"] = {"nodes": ["model.p.fct", "source.p.raw.t"]}
    data["nodes"]["model.p.top"] = {
        "name": "top",
        "resource_type": "model",
        "config": {"materialized": "table"},
        "depends_on": {"nodes": ["model.p.agg"]},
    }
    path.write_text(json.dumps(data), encoding="utf-8")
    assert validate.with_descendants(path, ["fct"]) == ["agg", "fct", "top"]
    assert validate.with_descendants(path, ["far"]) == ["far"]

    (head / "target" / "run_results.json").write_text('{"results": []}', encoding="utf-8")
    state = _state(monkeypatch, tmp_path, {"base": _WINDOW, "ci": {"models": ["fct"]}})
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(validate, "PROJECT", project)
    monkeypatch.setattr(validate, "WORK", tmp_path / "work")
    monkeypatch.setattr(validate, "dbt", lambda project, *a: calls.append(a))
    monkeypatch.setattr(validate, "head_project", lambda only: head)
    monkeypatch.setattr(validate, "overlay_models", lambda only: [Path("fct.sql")])
    validate.cmd_ci(_args(downstream=True))
    run = calls[-1]
    assert run[run.index("--select") + 1 : run.index("--defer")] == ("agg", "fct", "top")
    saved = json.loads(state.read_text(encoding="utf-8"))
    assert saved["ci"] == {"models": ["fct"]}  # the changed-models build is untouched
    assert saved["ci_downstream"]["models"] == ["agg", "fct", "top"]
    assert saved["ci_downstream"]["cloned"] == ["fct"]
    assert (tmp_path / "work" / validate.CI_DOWNSTREAM_RESULTS).exists()
    assert not (tmp_path / "work" / validate.CI_RESULTS).exists()


# A CI build must read the models it does not build from production. dbt --defer prefers
# a relation in the CI schema when one exists, so a `dim_customer` ten times its size,
# left there by pull request e's build, was read by the builds of g and h (2026-12-09):
# an unchanged model was forecast at 4x its cost.
def _run_results(path: Path, **models: str) -> Path:
    results = [
        {
            "unique_id": f"model.p.{name}",
            "status": "success",
            "relation_name": f"DB.BENCH_CI.{name}",
            "compiled_code": code,
        }
        for name, code in models.items()
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"results": results}), encoding="utf-8")
    return path


def test_stale_reads_names_models_by_name(tmp_path):
    # The reading itself is snowgate.ci.stale_reads (tests/test_ci.py).
    path = _run_results(
        tmp_path / "run_results.json",
        agg="select 1 from DB.BENCH_BASE.fct",
        top="select 1 from DB.BENCH_CI.agg a join db.bench_ci.dim_customer d on a.id = d.id",
    )
    assert validate.stale_reads(path) == {"top": ["BENCH_CI.DIM_CUSTOMER"]}


def test_ci_build_that_read_a_leftover_table_is_not_recorded(monkeypatch, tmp_path):
    project, head = tmp_path / "proj", tmp_path / "head"
    _manifest(project / "target" / "manifest.json", top="table")
    _manifest(head / "target" / "manifest.json", top="table")
    _run_results(head / "target" / "run_results.json", top="select 1 from DB.BENCH_CI.dim_customer")
    path = _state(monkeypatch, tmp_path, {"base": _WINDOW})
    monkeypatch.setattr(validate, "PROJECT", project)
    monkeypatch.setattr(validate, "WORK", tmp_path / "work")
    monkeypatch.setattr(validate, "dbt", lambda project, *a: None)
    monkeypatch.setattr(validate, "head_project", lambda only: head)
    monkeypatch.setattr(validate, "overlay_models", lambda only: [Path("top.sql")])
    with pytest.raises(SystemExit, match="top read BENCH_CI.DIM_CUSTOMER"):
        validate.cmd_ci(_args())
    assert "ci" not in json.loads(path.read_text(encoding="utf-8"))
    assert not (tmp_path / "work" / validate.CI_RESULTS).exists()
