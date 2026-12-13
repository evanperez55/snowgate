"""Measure snowgate's forecasts against real Snowflake credits.

Runbook: docs/VALIDATION.md. Needs a Snowflake account (a trial works), the objects from
examples/validation/setup.sql, SNOWFLAKE_* env vars, and:

    uv sync --group validate

Steps (each records its time window in examples/validation/state.json):

    uv run --group validate python scripts/validate.py base --runs 8
    # wait until Snowflake's attribution views catch up (up to several hours)
    uv run --group validate python scripts/validate.py predict
    uv run --group validate python scripts/validate.py pr --runs 8
    # wait again
    uv run --group validate python scripts/validate.py report

`report` writes docs/validation-results.md: predicted vs actual credits per run, per model.

One state file holds one measurement. `base` refuses to start over a finished one (pass
`--label NAME` to keep both, or `--overwrite`), `report` refuses without predictions, and
`predict` refuses once a report has shown the results, unless `--in-sample`, which the
report then states.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROJECT = ROOT / "examples" / "validation"
OVERLAY = PROJECT / "pr"
# Set by configure(): scale 1 is the 15M-row table, scale N an N-times copy (own schemas).
# The suite picks the dbt project: "validation" (3 models) or "benchmark" (one model per
# kind of change, plus unchanged controls).
SCALE = 1
SUITE = "validation"
# benchmark2 on another warehouse (--warehouse NAME=SIZE): (name, size), or None.
WAREHOUSE: tuple[str, str] | None = None
STATE = PROJECT / "state.json"
WORK = PROJECT / "work"
RESULTS = ROOT / "docs" / "validation-results.md"


def configure(
    scale: int,
    suite: str = "validation",
    label: str | None = None,
    warehouse: str | None = None,
) -> None:
    """A label gives a repeat measurement its own state, work files and results; it
    shares the scale's schemas, so run the phases of two labels one after another.

    `warehouse` (NAME=SIZE, benchmark2 only) runs the models that name no warehouse of
    their own on NAME: its own schemas, state, work files and results, so a measurement
    on another warehouse size never mixes with the XSMALL one."""
    global SCALE, SUITE, PROJECT, OVERLAY, STATE, WORK, RESULTS, WAREHOUSE, SIZES
    WAREHOUSE, SIZES = None, list(BASE_SIZES)
    os.environ.pop("SNOWGATE_BENCH_WAREHOUSE", None)
    os.environ.pop("SNOWGATE_BENCH_TAG", None)
    if warehouse:
        from snowgate.rules import normalize_size

        match = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_$]*)=([A-Za-z0-9-]+)", warehouse)
        size = normalize_size(match.group(2)) if match else None
        if suite != "benchmark2" or not match or not size:
            raise SystemExit(
                "--warehouse takes NAME=SIZE (e.g. SNOWGATE_VAL_M=MEDIUM), with --suite benchmark2"
            )
        WAREHOUSE = (match.group(1).upper(), size)
        SIZES += ["--warehouse-size", f"{WAREHOUSE[0]}={size}"]
        os.environ["SNOWGATE_BENCH_WAREHOUSE"] = WAREHOUSE[0]  # read by profiles.yml
        os.environ["SNOWGATE_BENCH_TAG"] = f"_{size}"
    if scale < 1:
        raise SystemExit("--scale must be at least 1")
    if label is not None and not re.fullmatch(r"[a-z0-9][a-z0-9-]*", label):
        raise SystemExit("--label takes lowercase letters, digits and dashes")
    if suite == "benchmark2" and scale != 1:
        raise SystemExit("benchmark2 has one size (TPC-H SF100): leave --scale out")
    SCALE, SUITE = scale, suite  # state_path() reads both
    PROJECT = ROOT / "examples" / suite
    # benchmark2 holds several PRs (prs/<label>), each measured against one base phase.
    named = PROJECT / "prs" / (label or "")
    OVERLAY = named if label and named.is_dir() else PROJECT / "pr"
    STATE = state_path(label)
    suffix = STATE.stem.removeprefix("state")
    WORK = PROJECT / f"work{suffix}"
    RESULTS = ROOT / "docs" / f"{suite}-results{suffix}.md"
    os.environ["SNOWGATE_VAL_SCALE"] = str(scale)  # read by profiles.yml and sources.yml


def state_path(label: str | None) -> Path:
    suffix = "" if SCALE == 1 else f"-x{SCALE}"
    suffix += f"-{WAREHOUSE[1].lower()}" if WAREHOUSE else ""
    suffix += f"-{label}" if label else ""
    return ROOT / "examples" / SUITE / f"state{suffix}.json"


def ensure_source() -> None:
    """Create RAW.ORDERS_X<scale>: <scale> copies of RAW.ORDERS with distinct keys, still
    sorted by date, so pruning behaves the same at a larger size."""
    if SCALE == 1:
        return  # benchmark2's tables come from its own setup.sql
    from snowgate.cli import snowflake_connection

    sql = f"""
        create table if not exists snowgate_val.raw.orders_x{SCALE} as
        select o_orderkey + k.i * 100000000 as o_orderkey, o_custkey, o_orderstatus,
               o_totalprice, o_orderdate, o_orderpriority, o_clerk, o_shippriority, o_comment
        from snowgate_val.raw.orders,
             (select seq4() as i from table(generator(rowcount => {SCALE}))) k
        order by o_orderdate
    """
    conn = snowflake_connection()
    try:
        cur = conn.cursor()
        cur.execute(sql)
        cur.execute(f"select count(*) from snowgate_val.raw.orders_x{SCALE}")
        print(f"raw.orders_x{SCALE}: {cur.fetchone()[0]:,} rows")
    finally:
        conn.close()


BASE_SIZES = [
    *("--warehouse-size", "SNOWGATE_VAL_XS=XSMALL"),
    *("--warehouse-size", "SNOWGATE_VAL_S=SMALL"),
]
SIZES = list(BASE_SIZES)  # configure() adds the --warehouse one


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S +0000")


def load_state() -> dict:
    return json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {}


def save_state(state: dict) -> None:
    STATE.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8", newline="")


def run(cmd: list[str], cwd: Path | None = None) -> None:
    print("+", " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True, cwd=cwd)


def dbt(project: Path, *args: str) -> None:
    # Through the interpreter: Windows application control can block the dbt launcher.
    run(
        [sys.executable, "-m", "dbt.cli.main", *args]
        + ["--project-dir", str(project), "--profiles-dir", str(PROJECT)]
    )


def overlay_models(only: list[str] | None = None) -> list[Path]:
    overlay = sorted((OVERLAY / "models").glob("*.sql"))
    if only:
        missing = set(only) - {src.stem for src in overlay}
        if missing:
            raise SystemExit(f"--only: no PR overlay model named {sorted(missing)}")
        overlay = [src for src in overlay if src.stem in only]
    return overlay


def head_project(only: list[str] | None = None) -> Path:
    """A copy of the validation project with the PR overlay applied: every overlay model,
    or only the models named (a PR with one change, so the warehouse meter shows it).
    Models listed in the overlay's removed.txt are deleted."""
    dest = WORK / "head"
    if dest.exists():
        shutil.rmtree(dest)
    shutil.copytree(
        PROJECT,
        dest,
        ignore=shutil.ignore_patterns("pr", "prs", "work*", "target", "logs", "state*.json"),
    )
    for src in overlay_models(only):
        shutil.copy2(src, dest / "models" / src.name)
    removed = OVERLAY / "removed.txt"
    if removed.exists() and not only:
        for name in removed.read_text(encoding="utf-8").split():
            (dest / "models" / f"{name}.sql").unlink()
    return dest


