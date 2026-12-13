"""Defects found by using snowgate as a new user would (2026-12-13): a real pull request
in a real repository, a real Snowflake account, wrong and missing inputs. One test per
defect, so none of them comes back."""

from __future__ import annotations

import csv
import json
import re
import subprocess
import sys
import urllib.error
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from snowgate import cli
from snowgate.audit import _plain, render_audit_json, render_audit_markdown, run_audit
from snowgate.github import GitHubClient
from snowgate.history import History, ModelCost
from snowgate.manifest import Change, Model, load_manifest
from snowgate.rules import run_rules

SRC = Path(__file__).resolve().parents[1] / "src" / "snowgate"


def _check(demo_paths, *extra):
    return [
        "check",
        "--base", str(demo_paths["base"]),
        "--head", str(demo_paths["head"]),
        "--history", str(demo_paths["history"]),
        *extra,
    ]  # fmt: skip


# --- exit codes: a usage mistake must never exit 1, the gate-failed code ---------------


@pytest.mark.parametrize("size", ["FOO", "FOO=HUGE", "=MEDIUM"])
def test_a_bad_warehouse_size_is_a_usage_error(demo_paths, capsys, size):
    assert cli.main(_check(demo_paths, "--warehouse-size", size)) == cli.EXIT_USAGE
    assert "--warehouse-size expects NAME=SIZE" in capsys.readouterr().err


@pytest.mark.parametrize(
    "window, message",
    [
        (["--since", "2026-11-01 00:00:00"], "go together"),
        (["--since", "2026-11-02 00:00:00", "--until", "2026-11-01 00:00:00"], "must be after"),
    ],
)
def test_a_bad_history_window_is_a_usage_error(tmp_path, capsys, window, message):
    csv_path = tmp_path / "e.csv"
    csv_path.write_text("NODE_ID,START_TIME,END_TIME\n", encoding="utf-8")
    code = cli.main(["history", "--from-csv", str(csv_path), *window, "--output", "x.json"])
    assert code == cli.EXIT_USAGE
    assert message in capsys.readouterr().err


def test_no_command_exits_through_a_string():
    # `raise SystemExit("text")` prints the text and exits 1: to CI that is "the gate
    # failed". Only the two entry points may raise SystemExit, with main()'s own code.
    offenders = []
    for path in sorted(SRC.glob("*.py")):
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r"raise\s+SystemExit\(", line) and "SystemExit(main())" not in line:
                offenders.append(f"{path.name}:{number}: {line.strip()}")
    assert offenders == []


def test_python_dash_m_runs_the_command_line():
    run = subprocess.run(
        [sys.executable, "-m", "snowgate", "--version"], capture_output=True, text=True
    )
    assert run.returncode == 0 and run.stdout.startswith("snowgate ")


def _without_connector(monkeypatch):
    for name in ("SNOWFLAKE_ACCOUNT", "SNOWFLAKE_USER", "SNOWFLAKE_PASSWORD"):
        monkeypatch.setenv(name, "x")
    monkeypatch.delenv("SNOWFLAKE_PRIVATE_KEY_PATH", raising=False)
    monkeypatch.setitem(sys.modules, "snowflake", None)
    monkeypatch.setitem(sys.modules, "snowflake.connector", None)


def test_check_without_the_connector_is_an_error_not_a_failed_gate(demo_paths, monkeypatch, capsys):
    _without_connector(monkeypatch)
    assert cli.main(_check(demo_paths, "--snowflake")) == cli.EXIT_ERROR
    assert "pip install 'snowgate[snowflake]'" in capsys.readouterr().err


def test_doctor_without_the_connector_says_how_to_install_it(monkeypatch, capsys):
    _without_connector(monkeypatch)
    assert cli.main(["doctor"]) == cli.EXIT_ERROR
    assert "pip install 'snowgate[snowflake]'" in capsys.readouterr().out


# --- the PR comment: a token that cannot write must not fail the check -----------------


