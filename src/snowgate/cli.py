"""Command line: `snowgate check`, `history`, `sql history`, `audit`, `verify`, `doctor`."""

from __future__ import annotations

import argparse
import json
import os
import sys
import warnings
from collections.abc import Iterable, Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import __version__
from .estimate import Estimator, estimate_all, totals
from .explain import Explainer, FileExplainer, NullExplainer, SnowflakeExplainer
from .history import (
    aggregate,
    dynamic_sql,
    dynamic_tables_from_rows,
    history_sql,
    iter_csv,
    load_history,
    parse_ts,
    rows_from_csv,
    warehouse_sql,
    warehouses_from_rows,
    window_days_between,
)
from .manifest import diff_manifests, load_manifest
from .report import evaluate_gate, render_json, render_markdown
from .rules import normalize_size, run_rules

EXIT_OK, EXIT_GATE, EXIT_USAGE, EXIT_ERROR = 0, 1, 2, 3


class UsageError(Exception):
    """snowgate was called wrongly: the message is printed and the exit code is 2.
    Use it, never SystemExit with a message: Python exits 1 for that, which is the
    gate-failed code (a test keeps SystemExit out of the commands)."""


def _env_float(name: str, default: float) -> float:
    value = os.environ.get(name)
    return float(value) if value else default


def snowflake_connection():
    """Connect with SNOWFLAKE_* environment variables (password or key-pair auth)."""
    # The variables first: that check needs no connector, so the message (and its test)
    # is the same whether or not the optional extra is installed.
    key_path = os.environ.get("SNOWFLAKE_PRIVATE_KEY_PATH")
    wanted = ["SNOWFLAKE_ACCOUNT", "SNOWFLAKE_USER"] + ([] if key_path else ["SNOWFLAKE_PASSWORD"])
    missing = [name for name in wanted if not os.environ.get(name)]
    if missing:
        raise RuntimeError(
            f"{', '.join(missing)} not set. snowgate connects with SNOWFLAKE_ACCOUNT, "
            "SNOWFLAKE_USER and SNOWFLAKE_PRIVATE_KEY_PATH (or SNOWFLAKE_PASSWORD); "
            "see docs/snowflake-setup.md."
        )
    try:
        import snowflake.connector  # type: ignore[import-not-found]
    except ImportError as exc:
        raise RuntimeError(
            "snowflake-connector-python is not installed: pip install 'snowgate[snowflake]'"
        ) from exc
    params = {
        "account": os.environ["SNOWFLAKE_ACCOUNT"],
        "user": os.environ["SNOWFLAKE_USER"],
        "role": os.environ.get("SNOWFLAKE_ROLE"),
        "warehouse": os.environ.get("SNOWFLAKE_WAREHOUSE"),
        "session_parameters": {"QUERY_TAG": "snowgate"},
    }
    if key_path:
        params["private_key_file"] = key_path
        if os.environ.get("SNOWFLAKE_PRIVATE_KEY_PASSPHRASE"):
            params["private_key_file_pwd"] = os.environ["SNOWFLAKE_PRIVATE_KEY_PASSPHRASE"]
    else:
        params["password"] = os.environ["SNOWFLAKE_PASSWORD"]
    try:
        with warnings.catch_warnings():
            # connector 5.x warns on every connect about a logout default snowgate does not
            # depend on (it runs no async queries); keep CI logs readable.
            warnings.filterwarnings(
                "ignore", message=".*enable_server_session_keep_alive_auto_detection.*"
            )
            return snowflake.connector.connect(**{k: v for k, v in params.items() if v is not None})
    except Exception as exc:
        raise RuntimeError(_login_hint(str(exc), bool(key_path))) from exc


def _login_hint(error: str, key_pair: bool) -> str:
    if key_pair and "JWT token is invalid" in error:
        return (
            f"{error}\nHint: check that the public key is set on this user "
            "(DESC USER <name>, property RSA_PUBLIC_KEY_FP) and that SNOWFLAKE_USER and "
            "SNOWFLAKE_ACCOUNT match it. See docs/snowflake-setup.md."
        )
    return error


def _parse_sizes(pairs: list[str]) -> dict[str, str]:
    sizes: dict[str, str] = {}
    for pair in pairs:
        name, _, size = pair.partition("=")
        if not name or not normalize_size(size):
            raise UsageError(
                f"--warehouse-size expects NAME=SIZE (e.g. TRANSFORM_WH=MEDIUM), got {pair!r}"
            )
        sizes[name.strip()] = size.strip()
    return sizes