# Both warehouses auto-suspend after 60 s of idle (examples/validation/setup.sql). Waiting
# longer before and after a measured phase gives each phase its own warehouse sessions,
# so the meter can be read per phase (the role cannot suspend warehouses itself).
SETTLE_SECONDS = 90


def settle() -> None:
    print(f"--- waiting {SETTLE_SECONDS} s for the warehouses to auto-suspend", flush=True)
    time.sleep(SETTLE_SECONDS)


def snowgate(*args: str) -> int:
    cmd = [sys.executable, "-m", "snowgate.cli", *args]
    print("+", " ".join(cmd), flush=True)
    return subprocess.run(cmd, check=False).returncode


def attribution_through() -> datetime | None:
    """End time of the newest QUERY_ATTRIBUTION_HISTORY row. Not a share of queries:
    dbt's bookkeeping statements never get rows (measured 2026-12-05)."""
    from snowgate.cli import snowflake_connection

    conn = snowflake_connection()
    try:
        cur = conn.cursor()
        cur.execute("select max(end_time) from snowflake.account_usage.query_attribution_history")
        (value,) = cur.fetchone()
    finally:
        conn.close()
    return value


def require_attribution(since: str, until: str, force: bool) -> None:
    through = attribution_through()
    stop = datetime.strptime(until, "%Y-%m-%d %H:%M:%S %z")
    print(f"attribution rows through {through}; window ends {until} (from {since})")
    if through is None or through < stop:
        msg = "ACCOUNT_USAGE has not caught up yet (it can lag several hours). Try later."
        if not force:
            raise SystemExit(msg)
        print("WARNING: " + msg + " Continuing because of --force.")