def _forbidden(*_args, **_kwargs):
    raise urllib.error.HTTPError("https://api.github.com", 403, "Forbidden", None, None)  # type: ignore[arg-type]


@pytest.fixture
def pull_request_env(tmp_path, monkeypatch):
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"pull_request": {"number": 7}}), encoding="utf-8")
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(event))
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)


@pytest.mark.parametrize(
    "gate, expected",
    [(["--fail-above", "1000000"], cli.EXIT_OK), (["--fail-on", "high"], cli.EXIT_GATE)],
)
def test_a_comment_that_cannot_be_posted_keeps_the_gate_result(
    demo_paths, tmp_path, monkeypatch, capsys, pull_request_env, gate, expected
):
    # Seen on a real pull request with a read-only token (what every fork gets):
    # "snowgate: error: HTTPError: HTTP Error 403: Forbidden", exit 3, on a passing change.
    monkeypatch.setattr(GitHubClient, "upsert_report", _forbidden)
    out = tmp_path / "r.md"
    code = cli.main(_check(demo_paths, *gate, "--github-comment", "--output", str(out)))
    assert code == expected
    err = capsys.readouterr().err
    assert "could not post the PR comment (HTTP 403)" in err
    assert "pull-requests: write" in err and "::warning" not in err
    assert out.read_text(encoding="utf-8").startswith("<!-- snowgate:report -->")


def test_the_comment_warning_is_an_annotation_in_github_actions(
    demo_paths, tmp_path, monkeypatch, capsys, pull_request_env
):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setattr(GitHubClient, "upsert_report", _forbidden)
    out = tmp_path / "r.md"
    cli.main(_check(demo_paths, "--github-comment", "--output", str(out)))
    captured = capsys.readouterr()
    assert "::warning title=snowgate::could not post the PR comment" in captured.err
    assert captured.out == ""  # a report on stdout would stay clean


def test_a_network_failure_while_commenting_is_a_warning_too(
    demo_paths, tmp_path, monkeypatch, capsys, pull_request_env
):
    def offline(*_args, **_kwargs):
        raise urllib.error.URLError("timed out")

    monkeypatch.setattr(GitHubClient, "upsert_report", offline)
    code = cli.main(_check(demo_paths, "--github-comment", "--output", str(tmp_path / "r.md")))
    assert code == cli.EXIT_OK
    assert "could not post the PR comment (timed out)" in capsys.readouterr().err


# --- wrong input files ------------------------------------------------------------------


def test_another_dbt_artifact_is_not_read_as_an_empty_project(demo_paths, tmp_path, capsys):
    # run_results.json passed as --base used to parse as "no models": every model of the
    # pull request was then reported as new, exit 0.
    other = tmp_path / "run_results.json"
    other.write_text(json.dumps({"metadata": {}, "results": []}), encoding="utf-8")
    code = cli.main(["check", "--base", str(other), "--head", str(demo_paths["head"])])
    assert code == cli.EXIT_ERROR
    assert "is not a dbt manifest" in capsys.readouterr().err


def test_a_manifest_that_is_not_json_says_so(demo_paths, tmp_path, capsys):
    bad = tmp_path / "manifest.json"
    bad.write_text("not json", encoding="utf-8")
    code = cli.main(["check", "--base", str(bad), "--head", str(demo_paths["head"])])
    assert code == cli.EXIT_ERROR
    assert "is not JSON" in capsys.readouterr().err


def test_a_manifest_with_no_models_is_still_a_manifest(tmp_path):
    empty = tmp_path / "manifest.json"
    empty.write_text(json.dumps({"metadata": {}, "nodes": {}}), encoding="utf-8")
    assert load_manifest(empty) == {}


def test_a_csv_of_something_else_is_not_an_empty_history(tmp_path, capsys):
    # Used to print "0 models, 0 runs" and write a history that prices nothing.
    wrong = tmp_path / "export.csv"
    wrong.write_text("QUERY_ID,TOTAL\nabc,1\n", encoding="utf-8")
    out = tmp_path / "h.json"
    code = cli.main(["history", "--from-csv", str(wrong), "--output", str(out)])
    assert code == cli.EXIT_ERROR
    assert "no column NODE_ID, START_TIME, END_TIME" in capsys.readouterr().err
    assert not out.exists()


