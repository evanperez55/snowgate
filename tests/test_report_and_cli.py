from __future__ import annotations

import json

import pytest

from snowgate import cli
from snowgate.ci import CiBuild, dump_builds
from snowgate.estimate import Estimate, Totals
from snowgate.github import COMMENT_LIMIT, GitHubClient, fit_comment, pr_number_from_event
from snowgate.report import MARKER, ROWS_SHOWN, evaluate_gate, render_markdown
from snowgate.rules import Finding


def _args(demo_paths, *extra):
    return [
        "check",
        "--base",
        str(demo_paths["base"]),
        "--head",
        str(demo_paths["head"]),
        "--history",
        str(demo_paths["history"]),
        "--explain-file",
        str(demo_paths["explain"]),
        "--warehouse-size",
        "TRANSFORM_WH=MEDIUM",
        "--warehouse-size",
        "TRANSFORM_XL_WH=XLARGE",
        *extra,
    ]


def test_gate_fails_above_threshold(demo_paths, tmp_path):
    out = tmp_path / "r.md"
    code = cli.main(_args(demo_paths, "--fail-above", "500", "--output", str(out)))
    assert code == cli.EXIT_GATE
    text = out.read_text(encoding="utf-8")
    assert text.startswith(MARKER)
    assert "Gate: ❌ failed" in text
    assert "`fct_orders`" in text


def test_gate_passes_with_high_threshold(demo_paths, tmp_path):
    out = tmp_path / "r.md"
    assert cli.main(_args(demo_paths, "--fail-above", "1000000", "--output", str(out))) == 0
    assert "Gate: ✅ passed" in out.read_text(encoding="utf-8")


def test_no_gate_configured_is_advisory(demo_paths, tmp_path):
    out = tmp_path / "r.md"
    assert cli.main(_args(demo_paths, "--output", str(out))) == 0
    assert "Gate:" not in out.read_text(encoding="utf-8")


def test_fail_on_severity(demo_paths, tmp_path):
    out = tmp_path / "r.md"
    assert cli.main(_args(demo_paths, "--fail-on", "high", "--output", str(out))) == cli.EXIT_GATE


def test_bad_severity_is_usage_error(demo_paths, tmp_path):
    out = tmp_path / "r.md"
    assert cli.main(_args(demo_paths, "--fail-on", "critical", "--output", str(out))) == 2


def test_missing_file_is_error_not_gate_failure(tmp_path, capsys):
    code = cli.main(["check", "--base", str(tmp_path / "nope.json"), "--head", str(tmp_path / "x")])
    assert code == cli.EXIT_ERROR
    assert "snowgate: error" in capsys.readouterr().err


def test_json_output(demo_paths, tmp_path):
    out = tmp_path / "r.json"
    cli.main(_args(demo_paths, "--format", "json", "--output", str(out)))
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["sized"] == 6 and data["unsized"] == 0
    total = data["total_usd_month"]
    assert total["low"] < total["point"] < total["high"] and total["point"] > 5000
    assert {f["rule_id"] for f in data["findings"]} >= {"SG001", "SG002"}


def test_history_from_csv_cli(tmp_path):
    csv_path = tmp_path / "e.csv"
    csv_path.write_text(
        "NODE_ID,START_TIME,END_TIME,BYTES_SCANNED,WAREHOUSE_NAME,WAREHOUSE_SIZE,CREDITS\n"
        "model.p.f,2026-11-01 10:00:00,2026-11-01 10:01:00,100,WH,Small,0.5\n",
        encoding="utf-8",
    )
    out = tmp_path / "h.json"
    assert (
        cli.main(["history", "--from-csv", str(csv_path), "--days", "7", "--output", str(out)]) == 0
    )
    assert json.loads(out.read_text(encoding="utf-8"))["models"]["model.p.f"]["runs"] == 1


def test_sql_command(capsys):
    assert cli.main(["sql", "history", "--days", "7"]) == 0
    assert "query_attribution_history" in capsys.readouterr().out
    assert cli.main(["sql", "warehouses", "--days", "7"]) == 0
    assert "warehouse_events_history" in capsys.readouterr().out


def test_history_from_snowflake_keeps_going_without_warehouse_sessions(
    tmp_path, monkeypatch, capsys
):
    # The view may be missing or not granted: the cost history must still be written.
    def rows(sql):
        if "warehouse_events_history" in sql:
            raise RuntimeError("Object 'WAREHOUSE_EVENTS_HISTORY' does not exist")
        return []

    monkeypatch.setattr(cli, "_snowflake_history_rows", rows)
    out = tmp_path / "h.json"
    assert cli.main(["history", "--snowflake", "--days", "7", "--output", str(out)]) == 0
    assert "warehouses" not in json.loads(out.read_text(encoding="utf-8"))
    assert "could not read warehouse sessions" in capsys.readouterr().err