def cmd_check(args: argparse.Namespace) -> int:
    base = load_manifest(args.base)
    head = load_manifest(args.head)
    changes = diff_manifests(base, head)
    history = load_history(args.history) if args.history else None
    sizes = _parse_sizes(args.warehouse_size or [])

    explainer: Explainer = NullExplainer()
    connection = None
    if args.explain_file:
        explainer = FileExplainer(args.explain_file)
    elif args.snowflake:
        connection = snowflake_connection()
        explainer = SnowflakeExplainer(connection)

    notes: list[str] = []
    try:
        builds = None
        if args.ci_run_results:
            from .ci import measure

            builds, notes = measure(args.ci_run_results, connection)
        estimator = Estimator(history, explainer, sizes, peers=base, ci=builds)
        estimates = estimate_all(changes, estimator)
        downstream, downstream_notes = estimator.downstream(base, head, changes)
        estimates += downstream
        notes += downstream_notes
    finally:
        if connection is not None:
            connection.close()

    findings = run_rules(changes, sizes, history)
    tot = totals(estimates)
    fail_on = {s.strip() for s in (args.fail_on or "").split(",") if s.strip()}
    bad = fail_on - {"high", "medium", "info"}
    if bad:
        print(f"--fail-on: unknown severity {sorted(bad)}", file=sys.stderr)
        return EXIT_USAGE
    gate = evaluate_gate(
        tot,
        findings,
        args.credit_price,
        args.fail_above,
        fail_on,
        args.gate_on,
        args.fail_on_unsized,
    )
    errors = explainer.errors if isinstance(explainer, SnowflakeExplainer) else None

    markdown = render_markdown(
        estimates,
        findings,
        tot,
        args.credit_price,
        history,
        gate,
        errors,
        notes,
        explain_used=not isinstance(explainer, NullExplainer),
    )
    output = (
        render_json(estimates, findings, tot, args.credit_price, gate)
        if args.format == "json"
        else markdown
    )
    if args.output:
        Path(args.output).write_text(output, encoding="utf-8", newline="")
    else:
        sys.stdout.write(output)
    if args.json_output:
        forecast = render_json(estimates, findings, tot, args.credit_price, gate)
        Path(args.json_output).write_text(forecast, encoding="utf-8", newline="")

    if args.github_comment:
        from .github import GitHubClient, pr_number_from_event

        token = os.environ.get("GITHUB_TOKEN")
        repo = os.environ.get("GITHUB_REPOSITORY")
        pr = pr_number_from_event()
        if token and repo and pr:
            client = GitHubClient(token, os.environ.get("GITHUB_API_URL", "https://api.github.com"))
            try:
                action = client.upsert_report(repo, pr, markdown)
            except OSError as exc:  # urllib's HTTPError and URLError are OSErrors
                # The forecast and the gate do not depend on the comment: a token that
                # cannot write (every pull request from a fork) must not fail the check.
                _warn(comment_failure(exc))
                # An HTTPError holds the response open: Python 3.14 reports one that is
                # dropped without being closed.
                close = getattr(exc, "close", None)
                if close is not None:
                    close()
            else:
                print(f"snowgate: PR comment {action} on {repo}#{pr}", file=sys.stderr)
        else:
            print(
                "snowgate: --github-comment needs GITHUB_TOKEN, GITHUB_REPOSITORY and a "
                "pull_request event; skipped.",
                file=sys.stderr,
            )

    return EXIT_GATE if gate.failed else EXIT_OK


def comment_failure(exc: OSError) -> str:
    """Why the PR comment could not be posted, and what fixes it."""
    code = getattr(exc, "code", None)
    if code in (401, 403, 404):
        return (
            f"could not post the PR comment (HTTP {code}): the token may not write to "
            "pull requests. Give the job `permissions: pull-requests: write`; pull requests "
            "from forks always get a read-only token. The report and the gate are unaffected."
        )
    detail = f"HTTP {code}" if code else str(getattr(exc, "reason", exc))
    return f"could not post the PR comment ({detail}). The report and the gate are unaffected."


def _warn(message: str) -> None:
    print(f"snowgate: warning: {message}", file=sys.stderr)
    if os.environ.get("GITHUB_ACTIONS") == "true":
        # A workflow command: shows as a warning annotation on the run. On stderr, so a
        # report written to stdout stays clean.
        print(f"::warning title=snowgate::{message}", file=sys.stderr)