def test_a_csv_with_the_header_and_no_rows_is_an_empty_history(tmp_path):
    empty = tmp_path / "export.csv"
    empty.write_text('"NODE_ID","START_TIME","END_TIME"\n', encoding="utf-8")
    out = tmp_path / "h.json"
    assert cli.main(["history", "--from-csv", str(empty), "--output", str(out)]) == cli.EXIT_OK
    assert json.loads(out.read_text(encoding="utf-8"))["models"] == {}


# --- the report says what it did ---------------------------------------------------------


def test_the_report_does_not_claim_explain_when_none_ran(demo_paths, tmp_path):
    out = tmp_path / "r.md"
    cli.main(_check(demo_paths, "--output", str(out)))
    text = out.read_text(encoding="utf-8")
    assert "EXPLAIN was not used" in text
    assert "are compared with Snowflake `EXPLAIN`" not in text


def test_the_report_says_explain_was_used_when_it_was(demo_paths, tmp_path):
    out = tmp_path / "r.md"
    cli.main(_check(demo_paths, "--explain-file", str(demo_paths["explain"]), "--output", str(out)))
    text = out.read_text(encoding="utf-8")
    assert "are compared with Snowflake `EXPLAIN`" in text and "was not used" not in text


# --- SG004 and the profile's default warehouse ---------------------------------------------


def _model(warehouse: str | None) -> Model:
    config = {"materialized": "table"}
    if warehouse:
        config["snowflake_warehouse"] = warehouse
    return Model("model.p.m", "m", "table", "select 1", None, config, (), "models/m.sql", "x")


def _move(old: str | None, new: str | None) -> Change:
    return Change("modified", _model(old), _model(new), False, {"snowflake_warehouse": (old, new)})


def _cost(uid: str, warehouse: str, size: str) -> ModelCost:
    return ModelCost(uid, 10, 1.0, 0.01, 1e9, warehouse, size)


def _history(*costs: ModelCost) -> History:
    return History(window_days=30, models={c.unique_id: c for c in costs})


def test_a_move_off_the_default_warehouse_is_sized_from_the_history():
    # Seen on the trial pull request: the cost table said "XSMALL -> SMALL (2x)" while
    # SG004 said "size unknown, pass --warehouse-size" although both sizes were passed.
    history = _history(_cost("model.p.m", "TRANSFORM_WH", "XSMALL"))
    (finding,) = run_rules([_move(None, "BIG_WH")], {"BIG_WH": "LARGE"}, history)
    assert finding.rule_id == "SG004" and finding.severity == "high"
    assert "TRANSFORM_WH (XSMALL, where it runs today) -> BIG_WH (LARGE): 8x" in finding.message


def test_a_named_warehouse_takes_its_size_from_the_history_when_none_is_passed():
    history = _history(
        _cost("model.p.m", "TRANSFORM_WH", "XSMALL"), _cost("model.p.other", "BIG_WH", "SMALL")
    )
    (finding,) = run_rules([_move("TRANSFORM_WH", "BIG_WH")], {}, history)
    assert "TRANSFORM_WH (XSMALL) -> BIG_WH (SMALL): 2x credits per hour" in finding.message


def test_an_unknown_size_names_the_warehouse_to_pass():
    (finding,) = run_rules([_move(None, "BIG_WH")], {})
    assert finding.severity == "medium"
    assert finding.fix.startswith("Pass --warehouse-size BIG_WH=SIZE")


def test_a_move_to_the_default_warehouse_does_not_ask_for_a_size_that_was_passed():
    (finding,) = run_rules([_move("BIG_WH", None)], {"BIG_WH": "LARGE"})
    assert "BIG_WH -> default" in finding.message
    assert "--warehouse-size" not in finding.fix and "dbt profile" in finding.fix