def test_history_reads_warehouse_sessions_from_csv(tmp_path):
    rows = tmp_path / "rows.csv"
    rows.write_text("NODE_ID,START_TIME,END_TIME,CREDITS\n", encoding="utf-8")
    wh = tmp_path / "wh.csv"
    wh.write_text(
        "WAREHOUSE_NAME,SESSIONS,UP_SECONDS,IDLE_SECONDS,WAREHOUSE_SIZE\nS,2,130,59.7,Small\n",
        encoding="utf-8",
    )
    out = tmp_path / "h.json"
    args = ["history", "--from-csv", str(rows), "--warehouses-csv", str(wh), "--output", str(out)]
    assert cli.main(args) == 0
    assert json.loads(out.read_text(encoding="utf-8"))["warehouses"]["S"]["idle_seconds"] == 59.7


def test_empty_diff_message():
    gate = evaluate_gate(Totals(0, 0, 0, 0, 0), [], 3.0, None, set())
    text = render_markdown([], [], Totals(0, 0, 0, 0, 0), 3.0, None, gate)
    assert "no cost-relevant model changes" in text


def _estimate(i, credits=None):
    low, high = (None, None) if credits is None else (credits * 0.5, credits * 2)
    return Estimate(
        f"model.p.m{i}", f"m{i}", "modified", "tags changed", "basis", "history", credits, low, high
    )


def _render(estimates, findings=()):
    findings = list(findings)
    gate = evaluate_gate(Totals(0, 0, 0, 0, 0), findings, 3.0, None, set())
    return render_markdown(estimates, findings, Totals(0, 0, 0, 0, 0), 3.0, None, gate)


def _findings_rows(findings):
    text = _render([_estimate(0, 1.0)], findings)
    return [line for line in text.splitlines() if line.startswith("| ") and "| SG" in line]


def test_long_cost_tables_are_summed_past_the_cap():
    sized = [_estimate(i, float(100 - i)) for i in range(ROWS_SHOWN + 10)]
    unsized = [_estimate(1000 + i) for i in range(ROWS_SHOWN + 5)]
    text = _render(sized + unsized)
    rows = [line for line in text.splitlines() if line.startswith("| `m")]
    assert len(rows) == ROWS_SHOWN and rows[0].startswith("| `m0`")  # largest first
    # The 10 smallest (credits 50 down to 41, at $3) in one row: 455 credits.
    assert "| 10 more models | smaller changes | **+$1,365**" in text
    assert "- and 5 more (each in `--format json`)" in text
    assert text.count("\n- `m") == ROWS_SHOWN


def test_comment_is_cut_to_githubs_limit():
    body = "<!-- snowgate:report -->\n" + "| row |\n" * 20_000
    cut = fit_comment(body)
    assert len(cut) <= COMMENT_LIMIT and cut.endswith("for all of it._\n")
    assert fit_comment("short") == "short"


def test_identical_findings_share_a_row():
    # One project-wide tag drew 96 identical SG008 findings in a public project's history.
    tag = [
        Finding("SG008", "info", f"model.p.m{i}", f"m{i}", "Tags changed.", "fix") for i in range(6)
    ]
    other = Finding("SG001", "high", "model.p.x", "x", "Became a table.", "fix")
    rows = _findings_rows([*tag, other])
    assert len(rows) == 2 and "`x`" in rows[0]
    assert "`m0`, `m1`, `m2` and 3 more" in rows[1]


def test_four_identical_findings_are_all_named():
    four = [
        Finding("SG008", "info", f"model.p.m{i}", f"m{i}", "Tags changed.", "f") for i in range(4)
    ]
    (row,) = _findings_rows(four)
    assert "`m0`, `m1`, `m2`, `m3`" in row and "more" not in row


def test_gate_reasons():
    finding = Finding("SG001", "high", "model.p.m", "m", "msg", "fix")
    gate = evaluate_gate(Totals(200, 100, 300, 1, 0), [finding], 3.0, 500.0, {"high"})
    assert gate.failed and len(gate.reasons) == 2


def test_pr_number_from_event(tmp_path):
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"number": 42}}), encoding="utf-8")
    assert pr_number_from_event(str(event)) == 42
    assert pr_number_from_event(str(tmp_path / "missing.json")) is None