def cmd_base(args: argparse.Namespace) -> None:
    old = load_state()
    if old and not args.overwrite:
        window = old.get("base", {})
        raise SystemExit(
            f"{STATE.name} already holds a measurement (base window {window.get('since')} "
            f"to {window.get('until')}). A new base phase would mix with its PR window and "
            "predictions: pass --label NAME to keep both, or --overwrite to discard it."
        )
    ensure_source()
    # A fresh state: the old PR window and predictions belong to the old base phase. The
    # old file stays until the new phase finishes, so a killed run leaves it whole.
    state: dict = {}
    if args.only:
        state["only"] = args.only
    bootstrap_since = now()
    dbt(PROJECT, "run", "--target", "base", "--full-refresh")  # bootstrap, not measured
    settle()
    since = now()
    for i in range(args.runs):
        print(f"--- base run {i + 1}/{args.runs}")
        dbt(PROJECT, "run", "--target", "base")
    until = now()
    settle()
    state["base"] = {
        "bootstrap_since": bootstrap_since,
        "since": since,
        "until": until,
        "runs": args.runs,
        "settled": SETTLE_SECONDS,
    }
    save_state(state)
    print(f"base window recorded: {state['base']}")


def cmd_adopt_base(args: argparse.Namespace) -> None:
    """Measure this label's PR against a base phase another label already ran (they share
    the base schema): one base phase, several PRs."""
    if load_state() and not args.overwrite:
        raise SystemExit(f"{STATE.name} already holds a measurement: pass --overwrite.")
    source = state_path(args.source or None)
    base = (json.loads(source.read_text(encoding="utf-8")) if source.exists() else {}).get("base")
    if not base:
        raise SystemExit(f"{source.name} has no base phase to adopt.")
    save_state({"base": base, "base_from": source.name})
    print(f"{STATE.name}: base window {base['since']} to {base['until']} from {source.name}")


CI_RESULTS = "ci_run_results.json"
CI_DOWNSTREAM_RESULTS = "ci_downstream_run_results.json"


def with_descendants(head_manifest: Path, changed: list[str]) -> list[str]:
    """The changed models and every model that reads them, directly or not (what dbt's
    `state:modified+` selects), by name."""
    nodes = json.loads(head_manifest.read_text(encoding="utf-8"))["nodes"]
    models = {uid: n for uid, n in nodes.items() if n["resource_type"] == "model"}
    selected = {uid for uid, n in models.items() if n["name"] in changed}
    grew = True
    while grew:
        grew = False
        for uid, n in models.items():
            parents = (n.get("depends_on") or {}).get("nodes") or ()
            if uid not in selected and selected & set(parents):
                selected.add(uid)
                grew = True
    return sorted(models[uid]["name"] for uid in selected)


def runs_incrementally(base_manifest: Path, head_manifest: Path, changed: list[str]) -> list[str]:
    """The changed models production will run incrementally on a table that already
    exists: incremental in the PR, a table or an incremental model before it."""

    def materialized(path: Path) -> dict[str, str]:
        nodes = json.loads(path.read_text(encoding="utf-8"))["nodes"].values()
        return {
            n["name"]: n["config"].get("materialized")
            for n in nodes
            if n["resource_type"] == "model"
        }

    base, head = materialized(base_manifest), materialized(head_manifest)
    return [
        name
        for name in changed
        if head.get(name) == "incremental" and base.get(name) in ("table", "incremental")
    ]


def stale_reads(run_results: Path) -> dict[str, list[str]]:
    """Relations a CI build read from its own schema without having built them in that
    run: {model: [relation, ...]}. A model reads its own relation when it runs
    incrementally; that is not stale.

    The first two rounds of benchmark2 ran without this check: a `dim_customer` ten times
    its size, left in the CI schema by one pull request's build, was read by the builds
    of two later ones (docs/VALIDATION.md, "Benchmark 2, round 2")."""
    from snowgate import ci

    found = ci.stale_reads(json.loads(run_results.read_text(encoding="utf-8")))
    return {uid.rsplit(".", 1)[-1]: rels for uid, rels in found.items()}