def test_the_history_of_a_model_already_on_the_new_warehouse_says_nothing_about_the_default():
    # The change may already be deployed: the history then shows the new warehouse.
    history = _history(_cost("model.p.m", "BIG_WH", "LARGE"))
    (finding,) = run_rules([_move(None, "BIG_WH")], {}, history)
    assert "size unknown" in finding.message


# --- audit: several dbt projects on one account ----------------------------------------------


def test_models_of_other_dbt_projects_are_not_ghosts(demo_paths, demo_history):
    # On the test account three dbt projects share the history: the audit of one listed
    # every model of the other two as a ghost (16 of its 17 "ghosts").
    models = load_manifest(demo_paths["head"])
    ghost = demo_history.models["model.shop.legacy_region_report"]
    demo_history.models["model.finance.ledger"] = replace(ghost, unique_id="model.finance.ledger")
    demo_history.models["model.finance.fx"] = replace(ghost, unique_id="model.finance.fx")
    result = run_audit(models, demo_history, credit_price=3.0)
    assert [c.unique_id for c, _ in result.ghosts] == ["model.shop.legacy_region_report"]
    (other,) = result.other_projects
    assert other[:2] == ("finance", 2) and other[2] == pytest.approx(2 * result.ghosts[0][1])
    text = render_audit_markdown(result)
    assert "**1 ghost model(s)" in text
    assert "Other dbt projects also ran on this account in the window: `finance` (2 models" in text
    assert "model.finance" not in text
    assert json.loads(render_audit_json(result))["other_projects"][0]["project"] == "finance"


@pytest.mark.parametrize(
    "value, text",
    [(0.0000381, "0.0000381"), (1440.0, "1440"), (0.0153, "0.0153"), (2.9, "2.9"), (0.0, "0")],
)
def test_audit_numbers_are_never_in_exponent_form(value, text):
    assert _plain(value) == text


# --- verify: a removed model -----------------------------------------------------------------


def _removal_forecast(uid: str, saving: float) -> dict:
    credits = {"point": saving, "low": saving, "high": saving}
    return {
        "estimates": [
            {
                "unique_id": uid,
                "name": "m",
                "kind": "removed",
                "summary": "Model removed",
                "sized": True,
                "credits_month": credits,
            }
        ]
    }


def test_a_removed_model_that_stopped_running_is_inside_whatever_the_window_measured():
    # The forecast is one figure from a 30-day history; the saving measured around the
    # merge comes from another window. On the test account that read "below" at ~$0
    # against ~$0, and "0 of 2 forecasts inside their range".
    from snowgate.verify import compare

    uid = "model.p.m"
    before = _history(_cost(uid, "WH", "XSMALL"))
    forecast = _removal_forecast(uid, -before.models[uid].monthly_credits() * 0.9)
    after = _history(_cost("model.p.other", "WH", "XSMALL"))
    (verdict,) = compare(forecast, before, after)
    assert verdict.status == "inside" and verdict.after_month == 0


def _removed_verdict(after: History):
    from snowgate.verify import compare

    uid = "model.p.m"
    before = _history(_cost(uid, "WH", "XSMALL"))  # one run a day
    (verdict,) = compare(_removal_forecast(uid, -1.0), before, after)
    return verdict


def test_no_runs_an_hour_after_the_merge_do_not_show_that_a_removed_model_stopped():
    # Seen on the trial pull request, verified an hour after its merge: no model had run
    # yet, and the comment said "1 of 1 sized forecasts were inside their range".
    other = _cost("model.p.other", "WH", "XSMALL")
    hour = History(window_days=1 / 24, models={other.unique_id: other})
    verdict = _removed_verdict(hour)
    assert verdict.status == "no data" and verdict.actual is None

    # Long enough for two of its daily runs: now the silence means something.
    two_days = History(window_days=2, models={other.unique_id: other})
    assert _removed_verdict(two_days).status == "inside"