class _FakeGitHub(GitHubClient):
    def __init__(self, comments):
        super().__init__("token")
        self.comments = comments
        self.calls: list[tuple[str, str]] = []

    def _request(self, method, path, body=None):
        self.calls.append((method, path))
        if method == "GET":
            return self.comments
        return {}


@pytest.mark.parametrize(
    "comments, expected_call",
    [
        ([], ("POST", "/repos/o/r/issues/7/comments")),
        (
            [{"id": 5, "body": MARKER + " old", "user": {"type": "Bot"}}],
            ("PATCH", "/repos/o/r/issues/comments/5"),
        ),
        # A person quoting the marker must never be edited.
        (
            [{"id": 6, "body": "> " + MARKER, "user": {"type": "User"}}],
            ("POST", "/repos/o/r/issues/7/comments"),
        ),
    ],
)
def test_upsert_report(comments, expected_call):
    gh = _FakeGitHub(comments)
    gh.upsert_report("o/r", 7, "body")
    assert gh.calls[-1] == expected_call


def test_history_csv_window_filter(tmp_path):
    csv_path = tmp_path / "e.csv"
    csv_path.write_text(
        "NODE_ID,START_TIME,END_TIME,BYTES_SCANNED,WAREHOUSE_NAME,WAREHOUSE_SIZE,CREDITS\n"
        "model.p.f,2026-11-01 10:00:00,2026-11-01 10:01:00,100,WH,Small,0.5\n"
        "model.p.f,2026-11-01 14:00:00,2026-11-01 14:01:00,100,WH,Small,0.7\n",
        encoding="utf-8",
    )
    out = tmp_path / "h.json"
    code = cli.main(
        ["history", "--from-csv", str(csv_path), "--since", "2026-11-01 12:00:00",
         "--until", "2026-11-01 18:00:00", "--output", str(out)]
    )  # fmt: skip
    assert code == 0
    model = json.loads(out.read_text(encoding="utf-8"))["models"]["model.p.f"]
    assert model["runs"] == 1 and model["credits_per_run"] == pytest.approx(0.7)
    assert model["runs_per_day"] == pytest.approx(4)  # 1 run in a quarter day


def test_jwt_login_error_gets_a_hint():
    hint = cli._login_hint("390144 (28000): Failed to login: JWT token is invalid.", True)
    assert "RSA_PUBLIC_KEY_FP" in hint and "JWT token is invalid" in hint
    assert cli._login_hint("Incorrect username or password", False) == (
        "Incorrect username or password"
    )


# --- --ci-run-results ----------------------------------------------------------------


def _history_with_seconds(demo_paths, tmp_path):
    """The demo history, plus execution seconds for the table agg_daily_revenue
    (45 s and 0.05 credits a run: 4 credits per hour of execution)."""
    data = json.loads(demo_paths["history"].read_text(encoding="utf-8"))
    row = data["models"]["model.shop.agg_daily_revenue"]
    row.update(seconds_per_run=45.0, full_runs=row["runs"])
    path = tmp_path / "history.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _ci_args(demo_paths, tmp_path, ci_file):
    history = _history_with_seconds(demo_paths, tmp_path)
    args = _args(demo_paths, "--ci-run-results", str(ci_file))
    args[args.index("--history") + 1] = str(history)
    return args


def test_ci_run_results_price_a_model_from_its_build(demo_paths, tmp_path):
    uid = "model.shop.agg_daily_revenue"
    ci_file = tmp_path / "ci.json"
    ci_file.write_text(
        dump_builds({uid: CiBuild(uid, 90.0, "query history", "CI_WH", "MEDIUM", True)}),
        encoding="utf-8",
    )
    out, md = tmp_path / "r.json", tmp_path / "r.md"
    args = _ci_args(demo_paths, tmp_path, ci_file)
    assert cli.main([*args, "--format", "json", "--output", str(out)]) == 0
    (e,) = [
        e for e in json.loads(out.read_text(encoding="utf-8"))["estimates"] if e["unique_id"] == uid
    ]
    # 90 s instead of 45 s at the model's own rate: +0.05 credits x 24 runs x 30 days x $3.
    assert e["confidence"] == "measured"
    assert e["usd_month"]["point"] == pytest.approx(108.0)
    assert cli.main([*args, "--output", str(md)]) == 0
    text = md.read_text(encoding="utf-8")
    assert "1 model(s) are priced from this pull request's CI build: the time Snowflake" in text
    assert "Measured: its CI build ran 90 s on MEDIUM" in text