def _window(args: argparse.Namespace):
    """(since, until, window_days) from --since/--until, or (None, None, --days)."""
    since = getattr(args, "since", None)
    until = getattr(args, "until", None)
    if since is None and until is None:
        return None, None, float(args.days)
    if since is None or until is None:
        raise UsageError("--since and --until go together")
    start, end = parse_ts(since), parse_ts(until)
    if end <= start:
        raise UsageError("--until must be after --since")
    return start, end, window_days_between(start, end)


def _snowflake_history_rows(sql: str) -> Iterator[dict]:
    """Rows of a query, one at a time. The connection opens when the first row is asked
    for and closes after the last: the history of a large account is millions of rows,
    and `aggregate` keeps only its own record of each."""
    connection = snowflake_connection()
    try:
        cursor = connection.cursor()
        cursor.execute(sql)
        names = [d[0].lower() for d in cursor.description]
        for r in cursor:
            yield dict(zip(names, r, strict=True))
    finally:
        connection.close()


def cmd_history(args: argparse.Namespace) -> int:
    generated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    since, until, days = _window(args)
    if args.from_csv:
        rows: Iterable[dict] = iter_csv(
            args.from_csv,
            require=("node_id", "start_time", "end_time"),
            timestamps=("start_time", "end_time"),
        )
        if since is not None:
            rows = (r for r in rows if since <= parse_ts(r["start_time"]) < until)
    else:
        rows = _snowflake_history_rows(history_sql(args.days, since, until))
    history = aggregate(rows, window_days=days, generated_at=generated)
    if args.warehouses_csv:
        history.warehouses = warehouses_from_rows(
            rows_from_csv(args.warehouses_csv, require=("warehouse_name",))
        )
    elif not args.from_csv:
        try:
            wh_rows = _snowflake_history_rows(warehouse_sql(args.days, since, until))
            history.warehouses = warehouses_from_rows(wh_rows)
        except Exception as exc:  # noqa: BLE001 - optional evidence; the history still works
            print(
                "snowgate: warning: could not read warehouse sessions "
                f"(WAREHOUSE_EVENTS_HISTORY): {str(exc).splitlines()[0]}. Idle time of a "
                "model moved to an unused warehouse will not be sized.",
                file=sys.stderr,
            )
    if args.dynamic_csv:
        history.dynamic_tables = dynamic_tables_from_rows(
            rows_from_csv(args.dynamic_csv, require=("qualified_name",))
        )
    elif not args.from_csv:
        try:
            dt_rows = _snowflake_history_rows(dynamic_sql(args.days, since, until))
            history.dynamic_tables = dynamic_tables_from_rows(dt_rows)
        except Exception as exc:  # noqa: BLE001 - optional evidence, as above
            print(
                "snowgate: warning: could not read dynamic-table refreshes "
                f"(DYNAMIC_TABLE_REFRESH_HISTORY): {str(exc).splitlines()[0]}. Dynamic "
                "tables will not be sized.",
                file=sys.stderr,
            )
    Path(args.output).write_text(history.to_json(), encoding="utf-8", newline="")
    print(
        f"snowgate: {len(history.models)} models, {sum(m.runs for m in history.models.values())} "
        f"runs over {days:g} days -> {args.output}",
        file=sys.stderr,
    )
    if history.pending:
        left_out = sum(history.pending.values())
        print(
            f"snowgate: warning: {left_out} run(s) of {len(history.pending)} model(s) have no "
            "credit attribution yet (Snowflake lags by up to about 8 hours); they are left "
            "out of cost averages, not counted as free.",
            file=sys.stderr,
        )
    return EXIT_OK


def cmd_sql(args: argparse.Namespace) -> int:
    since, until, _ = _window(args)
    query = {"warehouses": warehouse_sql, "dynamic-tables": dynamic_sql}.get(
        args.which, history_sql
    )
    print(query(args.days, since, until))
    return EXIT_OK


def cmd_audit(args: argparse.Namespace) -> int:
    from .audit import render_audit_json, render_audit_markdown, run_audit

    models = load_manifest(args.manifest)
    history = load_history(args.history) if args.history else None
    result = run_audit(models, history, args.credit_price, top_n=args.top)
    output = render_audit_json(result) if args.format == "json" else render_audit_markdown(result)
    if args.output:
        Path(args.output).write_text(output, encoding="utf-8", newline="")
    else:
        sys.stdout.write(output)
    return EXIT_OK