def test_a_window_in_which_nothing_was_measured_shows_nothing_about_a_removed_model():
    # Snowflake's cost views lag by hours: an empty window is not a quiet one.
    assert _removed_verdict(History(window_days=7)).status == "no data"


def test_a_removed_model_with_runs_not_attributed_yet_is_no_data():
    other = _cost("model.p.other", "WH", "XSMALL")
    after = History(window_days=7, models={other.unique_id: other}, pending={"model.p.m": 3})
    assert _removed_verdict(after).status == "no data"


def test_verify_says_nothing_could_be_checked_when_only_a_removal_is_too_early():
    from snowgate.verify import compare, render_markdown

    uid = "model.p.m"
    before = _history(_cost(uid, "WH", "XSMALL"))
    after = History(window_days=1 / 24)
    verdicts = compare(_removal_forecast(uid, -1.0), before, after)
    text = render_markdown(verdicts, 3.0, "2026-12-13 18:40 UTC", before, after)
    assert "**No forecast could be checked yet.**" in text
    assert "30 days before and 1 hour after the merge" in text
    assert "too early to tell that it stopped" in text


def test_a_removed_model_that_still_runs_is_above():
    from snowgate.verify import compare

    uid = "model.p.m"
    history = _history(_cost(uid, "WH", "XSMALL"))
    (verdict,) = compare(_removal_forecast(uid, -1.0), history, history)
    assert verdict.status == "above"


# --- the CSV route: files differ, the history must not -----------------------------------

_CSV_COLUMNS = ["node_id", "query_id", "start_time", "end_time", "bytes_scanned", "credits"]
_CSV_STARTS = [  # two runs of one model, a day apart (UTC)
    datetime(2026, 12, 1, 14, 0, 0, 250000, tzinfo=timezone.utc),
    datetime(2026, 12, 2, 14, 0, 0, 250000, tzinfo=timezone.utc),
]


def _write_export(
    path, stamp, header=str.upper, encoding="utf-8", eol="\n", quoting=csv.QUOTE_MINIMAL
):
    with open(path, "w", newline="", encoding=encoding) as fh:
        writer = csv.writer(fh, lineterminator=eol, quoting=quoting)
        writer.writerow([header(c) for c in _CSV_COLUMNS])
        for i, start in enumerate(_CSV_STARTS):
            end = start + timedelta(seconds=90)
            writer.writerow(["model.p.f", f"q{i}", stamp(start), stamp(end), "1000", "0.5"])


def _utc_z(t: datetime) -> str:
    return t.strftime("%Y-%m-%d %H:%M:%S.") + f"{t.microsecond // 1000:03d} Z"


def _with_offset(t: datetime) -> str:  # Snowflake's default output for TIMESTAMP_LTZ
    local = t.astimezone(timezone(timedelta(hours=-8)))
    return local.strftime("%Y-%m-%d %H:%M:%S.") + f"{t.microsecond // 1000:03d} -0800"


@pytest.mark.parametrize(
    "options",
    [
        {"stamp": _utc_z},
        {"stamp": _with_offset},
        {
            "stamp": datetime.isoformat,
            "header": str.lower,
            "encoding": "utf-8-sig",
            "eol": "\r\n",
            "quoting": csv.QUOTE_ALL,
        },
    ],
    ids=["utc-z", "offset", "iso-lowercase-bom-crlf-quoted"],
)
def test_exports_that_differ_in_form_give_the_same_history(tmp_path, options):
    # Run on 6,395 real rows from the test account in these three forms: each gave the
    # history the connector gives. This keeps the forms working on two rows.
    path, out = tmp_path / "export.csv", tmp_path / "h.json"
    _write_export(path, **options)
    assert cli.main(["history", "--from-csv", str(path), "--days", "30", "--output", str(out)]) == 0
    model = json.loads(out.read_text(encoding="utf-8"))["models"]["model.p.f"]
    assert model["runs"] == 2
    assert model["credits_per_run"] == pytest.approx(0.5)