def test_ci_run_results_without_snowflake_use_dbts_timing(demo_paths, tmp_path):
    uid = "model.shop.agg_daily_revenue"
    ci_file = tmp_path / "run_results.json"
    ci_file.write_text(
        json.dumps({"results": [{"unique_id": uid, "status": "success", "execution_time": 90.0}]}),
        encoding="utf-8",
    )
    out = tmp_path / "r.md"
    assert cli.main([*_ci_args(demo_paths, tmp_path, ci_file), "--output", str(out)]) == 0
    assert "Measured: its CI build ran 90 s (run results)" in out.read_text(encoding="utf-8")


def test_ci_run_results_that_are_not_run_results_are_an_error(demo_paths, tmp_path, capsys):
    code = cli.main(_ci_args(demo_paths, tmp_path, demo_paths["explain"]))
    assert code == cli.EXIT_ERROR
    assert "run_results" in capsys.readouterr().err


def test_check_adds_downstream_models_and_their_note(demo_paths, tmp_path, monkeypatch):
    # The demo PR has no unchanged model downstream of a change, so the estimator's answer
    # is stubbed: this checks that `check` asks for it and reports both parts.
    from snowgate.estimate import Estimate, Estimator

    seen = {}

    def downstream(self, base, head, changes):
        seen["args"] = (len(base), len(head), len(changes))
        est = Estimate("model.shop.x", "x", "downstream", "Unchanged; reads `y`", "B.", "measured")
        est.credits_point, est.credits_low, est.credits_high = 10.0, 5.0, 15.0
        return [est], ["2 unchanged models downstream ran within 2x."]

    monkeypatch.setattr(Estimator, "downstream", downstream)
    uid = "model.shop.agg_daily_revenue"
    ci_file = tmp_path / "ci.json"
    ci_file.write_text(
        dump_builds({uid: CiBuild(uid, 90.0, "query history", "CI_WH", "MEDIUM", True)}),
        encoding="utf-8",
    )
    out, md = tmp_path / "r.json", tmp_path / "r.md"
    args = _ci_args(demo_paths, tmp_path, ci_file)
    assert cli.main([*args, "--format", "json", "--output", str(out)]) == 0
    estimates = json.loads(out.read_text(encoding="utf-8"))["estimates"]
    (e,) = [e for e in estimates if e["kind"] == "downstream"]
    assert e["usd_month"]["point"] == pytest.approx(30.0)
    assert seen["args"][2] == len(estimates) - 1
    assert cli.main([*args, "--output", str(md)]) == 0
    text = md.read_text(encoding="utf-8")
    assert "| `x` | Unchanged; reads `y` |" in text
    assert "2 unchanged models downstream ran within 2x." in text


# --- what the gate counts ------------------------------------------------------------


def _bare_args(demo_paths, *extra):
    """No history and no EXPLAIN: every change is "not sized"."""
    return ["check", "--base", str(demo_paths["base"]), "--head", str(demo_paths["head"]), *extra]


def test_new_view_does_not_make_an_unpriced_rebuild_look_free(tmp_path):
    def manifest(name, models):
        path = tmp_path / name
        nodes = {
            f"model.shop.{model}": {
                "resource_type": "model",
                "name": model,
                "config": {"materialized": materialized},
                "raw_code": "select 1",
            }
            for model, materialized in models.items()
        }
        path.write_text(json.dumps({"nodes": nodes}), encoding="utf-8")
        return str(path)

    base = manifest("base.json", {"orders": "incremental"})
    head = manifest("head.json", {"orders": "table", "recent": "view"})
    out = tmp_path / "report.md"
    assert cli.main(["check", "--base", base, "--head", head, "--output", str(out)]) == 0
    text = out.read_text(encoding="utf-8")
    headline = text.splitlines()[1]
    assert "1 of 2 not sized" in headline and "$" not in headline
    assert "SG001" in text and "`orders`" in text
    assert "| `recent` | New model | **~$0**" in text


def test_a_pass_over_unsized_changes_says_what_it_did_not_count(demo_paths, tmp_path):
    # A green check next to a change nobody could price read as "this is cheap".
    out = tmp_path / "r.md"
    assert cli.main(_bare_args(demo_paths, "--fail-above", "100", "--output", str(out))) == 0
    text = out.read_text(encoding="utf-8")
    assert "**Gate: ✅ passed** on the changes that could be sized. 6 not sized" in text
    assert "Gate: ✅ passed.**" not in text


def test_fail_on_unsized_blocks_what_could_not_be_priced(demo_paths, tmp_path):
    out = tmp_path / "r.json"
    args = _bare_args(demo_paths, "--fail-on-unsized", "--format", "json", "--output", str(out))
    assert cli.main(args) == cli.EXIT_GATE
    gate = json.loads(out.read_text(encoding="utf-8"))["gate"]
    assert gate["configured"] and gate["reasons"] == ["6 change(s) could not be sized"]
    # Everything sized: the strict gate passes.
    assert cli.main(_args(demo_paths, "--fail-on-unsized", "--output", str(out))) == 0