def cmd_ci(args: argparse.Namespace) -> None:
    """The PR's CI build: only the changed models, in their own schema, reading every
    other model from the base schema (dbt --defer --favor-state), as a Slim CI job
    should. Its run_results.json is what `snowgate check --ci-run-results` reads.

    Models that production runs incrementally are first cloned from the base schema
    (zero-copy), as dbt recommends for CI, so their build here is an incremental run on
    the existing table: what the first production run after the merge does. Everything
    else builds from scratch. (A PR that both clones and adds a new incremental model
    needs an empty CI schema: nothing here drops a leftover table.)

    With --downstream it also builds every model that reads a changed one, as
    `state:modified+` does, and records that build separately (the "ci-downstream"
    predictions): unchanged models whose inputs changed are priced from it."""
    state = load_state()
    if "base" not in state:
        raise SystemExit(f"{STATE.name} has no base phase: run base (or adopt-base) first.")
    WORK.mkdir(exist_ok=True)
    dbt(PROJECT, "compile", "--target", "base")
    base_state = WORK / "base_state"
    base_state.mkdir(exist_ok=True)
    shutil.copy2(PROJECT / "target" / "manifest.json", base_state / "manifest.json")
    head = head_project(state.get("only"))
    changed = [src.stem for src in overlay_models(state.get("only"))]
    dbt(head, "parse", "--target", "ci")
    built = changed
    if args.downstream:
        built = with_descendants(head / "target" / "manifest.json", changed)
    cloned = runs_incrementally(
        base_state / "manifest.json", head / "target" / "manifest.json", built
    )
    since = now()
    if cloned:
        dbt(
            head,
            *("clone", "--target", "ci", "--full-refresh", "--select", *cloned),
            *("--state", str(base_state)),
        )
    # --favor-state: a model this build does not select is read from the base schema even
    # when the CI schema holds a table of that name. Without it dbt prefers the CI schema,
    # and a table left there by an earlier pull request's build is read instead.
    dbt(
        head,
        *("run", "--target", "ci", *([] if cloned else ["--full-refresh"])),
        *("--select", *built, "--defer", "--favor-state", "--state", str(base_state)),
    )
    stale = stale_reads(head / "target" / "run_results.json")
    if stale:
        raise SystemExit(
            "The CI build read relations in its own schema that it did not build: "
            + "; ".join(f"{model} read {', '.join(rels)}" for model, rels in stale.items())
            + ". Those are leftovers of an earlier build, not what production holds: "
            "this build is not recorded."
        )
    key, results = (
        ("ci_downstream", CI_DOWNSTREAM_RESULTS) if args.downstream else ("ci", CI_RESULTS)
    )
    shutil.copy2(head / "target" / "run_results.json", WORK / results)
    state[key] = {"since": since, "until": now(), "models": built, "cloned": cloned}
    save_state(state)
    print(f"ci build recorded: {state[key]}")


# Each prediction variant is a history window over the base phase:
# - "window": the measured base runs only (no full build: EXPLAIN range path)
# - "with-full-build": also the bootstrap --full-refresh run (measured full-build path)
# - "ci": the measured base runs plus the PR's CI build (when the ci step ran)
# - "ci-downstream": the same, with a CI build that also ran the models downstream
VARIANTS = ("window", "with-full-build")
CI_VARIANTS = {"ci": CI_RESULTS, "ci-downstream": CI_DOWNSTREAM_RESULTS}
TITLES = {
    "window": "History = measured base runs only",
    "with-full-build": "History also includes the first (full) build",
    "ci": "History = measured base runs, plus a CI build of the changed models",
    "ci-downstream": (
        "History = measured base runs, plus a CI build of the changed models and "
        "everything downstream of them"
    ),
}


def variant_since(base: dict, variant: str) -> str:
    if variant == "window" or variant in CI_VARIANTS:
        return base["since"]
    if "bootstrap_since" in base:
        return base["bootstrap_since"]
    # Older state files: the bootstrap ran in the minutes before the measured window.
    since = datetime.strptime(base["since"], "%Y-%m-%d %H:%M:%S %z") - timedelta(minutes=5)
    return since.strftime("%Y-%m-%d %H:%M:%S +0000")