def test_a_csv_saved_by_a_spreadsheet_says_what_happened(tmp_path, capsys):
    # Seen: "snowgate: error: ValueError: unrecognized timestamp: '12/10/2026 23:59'".
    path, out = tmp_path / "export.csv", tmp_path / "h.json"
    _write_export(path, stamp=lambda t: t.strftime("%m/%d/%Y %H:%M"))
    code = cli.main(["history", "--from-csv", str(path), "--output", str(out)])
    err = capsys.readouterr().err
    assert code == cli.EXIT_ERROR and not out.exists()
    assert "line 2: START_TIME is '12/01/2026 14:00'" in err
    assert "use the file as Snowsight downloaded it" in err


# --- a large account: the history rows are streamed, never all in memory at once ------
# Measured on a million-row export (250 MB): holding the rows as a list next to the
# aggregation's own records peaked at 2.6 GB; streamed, 0.7 GB.


def _record_rows(monkeypatch):
    seen = []
    aggregate = cli.aggregate

    def recording(rows, **kwargs):
        seen.append(rows)
        return aggregate(rows, **kwargs)

    monkeypatch.setattr(cli, "aggregate", recording)
    return seen


@pytest.mark.parametrize(
    "window",
    [["--days", "30"], ["--since", "2026-12-01 00:00:00", "--until", "2026-12-31 00:00:00"]],
)
def test_history_from_csv_streams_its_rows(tmp_path, monkeypatch, window):
    seen = _record_rows(monkeypatch)
    path, out = tmp_path / "export.csv", tmp_path / "h.json"
    _write_export(path, _utc_z)
    assert cli.main(["history", "--from-csv", str(path), *window, "--output", str(out)]) == 0
    assert json.loads(out.read_text(encoding="utf-8"))["models"]["model.p.f"]["runs"] == 2
    assert not isinstance(seen[0], (list, tuple))


class _Cursor:
    description = [("NODE_ID",), ("START_TIME",), ("END_TIME",), ("CREDITS",)]

    def __init__(self, log):
        self.log = log

    def execute(self, sql):
        self.log.append("execute")

    def fetchall(self):
        raise AssertionError("fetchall holds every row of the account's history at once")

    def __iter__(self):
        for start in _CSV_STARTS:
            self.log.append("row")
            yield ("model.p.f", start, start + timedelta(seconds=90), 0.5)


class _Connection:
    def __init__(self):
        self.log = []

    def cursor(self):
        return _Cursor(self.log)

    def close(self):
        self.log.append("close")


def test_history_from_snowflake_streams_its_rows_and_closes_the_connection(monkeypatch):
    connection = _Connection()
    monkeypatch.setattr(cli, "snowflake_connection", lambda: connection)
    rows = cli._snowflake_history_rows("select 1")
    assert connection.log == []  # nothing runs until a row is asked for
    first = next(rows)
    assert first["node_id"] == "model.p.f" and connection.log == ["execute", "row"]
    assert len(list(rows)) == len(_CSV_STARTS) - 1
    assert connection.log[-1] == "close"


def test_the_connection_closes_when_reading_stops_early(monkeypatch):
    connection = _Connection()
    monkeypatch.setattr(cli, "snowflake_connection", lambda: connection)
    rows = cli._snowflake_history_rows("select 1")
    next(rows)
    rows.close()
    assert connection.log[-1] == "close"


def test_a_csv_is_read_one_row_at_a_time(tmp_path):
    from snowgate.history import iter_csv

    path = tmp_path / "export.csv"
    path.write_text(
        "NODE_ID,START_TIME,END_TIME\n"
        "model.p.a,2026-12-01 14:00:00,2026-12-01 14:01:00\n"
        "model.p.b,12/01/2026 14:00,12/01/2026 14:01\n",
        encoding="utf-8",
    )
    rows = iter_csv(path, require=("node_id",), timestamps=("start_time",))
    assert next(rows)["node_id"] == "model.p.a"  # the bad line 3 has not been read yet
    with pytest.raises(ValueError, match="line 3: START_TIME"):
        next(rows)