def cmd_verify(args: argparse.Namespace) -> int:
    from .verify import compare
    from .verify import render_json as verify_json
    from .verify import render_markdown as verify_markdown

    forecast = json.loads(Path(args.forecast).read_text(encoding="utf-8"))
    if "estimates" not in forecast:
        print("--forecast: not a JSON report from `snowgate check`", file=sys.stderr)
        return EXIT_USAGE
    try:
        merged = parse_ts(args.merged_at)
    except ValueError:
        print("--merged-at: use a timestamp like '2026-12-01 14:00:00 +0000'", file=sys.stderr)
        return EXIT_USAGE
    price = args.credit_price if args.credit_price is not None else forecast.get("credit_price")
    price = float(price if price is not None else 3.0)
    if args.snowflake:
        now = datetime.now(timezone.utc)
        window = timedelta(days=args.days)
        after_end = min(merged + window, now)
        if after_end - merged < timedelta(hours=1):
            print("verify: less than an hour has passed since the merge", file=sys.stderr)
            return EXIT_USAGE
        generated = now.strftime("%Y-%m-%d %H:%M UTC")
        histories = []
        for start, end in ((merged - window, merged), (merged, after_end)):
            rows = _snowflake_history_rows(history_sql(args.days, start, end))
            histories.append(
                aggregate(rows, window_days=window_days_between(start, end), generated_at=generated)
            )
        before, after = histories
    else:
        if not (args.before and args.after):
            print("verify: give --snowflake, or both --before and --after", file=sys.stderr)
            return EXIT_USAGE
        before, after = load_history(args.before), load_history(args.after)
    verdicts = compare(forecast, before, after)
    merged_text = merged.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    output = (
        verify_json(verdicts, price, merged_text)
        if args.format == "json"
        else verify_markdown(verdicts, price, merged_text, before, after)
    )
    if args.output:
        Path(args.output).write_text(output, encoding="utf-8", newline="")
    else:
        sys.stdout.write(output)
    return EXIT_OK