def build_history(since: str, until: str, credits: str, out: Path):
    """History for [since, until). credits="billed" uses QUERY_ATTRIBUTION_HISTORY;
    credits="proxy" uses execution time x the warehouse's credits per second, available
    without attribution lag (Snowflake bills warehouse time; this ignores idle time and
    concurrency)."""
    from snowgate.cli import snowflake_connection
    from snowgate.history import (
        aggregate,
        history_sql,
        parse_ts,
        warehouse_sql,
        warehouses_from_rows,
        window_days_between,
    )
    from snowgate.rules import WAREHOUSE_CREDITS_PER_HOUR, normalize_size

    def fetch(cur, sql: str) -> list[dict]:
        cur.execute(sql)
        names = [d[0].lower() for d in cur.description]
        return [dict(zip(names, r, strict=True)) for r in cur.fetchall()]

    start, stop = parse_ts(since), parse_ts(until)
    conn = snowflake_connection()
    try:
        cur = conn.cursor()
        rows = fetch(cur, history_sql(30, start, stop))
        # Warehouse sessions, as `snowgate history --snowflake` reads them.
        warehouses = warehouses_from_rows(fetch(cur, warehouse_sql(30, start, stop)))
    finally:
        conn.close()
    if credits == "proxy":
        for r in rows:
            rate = WAREHOUSE_CREDITS_PER_HOUR.get(normalize_size(r.get("warehouse_size")) or "", 0)
            r["credits"] = float(r.get("execution_time") or 0) / 1000 * rate / 3600
            r.pop("attribution_through", None)  # proxy credits need no attribution
    history = aggregate(rows, window_days=window_days_between(start, stop), generated_at=now())
    history.warehouses = warehouses
    out.write_text(history.to_json(), encoding="utf-8", newline="")
    if history.pending:
        print(f"WARNING: runs without attribution left out: {history.pending}")
    return history


def score(
    est: dict, base_per_run: float | None, actual_per_run: float | None, runs_per_day: float | None
) -> dict:
    """Predicted vs actual credits per run for one estimate.

    With a baseline, snowgate's monthly change is a factor on the model's measured cost.
    Without one (a new model, view -> table), its monthly figure is spread over the runs
    per day it assumed: here every model runs in every dbt run, so the project's median.
    A model that became a view has no build left: its actual cost per run is 0.
    A lower-bound forecast (`lower_bound`) has no top of range: "inside" is then whether
    the actual is at or above the bottom, and "floor" says so.
    """
    c = est.get("credits_month") if est.get("sized") else None
    base_month = est.get("baseline_credits_month")
    pred = None
    if c and base_month and base_per_run:
        pred = {k: base_per_run * (1 + c[k] / base_month) for k in ("point", "low", "high")}
    elif c and not base_month and runs_per_day:
        pred = {k: c[k] / (runs_per_day * 30) for k in ("point", "low", "high")}
    actual = actual_per_run
    gone = est.get("kind") == "removed" or "-> view" in (est.get("summary") or "")
    if actual is None and gone:
        actual = 0.0
    floor = bool(est.get("lower_bound"))
    out: dict = {"pred": pred, "actual": actual, "ratio": None, "inside": None, "floor": floor}
    if pred is not None and actual is not None:
        out["ratio"] = actual / pred["point"] if pred["point"] else None
        top = float("inf") if floor else pred["high"] + 1e-12
        out["inside"] = pred["low"] - 1e-12 <= actual <= top
    return out


def metering(since: str, until: str) -> list[tuple[str, float, float]]:
    """Metered compute vs credits attributed to queries, per SNOWGATE_VAL warehouse, over
    the whole hours from `since` to `until` (the meter is hourly)."""
    from snowgate.cli import snowflake_connection

    conn = snowflake_connection()
    try:
        cur = conn.cursor()
        cur.execute(
            "select warehouse_name, sum(credits_used_compute), "
            "sum(credits_attributed_compute_queries) "
            "from snowflake.account_usage.warehouse_metering_history "
            "where warehouse_name like 'SNOWGATE_VAL%' "
            f"and start_time >= date_trunc('hour', '{since}'::timestamp_tz) "
            f"and start_time < '{until}'::timestamp_tz "
            "group by 1 order by 1"
        )
        return [(name, float(m or 0), float(a or 0)) for name, m, a in cur.fetchall()]
    finally:
        conn.close()


def tag(credits: str) -> str:
    return "" if credits == "billed" else "-proxy"