def _floor(credits=10.0):
    e = _estimate(1, credits)
    e.floor = True
    return e


def test_a_lower_bound_shows_no_top_of_range():
    # A forecast of +$62 with a range to +$312 billed +$7,800: the plan had gained two
    # COUNT(DISTINCT), which bytes do not show. Such a forecast has no top to print.
    estimates = [_floor(), _estimate(2, 4.0)]
    totals = Totals(14.0, 7.0, 28.0, 2, 0, floors=1)
    gate = evaluate_gate(totals, [], 3.0, None, set())
    text = render_markdown(estimates, [], totals, 3.0, None, gate)
    assert "## ❄️ snowgate: +$42/month or higher\n" in text
    assert "| `m1` | tags changed | **+$30 or higher** |" in text
    assert "| `m2` | tags changed | **+$12**<br><sub>+$6 to +$24</sub> |" in text
    assert '- 1 forecast(s) marked "or higher" price only what scanned bytes show' in text
    assert "--ci-run-results" in text
    # Without one, nothing changes.
    plain = Totals(4.0, 2.0, 8.0, 1, 0)
    text = render_markdown([_estimate(2, 4.0)], [], plain, 3.0, None, gate)
    assert "or higher" not in text
    assert "## ❄️ snowgate: +$12/month (range +$6 to +$24)" in text
    # A saving that is a lower bound reads the same way.
    saving = Totals(-10.0, -15.0, -5.0, 1, 0, floors=1)
    text = render_markdown([_floor(-10.0)], [], saving, 3.0, None, gate)
    assert "**-$30 or higher**" in text


def test_the_gate_says_what_it_counted_at_a_lower_bound():
    totals = Totals(10.0, 5.0, 20.0, 1, 0, floors=1)
    gate = evaluate_gate(totals, [], 3.0, 100.0, set())
    assert not gate.failed and gate.floors == 1
    text = render_markdown([_floor()], [], totals, 3.0, None, gate)
    assert (
        '**Gate: ✅ passed** on the changes that could be sized. 1 marked "or higher" '
        "are counted at the figure shown." in text
    )
    # With both kinds, both are named.
    both = Totals(10.0, 5.0, 20.0, 1, 2, floors=1)
    gate = evaluate_gate(both, [], 3.0, 100.0, set())
    text = render_markdown([_floor(), _estimate(2), _estimate(3)], [], both, 3.0, None, gate)
    assert "2 of 3 not sized" in text.splitlines()[1]
    assert "Sized changes only:** +$30/month or higher" in text
    assert "2 not sized (listed below) are not counted against the limit. 1 marked" in text
    # A floor already over the limit still fails.
    assert evaluate_gate(totals, [], 3.0, 20.0, set()).failed
    # No cost limit: nothing was counted, so nothing to say.
    assert evaluate_gate(totals, [], 3.0, None, {"high"}).floors == 0


def test_fail_on_unsized_blocks_lower_bounds_too():
    totals = Totals(10.0, 5.0, 20.0, 1, 0, floors=1)
    gate = evaluate_gate(totals, [], 3.0, None, set(), fail_on_unsized=True)
    assert gate.failed and gate.reasons == ["1 forecast(s) are only lower bounds"]


def test_json_marks_lower_bounds(demo_paths, tmp_path):
    from snowgate.report import render_json

    totals = Totals(14.0, 7.0, 28.0, 2, 0, floors=1)
    gate = evaluate_gate(totals, [], 3.0, 100.0, set())
    data = json.loads(render_json([_floor(), _estimate(2, 4.0)], [], totals, 3.0, gate))
    assert [e["lower_bound"] for e in data["estimates"]] == [True, False]
    assert data["lower_bounds"] == 1 and data["gate"]["lower_bounds"] == 1


def test_gate_on_high_compares_the_top_of_the_range(demo_paths, tmp_path):
    # The demo PR: +$6,734/month, range up to +$39,715.
    out = tmp_path / "r.md"
    limit = ("--fail-above", "10000", "--output", str(out))
    assert cli.main(_args(demo_paths, *limit)) == 0
    assert cli.main(_args(demo_paths, *limit, "--gate-on", "high")) == cli.EXIT_GATE
    assert "the top of the estimated range +$39,715/month is above" in out.read_text(
        encoding="utf-8"
    )