def cmd_doctor(args: argparse.Namespace) -> int:
    from .doctor import FAIL, Check, render, run_checks

    manifest = load_manifest(args.manifest) if args.manifest else None
    try:
        connection = snowflake_connection()
    except RuntimeError as exc:
        problem, _, hint = str(exc).partition("\n")
        checks = [Check("Connection", FAIL, problem, hint.removeprefix("Hint: "))]
    else:
        try:
            checks = run_checks(connection, manifest, args.days)
        finally:
            connection.close()
    sys.stdout.write(render(checks, manifest is not None))
    return EXIT_ERROR if any(c.status == FAIL for c in checks) else EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="snowgate", description="Snowflake cost forecast for dbt pull requests."
    )
    parser.add_argument("--version", action="version", version=f"snowgate {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    check = sub.add_parser("check", help="Compare two manifests and estimate the cost change.")
    check.add_argument("--base", required=True, help="manifest.json of the target branch (prod)")
    check.add_argument("--head", required=True, help="manifest.json of the pull request")
    check.add_argument("--history", help="cost history JSON from `snowgate history`")
    group = check.add_mutually_exclusive_group()
    group.add_argument("--snowflake", action="store_true", help="run EXPLAIN on Snowflake")
    group.add_argument("--explain-file", help="bytes per model from a JSON file")
    check.add_argument(
        "--ci-run-results",
        help="run_results.json of this pull request's CI build (dbt build of the changed "
        "models): prices them from their measured execution time; with --snowflake the "
        "time comes from the query history, else from dbt's own timing",
    )
    check.add_argument(
        "--credit-price",
        type=float,
        default=_env_float("SNOWGATE_CREDIT_PRICE", 3.0),
        help="USD per credit (default 3.00 or $SNOWGATE_CREDIT_PRICE)",
    )
    check.add_argument(
        "--warehouse-size",
        action="append",
        metavar="NAME=SIZE",
        help="size of a warehouse named in model configs (repeatable)",
    )
    check.add_argument("--fail-above", type=float, help="fail if the estimate exceeds USD/month")
    check.add_argument(
        "--gate-on",
        choices=("point", "high"),
        default="point",
        help="what --fail-above compares: the estimate (default) or the top of its range",
    )
    check.add_argument(
        "--fail-on-unsized",
        action="store_true",
        help="fail when any change could not be sized or its forecast is only a lower "
        "bound (otherwise the report says how many of each)",
    )
    check.add_argument("--fail-on", help="fail on findings of these severities, e.g. high")
    check.add_argument("--format", choices=("markdown", "json"), default="markdown")
    check.add_argument("--output", help="write the report here instead of stdout")
    check.add_argument(
        "--json-output",
        help="also write the JSON report here (keep it for `snowgate verify` after merge)",
    )
    check.add_argument(
        "--github-comment", action="store_true", help="post or update the PR comment"
    )
    check.set_defaults(func=cmd_check)

    hist = sub.add_parser("history", help="Build the cost history file.")
    src = hist.add_mutually_exclusive_group(required=True)
    src.add_argument("--snowflake", action="store_true", help="query ACCOUNT_USAGE directly")
    src.add_argument("--from-csv", help="CSV export of `snowgate sql history` from Snowsight")
    hist.add_argument("--days", type=int, default=30)
    hist.add_argument("--since", help="window start, e.g. '2026-12-01 00:00:00 +0000'")
    hist.add_argument("--until", help="window end (exclusive); use with --since")
    hist.add_argument(
        "--warehouses-csv",
        help="CSV export of `snowgate sql warehouses` (sizes idle time; optional)",
    )
    hist.add_argument(
        "--dynamic-csv",
        help="CSV export of `snowgate sql dynamic-tables` (sizes dynamic tables; optional)",
    )
    hist.add_argument("--output", default="snowgate-history.json")
    hist.set_defaults(func=cmd_history)

    sql = sub.add_parser("sql", help="Print the SQL snowgate runs.")
    sql.add_argument("which", choices=("history", "warehouses", "dynamic-tables"))
    sql.add_argument("--days", type=int, default=30)
    sql.add_argument("--since", help="window start")
    sql.add_argument("--until", help="window end (exclusive)")
    sql.set_defaults(func=cmd_sql)

    audit = sub.add_parser(
        "audit", help="Scan a whole project: top costs, ghost models, risky patterns."
    )
    audit.add_argument("--manifest", required=True, help="manifest.json of the project")
    audit.add_argument("--history", help="cost history JSON from `snowgate history`")
    audit.add_argument(
        "--credit-price",
        type=float,
        default=_env_float("SNOWGATE_CREDIT_PRICE", 3.0),
        help="USD per credit (default 3.00 or $SNOWGATE_CREDIT_PRICE)",
    )
    audit.add_argument("--top", type=int, default=15, help="how many expensive models to list")
    audit.add_argument("--format", choices=("markdown", "json"), default="markdown")
    audit.add_argument("--output", help="write the report here instead of stdout")
    audit.set_defaults(func=cmd_audit)

    ver = sub.add_parser(
        "verify", help="After a merge: compare the saved forecast with the measured cost."
    )
    ver.add_argument("--forecast", required=True, help="JSON report saved by `snowgate check`")
    ver.add_argument("--merged-at", required=True, help="merge time, e.g. '2026-12-01 14:00 +0000'")
    vsrc = ver.add_mutually_exclusive_group()
    vsrc.add_argument(
        "--snowflake", action="store_true", help="measure both windows from ACCOUNT_USAGE"
    )
    vsrc.add_argument("--before", help="history JSON for the window before the merge")
    ver.add_argument("--after", help="history JSON for the window after the merge")
    ver.add_argument("--days", type=int, default=7, help="window length before and after the merge")
    ver.add_argument(
        "--credit-price", type=float, help="USD per credit (default: the forecast's price)"
    )
    ver.add_argument("--format", choices=("markdown", "json"), default="markdown")
    ver.add_argument("--output", help="write the report here instead of stdout")
    ver.set_defaults(func=cmd_verify)

    doctor = sub.add_parser(
        "doctor", help="Check the Snowflake setup: grants, dbt's query comment, EXPLAIN."
    )
    doctor.add_argument(
        "--manifest", help="manifest.json from `dbt compile`: also try EXPLAIN on its models"
    )
    doctor.add_argument(
        "--days", type=int, default=7, help="how far back to look for dbt's queries (default 7)"
    )
    doctor.set_defaults(func=cmd_doctor)
    return parser


def main(argv: list[str] | None = None) -> int:
    # The report contains emoji; Windows consoles default to cp1252.
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except UsageError as exc:
        print(f"snowgate: {exc}", file=sys.stderr)
        return EXIT_USAGE
    except SystemExit:
        raise
    except Exception as exc:  # noqa: BLE001
        # Distinct from EXIT_GATE so CI can tell "expensive PR" from "snowgate broke".
        print(f"snowgate: error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