def cmd_predict(args: argparse.Namespace) -> None:
    state = load_state()
    if "base" not in state:
        raise SystemExit(f"{STATE.name} has no base phase: run base first.")
    base = state["base"]
    if "reported_at" in state and not args.in_sample:
        raise SystemExit(
            f"A report on this measurement was written at {state['reported_at']}: "
            "predictions made now could be fitted to results already seen. Start a new "
            "measurement (base --label NAME), or pass --in-sample and the report says so."
        )
    if args.credits == "billed":
        require_attribution(variant_since(base, "with-full-build"), base["until"], args.force)
    WORK.mkdir(exist_ok=True)
    # Both sides compile against the base schema, so EXPLAIN reads the real base tables.
    dbt(PROJECT, "compile", "--target", "base")
    base_manifest = WORK / "base_manifest.json"
    shutil.copy2(PROJECT / "target" / "manifest.json", base_manifest)
    head = head_project(state.get("only"))
    dbt(head, "compile", "--target", "base")
    variants = VARIANTS + tuple(v for v, f in CI_VARIANTS.items() if (WORK / f).exists())
    for variant in variants:
        name = f"{variant}{tag(args.credits)}"
        history = WORK / f"history-base-{name}.json"
        build_history(variant_since(base, variant), base["until"], args.credits, history)
        common = [
            "check",
            "--base",
            str(base_manifest),
            "--head",
            str(head / "target" / "manifest.json"),
            "--history",
            str(history),
            "--snowflake",
            *SIZES,
        ]
        if variant in CI_VARIANTS:
            common += ["--ci-run-results", str(WORK / CI_VARIANTS[variant])]
        snowgate(*common, "--format", "json", "--output", str(WORK / f"prediction-{name}.json"))
        snowgate(*common, "--output", str(WORK / f"prediction-{name}.md"))
    state.setdefault("predicted_at", {})[args.credits] = now()
    if "reported_at" in state:
        state["in_sample_at"] = now()
    save_state(state)
    print(f"predictions written to {WORK}")


def cmd_pr(args: argparse.Namespace) -> None:
    state = load_state()
    if "base" not in state:
        raise SystemExit(f"{STATE.name} has no base phase: run base first.")
    if "pr" in state and not args.overwrite:
        raise SystemExit(
            f"{STATE.name} already has a PR window ({state['pr']['since']} to "
            f"{state['pr']['until']}): pass --overwrite to measure it again."
        )
    head = head_project(state.get("only"))
    dbt(head, "run", "--target", "pr", "--full-refresh")  # bootstrap, not measured
    settle()
    since = now()
    for i in range(args.runs):
        print(f"--- pr run {i + 1}/{args.runs}")
        dbt(head, "run", "--target", "pr")
    until = now()
    settle()
    state["pr"] = {"since": since, "until": until, "runs": args.runs, "settled": SETTLE_SECONDS}
    # New PR results nobody has seen yet.
    state.pop("reported_at", None)
    state.pop("in_sample_at", None)
    save_state(state)
    print(f"pr window recorded: {state['pr']}")


def phase_sessions(phase: dict) -> dict:
    """Warehouse sessions that ran during a settled phase's measured runs: they start
    after the bootstrap's session ended and end in the settle wait after the last run."""
    from snowgate.cli import snowflake_connection
    from snowgate.history import parse_ts, warehouse_sql, warehouses_from_rows

    start = parse_ts(phase["since"])
    stop = parse_ts(phase["until"]) + timedelta(seconds=phase["settled"])
    conn = snowflake_connection()
    try:
        cur = conn.cursor()
        cur.execute(warehouse_sql(30, start, stop))
        names = [d[0].lower() for d in cur.description]
        rows = [dict(zip(names, r, strict=True)) for r in cur.fetchall()]
    finally:
        conn.close()
    return warehouses_from_rows(rows)


def phase_meter(state: dict) -> list[str]:
    """What the warehouses billed per dbt run in each phase: session time (resume to
    auto-suspend) x the rate the meter billed per second of session time. This is the bill,
    idle time included; per-model attribution splits it between queries."""
    base, pr = phase_sessions(state["base"]), phase_sessions(state["pr"])
    lines = [
        "",
        "## Warehouse bill per dbt run, by phase",
        "",
        f"Each phase ran on its own warehouse sessions (a {state['pr']['settled']} s wait "
        "before and after it, past the 60 s auto-suspend). Credits = session seconds x the "
        "metered credits per session second in those hours.",
        "",
        "| Warehouse | Base: sessions, s/run, credits/run | PR: sessions, s/run, "
        "credits/run | PR - base, credits/run |",
        "|---|---|---|---|",
    ]
    total = 0.0
    for name in sorted(set(base) | set(pr)):
        cells, per_run = [], []
        for phase, usage in ((state["base"], base.get(name)), (state["pr"], pr.get(name))):
            if usage is None:
                cells.append("not used")
                per_run.append(0.0)
                continue
            rate = (
                usage.metered_credits / usage.metered_up_seconds
                if usage.metered_credits and usage.metered_up_seconds
                else None
            )
            seconds = usage.up_seconds / phase["runs"]
            if rate is None:
                cells.append(f"{usage.sessions}, {seconds:.1f} s, meter not read")
                per_run.append(float("nan"))
                continue
            credits = seconds * rate
            cells.append(f"{usage.sessions}, {seconds:.1f} s, {credits:.5f}")
            per_run.append(credits)
        delta = per_run[1] - per_run[0]
        total += delta
        lines.append(f"| {name} | {cells[0]} | {cells[1]} | {delta:+.5f} |")
    lines.append(f"| All | | | {total:+.5f} |")
    return lines


def cmd_report(args: argparse.Namespace) -> None:
    from snowgate.history import load_history

    state = load_state()
    if "pr" not in state:
        raise SystemExit(f"{STATE.name} has no PR window: run pr first.")
    pr = state["pr"]
    if args.credits not in state.get("predicted_at", {}):
        raise SystemExit(
            f"No {args.credits} predictions recorded for this measurement: run predict "
            "first, so the forecast is fixed before the results are read."
        )
    if args.credits == "billed":
        require_attribution(pr["since"], pr["until"], args.force)
    actual = build_history(
        pr["since"], pr["until"], args.credits, WORK / f"history-pr{tag(args.credits)}.json"
    )
    source = (
        "QUERY_ATTRIBUTION_HISTORY (billed)"
        if args.credits == "billed"
        else "PROXY: execution time x warehouse credits per second, not billed credits"
    )
    data = (
        "TPC-H SF100 (orders 150M rows, lineitem 600M rows)"
        if SUITE == "benchmark2"
        else f"TPC-H orders, {15 * SCALE}M rows"
    )
    warehouses = f"{WAREHOUSE[1]}/SMALL" if WAREHOUSE else "XSMALL/SMALL"
    lines = [
        "# snowgate validation results" + ("" if args.credits == "billed" else " (proxy)"),
        "",
        f"Measured {now()} on a real Snowflake account: {data},",
        f"{warehouses} warehouses. Generated by `scripts/validate.py --suite {SUITE}`.",
        "",
        f"- Base window {state['base']['since']} to {state['base']['until']} "
        f"({state['base']['runs']} runs); PR window {pr['since']} to {pr['until']} "
        f"({pr['runs']} runs).",
        f"- Credits per run: {source}.",
        "- Prediction from base-phase data only (history + EXPLAIN on the base tables), "
        f"made {state['predicted_at'][args.credits]}.",
    ]
    if "in_sample_at" in state:
        lines.append(
            f"- **In-sample:** predictions were re-made {state['in_sample_at']}, after a "
            f"report on these results ({state['reported_at']}). Not a held-out test."
        )
    changed: set[str] = set()
    for variant in (*VARIANTS, *CI_VARIANTS):
        name = f"{variant}{tag(args.credits)}"
        if not (WORK / f"prediction-{name}.json").exists():
            continue  # no ci step in this measurement
        base_hist = load_history(WORK / f"history-base-{name}.json")
        prediction = json.loads((WORK / f"prediction-{name}.json").read_text(encoding="utf-8"))
        lines += [
            "",
            f"## {TITLES[variant]}",
            "",
            "| Model | Change | Base credits/run | Predicted credits/run (range) | "
            "Actual credits/run | Actual / predicted | In range |",
            "|---|---|---|---|---|---|---|",
        ]
        runs = base_hist.median_runs_per_day()
        # Controls are the models the PR did not touch, whether or not a CI build made
        # snowgate price one of them as downstream of a change.
        changed |= {e["unique_id"] for e in prediction["estimates"] if e["kind"] != "downstream"}
        for est in prediction["estimates"]:
            uid = est["unique_id"]
            b, a = base_hist.get(uid), actual.get(uid)
            r = score(est, b.credits_per_run if b else None, a.credits_per_run if a else None, runs)
            p, actual_cpr, ratio = r["pred"], r["actual"], r["ratio"]
            base_cell = f"{b.credits_per_run:.5f}" if b else "none"
            if not p:
                pred_cell = "not sized"
            elif r["floor"]:
                pred_cell = f"{p['point']:.5f} or higher ({p['low']:.5f} and up)"
            else:
                pred_cell = f"{p['point']:.5f} ({p['low']:.5f} to {p['high']:.5f})"
            actual_cell = "n/a" if actual_cpr is None else f"{actual_cpr:.5f}"
            ratio_cell = "" if ratio is None else f"{ratio:.2f}"
            inside_cell = "" if r["inside"] is None else ("yes" if r["inside"] else "NO")
            if r["floor"] and r["inside"]:
                inside_cell = "lower bound"
            lines.append(
                f"| `{est['name']}` | {est['summary']} | {base_cell} | {pred_cell} | "
                f"{actual_cell} | {ratio_cell} | {inside_cell} |"
            )

    # Unchanged models: how much a model's cost moves between the two phases by itself.
    base_window = load_history(WORK / f"history-base-window{tag(args.credits)}.json")
    controls = sorted(set(base_window.models) & set(actual.models) - changed)
    if controls:
        lines += [
            "",
            "## Unchanged models (controls)",
            "",
            "| Model | Base credits/run | PR credits/run | PR / base |",
            "|---|---|---|---|",
        ]
        for uid in controls:
            b, a = base_window.models[uid], actual.models[uid]
            ratio = a.credits_per_run / b.credits_per_run if b.credits_per_run else float("nan")
            lines.append(
                f"| `{uid.rsplit('.', 1)[-1]}` | {b.credits_per_run:.5f} | "
                f"{a.credits_per_run:.5f} | {ratio:.2f} |"
            )

    if args.credits == "billed":
        start = state["base"].get("bootstrap_since", state["base"]["since"])
        lines += [
            "",
            "## Warehouse meter vs query attribution",
            "",
            f"Whole hours from {start} to {pr['until']}: both phases, and anything else",
            "that ran on these warehouses in those hours. Attribution leaves out idle time.",
            "",
            "| Warehouse | Metered compute credits | Attributed to queries | Share attributed |",
            "|---|---|---|---|",
        ]
        for name, metered, attributed in metering(start, pr["until"]):
            share = f"{attributed / metered:.0%}" if metered else "n/a"
            lines.append(f"| {name} | {metered:.3f} | {attributed:.3f} | {share} |")
        if state["base"].get("settled") and pr.get("settled"):
            lines += phase_meter(state)

    lines += ["", f"Raw files: examples/{SUITE}/{WORK.name}/ (not committed).", ""]
    out = RESULTS.with_name(RESULTS.stem + tag(args.credits) + RESULTS.suffix)
    out.write_text("\n".join(lines), encoding="utf-8", newline="")
    state.setdefault("reported_at", now())
    save_state(state)
    print("\n".join(lines))
    print(f"written: {out}")


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument(
        "--scale", type=int, default=1, help="1 = 15M orders; N = an N-times copy (own schemas)"
    )
    parser.add_argument(
        "--suite",
        choices=("validation", "benchmark", "benchmark2"),
        default="validation",
        help="validation = the 3-model project; benchmark = one model per kind of change; "
        "benchmark2 = 16 models, several PRs (--label a, b, ...) against one base phase",
    )
    parser.add_argument(
        "--label",
        help="a repeat measurement at the same scale: its own state, work files and results",
    )
    parser.add_argument(
        "--warehouse",
        metavar="NAME=SIZE",
        help="benchmark2 only: run the models that name no warehouse on this one (e.g. "
        "SNOWGATE_VAL_M=MEDIUM), in its own schemas, with its own state and results",
    )
    sub = parser.add_subparsers(dest="step", required=True)
    for name, func in (("base", cmd_base), ("pr", cmd_pr)):
        p = sub.add_parser(name)
        p.add_argument("--runs", type=int, default=8)
        p.add_argument(
            "--overwrite", action="store_true", help="discard the phase already recorded"
        )
        if name == "base":
            p.add_argument(
                "--only",
                nargs="+",
                metavar="MODEL",
                help="PR changes only these overlay models (kept for predict and pr)",
            )
        p.set_defaults(func=func)
    p = sub.add_parser("adopt-base", help="reuse the base phase of another label")
    p.add_argument("--from", dest="source", default="", help="label to copy from (default: none)")
    p.add_argument("--overwrite", action="store_true")
    p.set_defaults(func=cmd_adopt_base)
    p = sub.add_parser("ci", help="CI build of the changed models (for --ci-run-results)")
    p.add_argument(
        "--downstream",
        action="store_true",
        help="also build every model downstream of a change; recorded as a second build",
    )
    p.set_defaults(func=cmd_ci)
    for name, func in (("predict", cmd_predict), ("report", cmd_report)):
        p = sub.add_parser(name)
        p.add_argument("--force", action="store_true", help="skip the attribution lag check")
        if name == "predict":
            p.add_argument(
                "--in-sample",
                action="store_true",
                help="predict after a report showed the results (the report says so)",
            )
        p.add_argument(
            "--credits",
            choices=("billed", "proxy"),
            default="billed",
            help="billed = QUERY_ATTRIBUTION_HISTORY; proxy = execution time x warehouse rate",
        )
        p.set_defaults(func=func)
    args = parser.parse_args()
    configure(args.scale, args.suite, args.label, args.warehouse)
    args.func(args)


if __name__ == "__main__":
    main()
