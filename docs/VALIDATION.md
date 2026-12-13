# Validating snowgate on a real Snowflake account

Goal: measure how close snowgate's forecasts are to the credits Snowflake actually bills,
before any accuracy claim goes public. Results land in `docs/validation-results.md`.

Commit ids in this document (for example `fc9889b`) are from snowgate's development
history before its first public release. This repository starts at 0.1.0 and does not
contain that history, so the ids cannot be looked up here; they are kept as the record
of which code produced each result.

## What the experiment does

A small dbt project on Snowflake's TPC-H sample data (15M orders, copied once into a
date-sorted table so pruning behaves like a real load-ordered table):

| Model | Base version | PR version | What it tests |
|---|---|---|---|
| `fct_orders` | incremental, reprocesses 30 days | table, full rebuild | Full-rebuild sizing (SG001) |
| `agg_daily_revenue` | group by date | group by date, priority, status + 2 aggregates | EXPLAIN ratio on changed SQL |
| `agg_customer_value` | XSMALL warehouse | SMALL warehouse | Warehouse-size range (SG004) |

1. Build the base version 8 times (after one unmeasured bootstrap run).
2. Wait for `ACCOUNT_USAGE` to catch up, then let snowgate predict the PR version from
   that history plus `EXPLAIN`.
3. Build the PR version 8 times, wait again, and compare predicted vs actual credits per run.

## Steps

### Once (an account admin, about 10 minutes)

1. Create a Snowflake trial at snowflake.com (Enterprise edition, any AWS US region).
2. In a Snowsight worksheet, as `ACCOUNTADMIN`, paste `examples/validation/setup.sql`
   (with your public key filled in) and use **Run All** (Ctrl+Shift+Enter).
3. Set environment variables in the terminal snowgate will run from (user env vars on
   Windows work):
   - `SNOWFLAKE_ACCOUNT` (shown under your name > Account > "Copy account identifier",
     in the `ORG-ACCOUNT` form)
   - `SNOWFLAKE_USER=SNOWGATE_SVC` and `SNOWFLAKE_PRIVATE_KEY_PATH` (the key-only user
     created at the end of `setup.sql`)
   - `SNOWFLAKE_ROLE=SNOWGATE_VAL`, `SNOWFLAKE_WAREHOUSE=SNOWGATE_VAL_XS`

Nothing below needs a password: the scripts read these variables and log in with
the key.

### Then (scripted)

```bash
uv sync --group validate
uv run --group validate python scripts/validate.py base --runs 8
# ACCOUNT_USAGE lags: wait a few hours (the script checks and refuses to run early)
uv run --group validate python scripts/validate.py predict
uv run --group validate python scripts/validate.py pr --runs 8
# wait again
uv run --group validate python scripts/validate.py report
```

`predict` only reads base-phase data (history windows and EXPLAIN on the base tables),
so `pr` can run before it. Both `predict` and `report` take `--credits proxy` to use
execution time x the warehouse's credits per second instead of
`QUERY_ATTRIBUTION_HISTORY`: available within minutes, clearly labeled, and replaced by
billed credits once attribution catches up. Each run compares two history variants: the
measured base runs alone, and the base runs plus the first (full) build.

One state file holds one measurement, and the script keeps it that way:

- `base` and `pr` refuse to replace a phase already recorded. To measure the same scale
  again and keep the first result, add `--label NAME` before the step (its own state,
  work files and results file); `--overwrite` discards the old one instead.
- `report` refuses until `predict` has run, so every forecast is fixed before the
  results are read; the report prints when the predictions were made.
- `predict` refuses after a report has shown the results. `--in-sample` allows it (to
  re-check a changed estimator against known results), and the report then says the
  numbers are not a held-out test.

### Large-table version

Add `--scale 10` before the step (`validate.py --scale 10 base`, and so on) to repeat the
experiment on a 150M-row copy (`RAW.ORDERS_X10`, created on first use) in schemas
`BASE_X10` / `PR_X10`, with its own state file and `docs/validation-results-x10.md`.
Run the phases of the two scales one after another, never at the same time: the history
query separates them by time window, and both use the same model names.

Why: on the 15M-row table, the full `fct_orders` rebuild read 5.9x the bytes of an
incremental run but took only 1.4x the execution time (2026-12-05), because fixed
per-query overhead dominates small queries. Expensive production models are much larger,
so the estimator has to be checked where bytes and time should track more closely.

### Benchmark: one model per kind of change

`--suite benchmark` runs `examples/benchmark` instead (schemas `BENCH_BASE*` /
`BENCH_PR*`, state and work files under `examples/benchmark/`, results in
`docs/benchmark-results*.md`). Same steps and scales:

```bash
uv run --group validate python scripts/validate.py --suite benchmark --scale 10 base
```

| Model | Change in the PR |
|---|---|
| `fct_orders` | incremental -> table |
| `agg_daily_revenue` | adds columns |
| `agg_segment_revenue` | adds a join to the 1.5M-row TPC-H customer table |
| `agg_recent_customers` | adds a filter keeping 1997 on (about a quarter of the dates) |
| `orders_by_priority` | view -> table |
| `agg_order_size` | table -> view |
| `fct_large_orders` | new model |
| `fct_orders_recent` | `is_incremental()` filter deleted (only up to `--scale 10`) |
| `agg_customer_value` | XSMALL -> SMALL, where `agg_status_small` also runs |
| `agg_monthly`, `agg_status_small` | unchanged: controls for phase-to-phase noise |

The report adds the controls and the warehouse meter next to query attribution, per
warehouse, for the hours the phases ran. Nothing else should use the `SNOWGATE_VAL`
warehouses meanwhile; the Snowflake e2e workflow does (it runs on every push).

Each phase waits 90 s before and after its measured runs (past the 60 s auto-suspend),
so base and PR run on separate warehouse sessions and the report adds the warehouse bill
per dbt run, by phase. `base --only MODEL` makes the PR change only the models named, so
the meter shows that one change; the warehouse-move run used
`--only agg_customer_value`.

### Benchmark 2: several pull requests against one base phase

`examples/benchmark2` (16 models on TPC-H SF100; one-time `examples/benchmark2/setup.sql`)
holds its pull requests as overlays, `prs/a` to `prs/h`. One base phase serves them all:

```bash
V="uv run --group validate python scripts/validate.py --suite benchmark2"
$V --label a base --runs 8            # production: 8 runs
$V --label b adopt-base --from a      # every other label reuses that base phase
$V --label b ci --downstream          # CI build: changed models and what reads them
$V --label b ci                       # CI build: changed models only
$V --label b predict                  # forecasts, before the PR phase exists
$V --label b pr --runs 8              # the change as production
$V --label b report                   # once Snowflake's attribution has caught up
```

`predict` needs the base phase's attribution (hours after it ran) and refuses once a
report on that label exists, unless `--in-sample`, which the report then states.

Every label's CI build goes to one schema (`BENCH2_CI`), so tables from earlier builds
stay there. The `ci` step runs `dbt run --defer --favor-state`: a model the build does
not select is read from the base schema even when the CI schema holds a table of that
name. It then reads the build's `run_results.json` and refuses to record a build that
read a CI-schema relation it did not make. Both were added on 2026-12-10, after round 2
showed what a leftover table does ("Benchmark 2, round 2" below).

**On another warehouse size.** The results in this file are from XSMALL and SMALL. To
repeat the benchmark with the default warehouse at another size, an account admin
creates the warehouse once:

```sql
create warehouse if not exists snowgate_val_m warehouse_size = medium
  auto_suspend = 60 auto_resume = true initially_suspended = true;
grant usage on warehouse snowgate_val_m to role snowgate_val;
```

and every step takes `--warehouse SNOWGATE_VAL_M=MEDIUM`. The models that name no
warehouse then run there, in schemas `BENCH2_MEDIUM_*`, with their own state, work
files and results (`docs/benchmark2-results-medium-<label>.md`), so nothing of the
XSMALL measurement is touched. It needs its own base phase. Not run yet: a MEDIUM
warehouse bills four times the credits per hour of XSMALL, and the whole benchmark is
on the order of two hours of intermittent warehouse time.

### Comparing two estimators on one measurement

To test an estimator change on a measurement that already exists, run `predict` with
each version of the code (two checkouts, each with a copy of the state file and work
directory), then `report` in one of them, and:

```bash
uv run python scripts/compare_runs.py --suite benchmark --scale 100 \
    --run before=../snowgate-old --run after=.
```

One table per history variant, with every version's forecast, actual / predicted and
"in range" side by side, and a count per version. It refuses runs of different
measurements, and predictions recorded after the results were read unless they were made
with `predict --in-sample`, which it labels.

## Cost

All on XSMALL/SMALL warehouses with 60-second auto-suspend. Our expectation (not yet
measured) is a few credits in total, well inside a trial's free credits. The report shows
the real credits per run, so the actual cost is known afterwards.

## What counts as a pass

- `fct_orders` (the 10x mistake snowgate exists to catch): actual credits per run inside
  the predicted range, or at least the same order of magnitude.
- `agg_daily_revenue`: direction right (more credits, not fewer).
- `agg_customer_value`: actual inside the [1x, 2x] range.

Whatever the result, it goes into the README as measured, including misses.

## Results (2026-12-05, billed credits)

Tables: `docs/validation-results.md` (15M rows) and `docs/validation-results-x10.md`
(150M rows). Against the criteria above:

- `fct_orders`: **pass** on order of magnitude. Actual 0.37-0.62x of the point
  forecast (too high); inside the range in 3 of 4 cases (both scales, both history
  variants).
- `agg_daily_revenue`: **fail**. EXPLAIN saw no change (it cannot see columns), and the
  billed cost fell to 0.44-0.55x, against the expected direction.
- `agg_customer_value`: **fail**. XSMALL to SMALL billed 2.6x (15M) and 5.9-6.2x
  (150M) the old cost per run, above the [1x, 2x] range.

What explains the misses, as far as measured: per model and warehouse, attributed
credits per hour of execution ranged from 0.8 to 47, against list rates of 1 (XSMALL)
and 2 (SMALL). The highest were `agg_customer_value`'s 1-second queries alone on the
SMALL warehouse (18-47). At a few thousandths of a credit per run, billed cost here does
not track the query's work. Not yet known whether larger models behave better: that is
the next experiment (a bigger scale), not an assumption.

`--credits proxy` (execution time x list rate) put the incremental-to-table forecast
within 1-6% on the same runs (`docs/validation-results*-proxy.md`). Those files show why
a proxy is not evidence: billed credits per run differed from it by more than 10x.

## Results (2026-12-06, 1.5B rows, billed credits)

Table: `docs/validation-results-x100.md` (`--scale 100`: 1.5B orders; base 8 runs on
XSMALL 02:13-02:19 UTC, PR 8 runs 02:21-02:37 UTC; attribution read at 06:24 UTC).

- `fct_orders` (incremental -> table): **pass**. Actual 0.68x of the point forecast with
  base runs only, 0.92x when the history includes the first full build; inside the range
  both ways.
- `agg_daily_revenue` (SQL change adding columns): **pass** at this scale, 0.96-0.98x.
  The 0.44-0.55x at 15M/150M rows looks like small-model noise (0.8-47 credits per
  execution hour there), not a column effect.
- `agg_customer_value` (XSMALL -> SMALL): attributed credits say 0.13x of the forecast,
  a miss low. The warehouse's meter says the opposite, and the meter is the bill:

  | Warehouse, 02:00-03:00 UTC | Metered compute credits | Attributed to queries |
  |---|---|---|
  | SNOWGATE_VAL_S (only this model: 9 runs, the 8 measured plus the PR phase's first build) | 0.438 | 0.009 (2%) |
  | SNOWGATE_VAL_XS (every other model, both phases) | 0.786 | 0.728 (93%) |

  Per run the query ran 2.4x faster on SMALL (9.7 s -> 4.1 s, same 1.94 GB scanned, no
  spilling), so by list price it would cost 0.84x. But SMALL ran nothing else: each run
  resumed it (60-second minimum) and left it idle until auto-suspend (60 s), so a run
  cost 0.438 / 9 = 0.049 credits against 0.005 on XSMALL, about **10x**. Query
  attribution leaves idle time out, so attribution-based history cannot see this cost.

What changed in snowgate (2026-12-06): when no other model in the history runs on the
new warehouse, the range's upper end includes the 60-second resume minimum per run, and
the basis says idle time until auto-suspend comes on top. Here that upper end is 0.033
credits a run, still under the metered 0.049: the idle tail is the larger part, and
snowgate does not know the warehouse's auto-suspend setting yet. The incremental-to-table
and SQL-change forecasts held at this scale; warehouse moves remain the weakest forecast.

Idle time, measured (2026-12-06, read-only queries on this account):
`ACCOUNT_USAGE.WAREHOUSE_EVENTS_HISTORY` logs every resume and suspend. In this PR phase
SMALL ran 8 sessions of 64 s each; the median time from a session's last query to its
suspend was 59.7 s (auto-suspend 60). Session time x list price reproduced the warehouse
meter in every hour times a constant 1.35-1.36: both warehouses are Gen2
(`STANDARD_GEN_2`, AWS), which bills more credits per hour than the list snowgate had
used. snowgate now reads these sessions (`snowgate history`, `snowgate sql warehouses`)
and prices a model alone on a warehouse as whole sessions at the metered rate.
Re-predicted from the base phase (in-sample: the bill was known): 0.045 credits a run,
0.92x of the metered 0.049, and the range's top is 0.045, so still just outside. The base
window held one XSMALL session, whose idle tail was 42 s; with a 30-day history the
median tail here is 59.7 s, which would put the forecast at about 0.0485.

## Benchmark results (2026-12-06, 15M / 45M / 150M / 1.5B rows, billed credits)

Tables: [15M](benchmark-results.md), [45M](benchmark-results-x3.md),
[150M](benchmark-results-x10.md),
[1.5B](benchmark-results-x100.md) (`--suite benchmark`, one model per kind of change,
8 base runs and 8 PR runs at each scale). Every forecast was recorded before the PR
phase's credits could be read; `compare_runs.py` checks that.

Two versions of snowgate predicted each measurement: 0.1.0, and 0.1.0 plus new tables
sized per EXPLAIN byte (written from the 150M misses, so 150M is in-sample for it; 15M,
45M and 1.5B are not). The warehouse-session sizing of 2026-12-06 does not change these
forecasts: the target warehouse also runs `agg_status_small`, so the model is not alone
on it.

Forecasts in range, history = measured base runs only:

| Scale | 0.1.0 | With the new-table fix |
|---|---|---|
| 15M | 6 of 9 | 6 of 9 |
| 45M | 5 of 9 | 7 of 9 |
| 150M | 5 of 9 | 7 of 9 (in-sample) |
| 1.5B | 3 of 8 | 5 of 8 |

Actual / predicted per kind of change, with the fix (in range unless marked):

| Change | 15M | 45M | 150M | 1.5B |
|---|---|---|---|---|
| Incremental -> table (`fct_orders`) | 0.93x | 1.87x | 1.53x | 1.11x |
| SQL adds a filter (`agg_recent_customers`) | 0.56x | 0.66x | 0.80x | 0.96x |
| Table -> view (`agg_order_size`) | 0 | 0 | 0 | 0 |
| New model (`fct_large_orders`) | ~0 billed, **missed** | 0.38x | 0.34x | 0.46x |
| View -> table (`orders_by_priority`) | 0.13x **missed** | 0.27x | 0.38x | 0.92x |
| SQL adds columns (`agg_daily_revenue`) | 1.35x | 1.79x **missed** | 0.87x | 1.66x **missed** |
| SQL adds a join (`agg_segment_revenue`) | 0.86x | 1.14x | 1.34x | 1.55x **missed** |
| `is_incremental()` filter deleted (`fct_orders_recent`) | 2.43x | 2.46x | 5.55x **missed** | not run |
| XSMALL -> SMALL (`agg_customer_value`) | 13.7x **missed** | 14.8x **missed** | 3.52x **missed** | 0.60x **missed** |
| Unchanged controls, PR / base | 0.43-0.47 | 0.36 | 0.22-0.55 | 0.86-1.38 |

What the misses show:

- The new-table fix held out of sample: at 1.5B rows the new model and the view turned
  table billed 0.46x and 0.92x of the forecast (0.1.0: 0.06x and 0.13x); at 45M, 0.38x
  and 0.27x (0.1.0: both under 0.01x). At 15M both
  billed almost nothing, under what attribution resolves.
- Deleted `is_incremental()` filter (`fct_orders_recent`, the model stays incremental):
  the table above is the history-only forecast, sized from EXPLAIN. The bill grew
  0.52x, 0.43x and 1.03x as much as the bytes (15M, 45M, 150M), so at 150M it sat just
  above the range's top. With the first full build in the history, 0.1.0 priced the
  change from that build and missed at every scale: 1.69x, 9.11x and 10.53x (the
  "History also includes the first (full) build" tables). A first build is a CREATE
  TABLE AS; every run now MERGEs the whole source into the table. The estimator now
  ignores full builds for this change and uses EXPLAIN. Re-run through the current code
  on the saved base-phase history and the same byte ratios, that forecast is inside the
  range at all three scales: 1.47x, 2.31x and 4.60x of the point (in-sample: the bills
  were known; the range is not widened, so the history-only 150M miss stays a miss).
- Adding columns or a join: EXPLAIN reports the same bytes (it counts micro-partitions,
  not columns), so the forecast is "no change"; at 1.5B rows the bill rose 1.55-1.66x.
  Unchanged models moved 0.86-1.38x between the two phases at that scale, so part of
  that is noise; at the smaller scales the same changes stayed in range.
- A warehouse move is the weakest forecast: [1x, 2x] of the old cost per run missed at
  every scale: high at 15M, 45M and 150M, where sub-second queries on SMALL were attributed
  erratically (see the validation results above), and low at 1.5B, where the billed
  cost per run fell to 0.90x on a warehouse billing 2x per hour, so the query ran about
  2.2x faster.
- At 45M the moved model shared SMALL with `agg_status_small`, whose billed cost per run
  fell from 0.00916 to 0.00329 credits as `agg_customer_value` arrived at 0.01313: the
  two models' sum rose 0.0073 per run, about 8x the model's forecast (0.00089) rather
  than 15x.
  Attribution between models sharing a warehouse is part of this miss (an inference from
  these numbers, not a separate measurement).
- The warehouse move alone, on the warehouse meter (2026-12-07, 45M and 15M rows, 8 base
  and 8 PR runs each; the PR changes only `agg_customer_value`'s warehouse, and every
  phase starts and ends with the warehouses suspended, so each phase is metered on its
  own sessions). Forecasts made before the bill was read:
  [45M](benchmark-results-x3-whmove.md), [15M](benchmark-results-whmove.md).
  - Query attribution again puts the moved model at 5.2x its forecast at both scales,
    while `agg_status_small` on the same warehouse fell to 0.22x and 0.16x. The two
    models' sum changed by -0.0002 and +0.0005 credits per run: attribution moved
    credits from one model to the other.
  - The warehouse bill changed by +0.00023 credits per run at 15M, inside the forecast
    range (+0 to +0.00078). At 45M it fell by 0.0038, below the range: the PR phase
    crossed into the next hour, whose metered rate per session second was lower. In
    session seconds per run, SMALL ran 0.4 s longer at 15M and 2.5 s longer at 45M,
    and at 45M XSMALL also ran 2.5 s longer, so the whole PR phase was slower there,
    not only SMALL.
  - Reading: when the target warehouse is already running during the dbt run, moving a
    model onto it adds little to the bill, and per-query attribution overstates the
    change. The estimator is unchanged. One model at two small scales, with credits in
    the thousandths per run: this shows where the earlier misses came from, not a
    general accuracy figure.
- Unchanged models swung 0.2-0.5x between phases at 15M, 45M and 150M: at a few thousandths
  of a credit per run, attribution does not track a query's work, as in the validation
  suite above.

## Warehouse time: does a CI build compare with production? (2026-12-09)

Pricing a model from the pull request's CI build multiplies the time measured there by
what production pays per second. That only works if the same query takes the same
"time" in both places. It does not in raw seconds: a CI build runs a few models, a
production job many, and a query that shares its warehouse runs longer for the same
work.

**Test.** `examples/benchmark2` (TPC-H SF100, 16 models, XSMALL, 4 threads) ran 8 times
as the production job. Then unchanged models were rebuilt the way a CI job builds them
(`--defer` to the production schema, into a CI schema), three ways: one at a time; seven
models on 4 threads; and inside the `state:modified+` builds of three pull requests whose
changes do not alter what these models read. Same SQL, same inputs, so a correct measure
of work reads 1.0 for every build. Execution times only
(`INFORMATION_SCHEMA.QUERY_HISTORY`); no billed credits are involved. Builds where
either side took under 2 s are left out.

Work is measured as the integral, over a query's execution, of 1 / n^a, where n is the
number of queries executing on the warehouse at that moment. a = 0 is raw execution
seconds; a = 1 splits each second evenly.

| Build | Model | a = 0 (raw seconds) | a = 0.75 | a = 1 (even split) |
|---|---|---|---|---|
| alone | `agg_part_sales` | 0.54 | 1.06 | 1.29 |
| alone | `agg_late_shipments` | 0.38 | 0.95 | 1.28 |
| alone | `agg_customer_orders` | 0.51 | 1.12 | 1.46 |
| alone | `agg_revenue_daily` | 0.39 | 1.06 | 1.47 |
| alone | `dim_customer` | 0.78 | 1.56 | 1.94 |
| 7 models, 4 threads | `agg_part_sales` | 0.87 | 0.96 | 1.01 |
| 7 models, 4 threads | `agg_late_shipments` | 1.09 | 1.02 | 1.00 |
| 7 models, 4 threads | `agg_customer_orders` | 1.32 | 1.05 | 0.97 |
| 7 models, 4 threads | `agg_revenue_daily` | 1.12 | 1.10 | 1.10 |
| 7 models, 4 threads | `dim_customer` | 1.75 | 1.52 | 1.45 |
| `state:modified+`, PR b | `agg_customer_orders` | 0.62 | 0.93 | 1.08 |
| `state:modified+`, PR b | `order_status_summary` | 0.74 | 1.04 | 1.17 |
| `state:modified+`, PR c | `agg_part_sales` | 0.91 | 1.00 | 1.04 |
| `state:modified+`, PR c | `agg_late_shipments` | 1.14 | 1.11 | 1.10 |
| `state:modified+`, PR c | `agg_revenue_daily` | 1.36 | 1.31 | 1.29 |
| `state:modified+`, PR c | `agg_shipmode_monthly` | 1.09 | 1.03 | 1.01 |
| `state:modified+`, PR c | `agg_supplier_revenue` (SMALL) | 1.06 | 1.07 | 1.07 |

Build work / production work, 17 builds:

| | Range | Median: alone | 7 on 4 threads | `state:modified+` |
|---|---|---|---|---|
| a = 0 | 0.38 to 1.75 | 0.51 | 1.12 | 1.06 |
| a = 0.75 | 0.93 to 1.56 | 1.06 | 1.05 | 1.04 |
| a = 1 | 0.97 to 1.94 | 1.46 | 1.01 | 1.08 |

**Reading.**

- Raw seconds are wrong whenever the CI build is quieter than production: a model built
  alone took 0.38 to 0.78x its production seconds. Priced that way, unchanged work is
  forecast as a saving and a real increase is understated.
- An even split overcorrects (1.28 to 1.94x alone): one query alone does not use the
  whole warehouse, so sharing it with n queries slows it by less than n.
- a = 0.75 is the value with the smallest spread over these 17 builds (largest over
  smallest 1.67; 1.72 at 0.7, 1.70 at 0.8, 1.99 at 1). snowgate uses it on both sides: the
  history query for production, the CI lookup for the build.
- It is fitted, on one warehouse size, one account and one job shape. Expect it to be
  less exact elsewhere; the +/-50% range on CI-priced forecasts is what covers that here
  (every one of the 17 is inside it).
- `dim_customer` reads about 1.5x in both builds it was part of, whatever the exponent;
  the measure does not explain that one.

The same data sets the band for unchanged models downstream of a change: they are listed
only at 2x or more (or 0.5x or less), and only when the larger side is at least 5 s.
Ten unchanged models downstream of the changes in pull requests b, c and d read 0.86 to
1.31x in those builds; none was listed.

## Benchmark 2: five pull requests, forecasts recorded first (2026-12-09)

The benchmarks above were also used to build the estimator. This one was not: a new dbt
project (`examples/benchmark2`: TPC-H SF100, orders 150M rows, lineitem 600M rows, 16
models, XSMALL and SMALL warehouses, 4 threads), none of whose models or changes were
used to build or tune it.

**Method.**

- Production: the project ran 8 times (the base phase).
- Five pull requests (`examples/benchmark2/prs/a` to `e`) change 12 models between them:
  SQL changes that add joins, counts of distinct values, a wider filter, a narrower
  filter and a fan-out; table to incremental; view to table; an incremental strategy; a
  new model; a removed model; a warehouse move.
- For each pull request: one CI build of the changed models (`dbt clone` of the
  incremental models, then `dbt build --select state:modified --defer`), then the
  change ran 8 times as production (the PR phase).
- The estimator was frozen at commit `fc9889b` before the billed credits of any phase
  could be read (Snowflake's attribution arrives hours after the queries). Every
  forecast was written from base-phase data and the CI build; only then were the PR
  phases' credits read. Pull request e was added after the freeze and before its own
  data, to give downstream pricing one case where it should fire.
- "Actual" is billed credits per run in the PR phase (`QUERY_ATTRIBUTION_HISTORY`).

**The bar, fixed before the run.**

1. No expensive change called cheap: no actual above the top of its range by more than
   the unchanged models moved in that phase.
2. With a CI build: at least 80% of forecasts inside their range, and the median of
   max(actual / forecast, forecast / actual) at most 1.3.
3. With history and EXPLAIN only: at least 70% of forecasts inside their range.
4. A phase whose unchanged models move by more than 1.5x in sum is reported as noisy and
   not counted toward 2 and 3.

**Result.**

| | With the CI build | History + EXPLAIN only |
|---|---|---|
| Forecasts in range, counted phases (b, c, d, e) | 8 of 10 (80%) | 3 of 9 (33%); 1 not sized |
| Forecasts in range, all five | 10 of 12 (83%) | 3 of 11 (27%); 1 not sized |
| Median of max(actual / forecast, forecast / actual), counted phases | 1.27 | 2.97 |
| Expensive change called cheap | none | 4 (2 in the counted phases) |
| Whole pull request inside its range (not part of the bar) | 5 of 5, actual 0.61 to 1.33x the forecast | 2 of 5 |

With a CI build, items 1 and 2 are met, item 2 exactly: without pull request e, which was
added after the freeze, it is 7 of 9 (78%). Without a CI build, items 1 and 3 are missed
by a wide margin. Phase a is not counted (its unchanged models summed to 0.66x); both of
its CI-build forecasts were inside their ranges.

Credits per run, forecast against actual:

| PR | Model | Change | Base | Actual | With the CI build: forecast (range) | Actual / forecast | History + EXPLAIN only: forecast (range) | Actual / forecast |
|---|---|---|---|---|---|---|---|---|
| a | `agg_part_sales` | SQL changed | 0.00496 | 0.01243 | 0.01223 (0.00612 to 0.01835) | 1.02x, in range | 0.00555 (0.00250 to 0.01234) | 2.24x, **missed** |
| a | `agg_revenue_daily` | SQL changed | 0.00110 | 0.01452 | 0.02809 (0.01405 to 0.04214) | 0.52x, in range | 0.00146 (0.00055 to 0.00289) | 9.96x, **missed** |
| b | `agg_shipmode_monthly` | SQL changed, table -> incremental | 0.00294 | 0.00004 | 0.00012 (0.00006 to 0.00018) | 0.36x, **missed** | 0.00036 (0.00005 to 0.00294) | 0.12x, **missed** |
| b | `customer_segments` | view -> table | 0.00000 | 0.00023 | 0.00050 (0.00025 to 0.00075) | 0.47x, **missed** | 0.00005 (0.00001 to 0.00023) | 5.04x, **missed** |
| b | `fct_orders` | incremental_strategy changed, incremental_predicates changed | 0.00046 | 0.00071 | 0.00083 (0.00041 to 0.00124) | 0.86x, in range | not sized |  |
| c | `agg_clerk_performance` | New model | none | 0.00246 | 0.00202 (0.00101 to 0.00304) | 1.22x, in range | 0.00064 (0.00013 to 0.00322) | 3.83x, in range |
| c | `fct_lineitem` | SQL changed | 0.00074 | 0.00351 | 0.00495 (0.00247 to 0.00742) | 0.71x, in range | 0.00613 (0.00306 to 0.00919) | 0.57x, in range |
| c | `rpt_returns` | SQL changed | 0.00013 | 0.00061 | 0.00056 (0.00028 to 0.00084) | 1.09x, in range | 0.00032 (0.00016 to 0.00048) | 1.91x, **missed** |
| d | `agg_customer_orders` | SQL changed | 0.00089 | 0.00077 | 0.00061 (0.00031 to 0.00092) | 1.27x, in range | 0.00037 (0.00018 to 0.00055) | 2.11x, **missed** |
| d | `agg_supplier_revenue` | warehouse SNOWGATE_VAL_S -> SNOWGATE_VAL_XS | 0.01669 | 0.00728 | 0.00631 (0.00315 to 0.00946) | 1.15x, in range | 0.01251 (0.00834 to 0.01669) | 0.58x, **missed** |
| d | `order_status_summary` | Model removed | 0.00078 | 0.00000 | 0.00000 (0.00000 to 0.00000) | in range | 0.00000 (0.00000 to 0.00000) | in range |
| e | `dim_customer` | SQL changed | 0.00082 | 0.00551 | 0.00435 (0.00218 to 0.00653) | 1.27x, in range | 0.00082 (0.00041 to 0.00163) | 6.74x, **missed** |

Unchanged models, PR phase against base phase (billed credits per run):

| PR | Unchanged models | Summed PR / base | Per model: min, median, max |
|---|---|---|---|
| a | 11 | 0.66 | 0.32, 1.14, 2.14 |
| b | 11 | 1.28 | 1.03, 1.29, 1.67 |
| c | 11 | 1.36 | 0.94, 1.33, 1.55 |
| d | 10 | 1.15 | 0.56, 1.05, 1.57 |
| e | 12 | 0.79 | 0.50, 1.03, 5.12 |

In phase e the 5.12x is `top_customers`, which reads the changed model (below).

Whole pull request: the sum over its changed models of the change in credits per run.

| PR | Evidence | Forecast change, credits/run (range) | Actual change | Actual / forecast | In range | Not sized |
|---|---|---|---|---|---|---|
| a | CI build | +0.03426 (+0.01410 to +0.05442) | +0.02089 | 0.61x | yes | 0 |
| a | history + EXPLAIN | +0.00095 (-0.00302 to +0.00917) | +0.02089 | 22.08x | NO | 0 |
| b | CI build | -0.00195 (-0.00268 to -0.00123) | -0.00241 | 1.24x | yes | 0 |
| b | history + EXPLAIN | -0.00253 (-0.00289 to +0.00023) | -0.00267 | 1.05x | yes | 1 |
| c | CI build | +0.00666 (+0.00290 to +0.01043) | +0.00571 | 0.86x | yes | 0 |
| c | history + EXPLAIN | +0.00622 (+0.00248 to +0.01202) | +0.00571 | 0.92x | yes | 0 |
| d | CI build | -0.01144 (-0.01490 to -0.00798) | -0.01030 | 0.90x | yes | 0 |
| d | history + EXPLAIN | -0.00547 (-0.00983 to -0.00112) | -0.01030 | 1.88x | NO | 0 |
| e | CI build | +0.00354 (+0.00136 to +0.00571) | +0.00469 | 1.33x | yes | 0 |
| e | history + EXPLAIN | +0.00000 (-0.00041 to +0.00082) | +0.00469 |  | NO | 0 |

**Reading.**

- **With a CI build the forecasts held.** Every changed model that costs more than
  0.0005 credits a run landed inside its range. The two misses are both in pull request
  b, on models whose builds take 1 to 2 s and cost 0.00004 and 0.00023 credits a run;
  both were forecast too high (actual 0.36x and 0.47x), and the pull request's total
  was inside its range.
- **One build of a small model is one noisy sample.** Pull requests b to e were built
  in CI twice (the second build also includes the models downstream). Scored on that
  second build, 7 of 10 forecasts of changed models were inside their ranges. For the models that build
  in under 4 s the two builds gave forecasts 1.3 to 1.6x apart: `rpt_returns` 0.00056
  and 0.00039, `customer_segments` 0.00050 and 0.00031, `agg_customer_orders` 0.00061
  and 0.00047.

| PR | Model | Build | Forecast (range) | Actual | Actual / forecast |
|---|---|---|---|---|---|
| b | `agg_shipmode_monthly` | SQL changed, table -> incremental | 0.00013 (0.00007 to 0.00020) | 0.00004 | 0.33x, **missed** |
| b | `customer_segments` | view -> table | 0.00031 (0.00015 to 0.00046) | 0.00023 | 0.76x, in range |
| b | `fct_orders` | incremental_strategy changed, incremental_predicates changed | 0.00067 (0.00034 to 0.00101) | 0.00071 | 1.05x, in range |
| c | `agg_clerk_performance` | New model | 0.00200 (0.00100 to 0.00301) | 0.00246 | 1.23x, in range |
| c | `fct_lineitem` | SQL changed | 0.00461 (0.00231 to 0.00692) | 0.00351 | 0.76x, in range |
| c | `rpt_returns` | SQL changed | 0.00039 (0.00020 to 0.00059) | 0.00061 | 1.57x, **missed** |
| d | `agg_customer_orders` | SQL changed | 0.00047 (0.00024 to 0.00071) | 0.00077 | 1.64x, **missed** |
| d | `agg_supplier_revenue` | warehouse SNOWGATE_VAL_S -> SNOWGATE_VAL_XS | 0.00593 (0.00297 to 0.00890) | 0.00728 | 1.23x, in range |
| d | `order_status_summary` | Model removed | 0.00000 (0.00000 to 0.00000) | 0.00000 | in range |
| e | `dim_customer` | SQL changed | 0.00441 (0.00220 to 0.00661) | 0.00551 | 1.25x, in range |
| e | `top_customers` | downstream, unchanged | 0.00079 (0.00039 to 0.00118) | 0.00074 | 0.93x, in range |

- **A slowdown in a model nobody edited was caught, once.** Pull request e makes
  `dim_customer` ten times its rows. `top_customers` reads it and is not changed; in
  the CI build it took 5.5x its production warehouse time, so it was listed, at 0.00079
  credits a run (0.00039 to 0.00118). It billed 0.00074, 5.1x what it cost before. This
  is one case: it shows the mechanism works, not how accurate it is. In pull requests
  b, c and d, 10 unchanged models downstream of the changes were also built; none was
  listed, and none should have been.
- **With EXPLAIN alone, a SQL change is not priced reliably.** Scanned bytes are not
  compute:
  - `agg_revenue_daily` (a) gains two `COUNT(DISTINCT ...)` over the same bytes:
    forecast 1.3x its cost, billed 13x.
  - `agg_part_sales` (a) gains two joins and a grouping column: forecast 1.1x, with a
    range to 2.49x; billed 2.51x.
  - `dim_customer` (e) gains a fan-out join over the same bytes: forecast no change,
    billed 6.7x.
  - `agg_customer_orders` (d) gains a filter that cuts its bytes to 0.41x: billed 0.87x.
    A model that builds in a few seconds pays mostly for things other than scanning.
  - `rpt_returns` (c) drops a filter, 2.44x the bytes: billed 4.65x, in a phase where
    unchanged models billed 1.36x.
  - Table to incremental (b): forecast between 0.015x and no saving; billed just under
    0.015x.
    View to table (b): billed 5.04x the forecast, against a stated "within about 5x".
    Warehouse SMALL to XSMALL (d): forecast between 0.5x and no change; billed 0.44x.
    These three are at the edge of their ranges; the ones above are not close.
- **The unit is small and it moves.** Unchanged models billed 0.32 to 2.14x their base
  cost per model, and 1.28x and 1.36x in sum in phases b and c, with nothing changed.
  The two models on the SMALL warehouse billed 0.32 to 0.56x in phases a, d and e and
  1.28 to 1.55x in phases b and c. Per-query attribution splits a warehouse's
  bill between the queries that ran; it is the number cost tools show per model, and it
  is not stable at thousandths of a credit.

**Changed after the results (in-sample from here).** The misses above led to one change
(commits `164b67f`, `d2def04`): when a changed query's plan gains a join, sort, window
or count of distinct values, the EXPLAIN forecast is marked "or higher" and shows no
range, the comment says a CI build is what measures it, and `--fail-on-unsized` fails
on it. The numbers are the same; `COUNT(DISTINCT ...)` is now read from the plan. Re-run
on the five pull requests, three of the four forecasts that called an expensive change
cheap carry the mark (`agg_revenue_daily`, `agg_part_sales`, `dim_customer`); the fourth
(`agg_customer_orders`, the narrower filter) does not. That is a description of what the
new code prints for results already seen, not a test of it.

**Limits.** One account, one night, XSMALL and SMALL warehouses, TPC-H data, 16 models,
8 runs a phase, costs in thousandths of a credit per run, 12 changed models. The
warehouse-time exponent was fitted on this same warehouse (previous section). Nothing
here says how the forecasts hold on a MEDIUM or larger warehouse, on a project with
hundreds of models, or over weeks.

**Found afterwards (2026-12-10): the CI builds did not read production.** The `ci` step
ran `dbt run --defer` without `--favor-state`, and all five pull requests built into one
CI schema. dbt then reads a model the build does not select from the CI schema whenever
a table of that name is there, so from the second pull request on, builds read tables
earlier builds had left. Checked from Snowflake's query history, statement by statement:

- The tables read that way by the builds scored above held the same rows as
  production's: `fct_orders` and `fct_lineitem`, cloned from it or rebuilt by pull
  requests that change how those tables load and not what they hold, and `dim_customer`
  and `agg_customer_orders`, rebuilt from unchanged SQL. Every one of those builds
  scanned 0.99 to 1.09x the bytes a production run of the same code scanned in the PR
  phase, so the forecasts are left as published.
- In the second set of builds (changed models and what reads them), two scanned
  different bytes from production: `agg_shipmode_monthly` in b, 35 MB against 23 MB,
  and `top_customers` in e, which read the `agg_customer_orders` left by d's build (the
  narrower filter), 230 MB against 236 MB. The second is the "model nobody edited" case
  above; it billed 0.93x its forecast.

Round 2 was not so lucky. The fix and the check that now refuses such a build are
described there.

Reports as generated, one per pull request:
[a](benchmark2-results-a.md), [b](benchmark2-results-b.md), [c](benchmark2-results-c.md),
[d](benchmark2-results-d.md), [e](benchmark2-results-e.md).

## Benchmark 2, round 2: three more pull requests (2026-12-09)

Round 1 left two things untested. The "or higher" mark was added after its results, so
nothing held out had tested it; and the CI-build forecasts passed their bar exactly at
the line, on 10 forecasts. Round 2 is three new pull requests on the same project,
forecast by the final code.

**Method.** As in round 1, against the same base phase:

- The estimator was frozen at commit `7c1ad44` before any round 2 query ran. The bar
  below and the script that scores it were written before that too.
- Three pull requests (`examples/benchmark2/prs/f` to `h`) change 7 models:
  - f: `order_status_summary` gains `count(distinct customer_id)`; `agg_late_shipments`
    gains a join to `fct_orders` and a grouping column.
  - g: `agg_shipmode_monthly` gains three measures; `agg_priority_monthly` (SMALL
    warehouse) gains a filter from 1996 on; `top_customers` keeps the top 1,000 per
    nation instead of the top 100.
  - h: `agg_customer_orders` gains `rank() over (order by sum(amount) desc)`;
    `agg_revenue_daily` gains `order by ship_date`.
- For each: two CI builds (changed models and what reads them; changed models only),
  the forecasts, then 8 runs as production. Each pull request's forecasts were written
  before its PR phase ran (05:19, 05:35 and 05:49 UTC; the phases ran 05:23 to 05:31,
  05:39 to 05:45 and 05:53 to 05:59). The billed credits were read on 2026-12-10.

**The bar, fixed before the run.**

- R1. With a CI build: at least 80% of forecasts inside their range and a median of
  max(actual / forecast, forecast / actual) of at most 1.3, on round 2 alone and on
  rounds 1 and 2 together.
- R2a. Without a CI build: no forecast that shows a range calls an expensive change
  cheap (actual above the top of the range by more than the unchanged models moved).
- R2b. Every forecast marked "or higher" holds: actual at or above the figure shown.
- R2c. Reported, no threshold: how many marks were needed (actual above the +50% a
  forecast with a range would have had).
- Noise rule as in round 1: a phase whose unchanged models move by more than 1.5x in
  sum is reported and not counted.

**Result.**

| | With the CI build | History + EXPLAIN only |
|---|---|---|
| Forecasts in range, counted phases (g, h) | 4 of 5 (80%) | 3 of 3 that show a range |
| Forecasts in range, all three | 6 of 7 (86%) | 3 of 3 that show a range |
| Median of max(actual / forecast, forecast / actual) | 1.25 (counted phases and all three) | |
| Rounds 1 and 2 together, counted phases | 12 of 15 (80%), median 1.26 | |
| Rounds 1 and 2 together, every phase | 16 of 19 (84%), median 1.26 | |
| Expensive change called cheap | none | none |
| "Or higher" forecasts that held | | 4 of 4 |
| "Or higher" forecasts where the mark was needed | | 1 of 4 |

R1 is met, again exactly at the line: 80% in round 2 and 80% over both rounds. R2a and
R2b are met. Phase f is not counted (its unchanged models summed to 1.74x); both of its
CI-build forecasts were inside their ranges. The one miss is `top_customers` in g, and
it was the benchmark's own doing (below).

Credits per run, forecast against actual:

| PR | Model | Base | Actual | With the CI build: forecast (range) | Actual / forecast | History + EXPLAIN only: forecast (range) | Actual / forecast |
|---|---|---|---|---|---|---|---|
| f | `agg_late_shipments` | 0.00251 | 0.00426 | 0.00616 (0.00308 to 0.00924) | 0.69x, in range | 0.00363 or higher | 1.18x, held |
| f | `order_status_summary` | 0.00078 | 0.00334 | 0.00347 (0.00173 to 0.00520) | 0.96x, in range | 0.00087 or higher | 3.83x, held |
| g | `agg_priority_monthly` | 0.00130 | 0.00046 | 0.00091 (0.00046 to 0.00137) | 0.50x, in range | 0.00075 (0.00038 to 0.00113) | 0.61x, in range |
| g | `agg_shipmode_monthly` | 0.00294 | 0.00337 | 0.00269 (0.00135 to 0.00404) | 1.25x, in range | 0.00416 (0.00147 to 0.00883) | 0.81x, in range |
| g | `top_customers` | 0.00014 | 0.00014 | 0.00061 (0.00030 to 0.00091) | 0.24x, **missed** | 0.00014 (0.00007 to 0.00022) | 1.01x, in range |
| h | `agg_customer_orders` | 0.00089 | 0.00115 | 0.00108 (0.00054 to 0.00163) | 1.06x, in range | 0.00089 or higher | 1.29x, held |
| h | `agg_revenue_daily` | 0.00110 | 0.00113 | 0.00118 (0.00059 to 0.00178) | 0.95x, in range | 0.00110 or higher | 1.02x, held |

Unchanged models, PR phase against base phase (billed credits per run):

| PR | Unchanged models | Summed PR / base | Per model: min, median, max |
|---|---|---|---|
| f | 11 | 1.74 | 0.85, 1.00, 2.25 |
| g | 10 | 0.87 | 0.73, 1.05, 1.14 |
| h | 11 | 1.02 | 0.65, 0.97, 1.09 |

Whole pull request, with the CI build: the sum over its changed models of the change in
credits per run (not part of the bar).

| PR | Forecast change, credits/run (range) | Actual change | In range |
|---|---|---|---|
| f | +0.00634 (+0.00153 to +0.01115) | +0.00432 | yes |
| g | -0.00017 (-0.00228 to +0.00194) | -0.00041 | yes |
| h | +0.00028 (-0.00086 to +0.00141) | +0.00028 | yes |

The second CI build (changed models and what reads them), scored the same way:

| PR | Model | Build | Forecast (range) | Actual | Actual / forecast |
|---|---|---|---|---|---|
| f | `agg_late_shipments` | SQL changed | 0.00748 (0.00374 to 0.01122) | 0.00426 | 0.57x, in range |
| f | `order_status_summary` | SQL changed | 0.00356 (0.00178 to 0.00534) | 0.00334 | 0.94x, in range |
| g | `agg_priority_monthly` | SQL changed | 0.00111 (0.00055 to 0.00166) | 0.00046 | 0.42x, **missed** |
| g | `agg_shipmode_monthly` | SQL changed | 0.00291 (0.00146 to 0.00437) | 0.00337 | 1.16x, in range |
| g | `top_customers` | SQL changed | 0.00082 (0.00041 to 0.00123) | 0.00014 | 0.18x, **missed** |
| h | `agg_customer_orders` | SQL changed | 0.00146 (0.00073 to 0.00219) | 0.00115 | 0.79x, in range |
| h | `agg_revenue_daily` | SQL changed | 0.00137 (0.00068 to 0.00205) | 0.00113 | 0.82x, in range |
| h | `top_customers` | downstream, unchanged | 0.00071 (0.00035 to 0.00106) | 0.00015 | 0.21x, **missed** |

**Reading.**

- **The mark does what it says, and is cautious.** All four forecasts the code marked
  "or higher" billed at or above the figure shown, and they are the four expected from
  the SQL (a count of distinct values, a join, a window, a sort). One needed the mark:
  `order_status_summary` billed 3.83x the figure, where bytes alone said 1.1x its cost
  before. The other three (a join, a rank over an aggregate, a sort of 2,526 rows)
  billed 1.02 to 1.29x the figure, inside the +50% a range would have given them. The
  mark says "bytes cannot show this work", not "this work is large".
- **Changes that add no such work were priced from bytes.** The three forecasts in g
  show a range and all three were inside it. That is three; round 1 had 3 of 11.
- **With a CI build: the same picture as round 1.** Six of seven inside their ranges,
  and the five models that billed more than 0.0005 credits a run came in at 0.69 to
  1.25x the forecast.
- **`top_customers` was forecast at four times its cost because its CI build read a
  stale table.** The build took 8.97 s; the same code then ran in 2.3 s a run in
  production. Snowflake's query history shows why: the build scanned 230 MB over 24
  partitions, the production runs 93 MB over 16. Pull request e's CI build (round 1)
  had left its `dim_customer`, ten times the rows (150M against 15M), in the CI schema,
  and dbt's `--defer` reads a CI-schema table in preference to production's. The same
  table made the second build in h list `top_customers`, which nothing in h changes,
  as costing 0.00071 credits a run; it billed 0.00015, against 0.00014 before. Every
  other round 2 build scanned 1.00 to 1.02x the bytes of its production runs.
- **That is a hazard for any CI job, not only this benchmark.** A CI schema that is
  reused (one per pull request, kept between pushes) can hold a table built from an
  earlier commit, and a later build reads it unless it passes `--favor-state` or
  starts from an empty schema. The forecast is then a measurement of the wrong data.
  The README says so now.

**Re-run on clean builds (after the results; not a held-out test).** The `ci` step now
passes `--favor-state` and refuses a build that read a table it did not make. With
that, g and h were built again on 2026-12-10 and forecast by the same estimator
(`7c1ad44`; no estimator code changed):

| PR | Model | First CI build: forecast (range) | Clean CI build: forecast (range) | Actual |
|---|---|---|---|---|
| g | `agg_priority_monthly` | 0.00091 (0.00046 to 0.00137) | 0.00083 (0.00041 to 0.00124) | 0.00046 |
| g | `agg_shipmode_monthly` | 0.00269 (0.00135 to 0.00404) | 0.00277 (0.00139 to 0.00416) | 0.00337 |
| g | `top_customers` | 0.00061 (0.00030 to 0.00091) | 0.00014 (0.00007 to 0.00021) | 0.00014 |
| h | `agg_customer_orders` | 0.00108 (0.00054 to 0.00163) | 0.00108 (0.00054 to 0.00162) | 0.00115 |
| h | `agg_revenue_daily` | 0.00118 (0.00059 to 0.00178) | 0.00110 (0.00055 to 0.00166) | 0.00113 |

On the clean builds `top_customers` is forecast at what it cost, and the second build
in h no longer lists it. The second build in g still misses `agg_priority_monthly`
(0.00119, range 0.00060 to 0.00179, against 0.00046): a model that builds in about a
second on the SMALL warehouse, forecast too high in every build of it, as the small
models were in round 1. These numbers were made with the results known. They show
where the miss came from; the counts in the table above are the held-out ones and are
not changed by them.

**Limits.** Those of round 1: one account, XSMALL and SMALL warehouses, TPC-H data, 16
models, 8 runs a phase, thousandths of a credit per run. Round 2 adds 7 changed models,
5 of them in counted phases. The bar for CI-build forecasts has now been met twice at
exactly 80%; that is a pass with no margin, on small samples.

Reports as generated: [f](benchmark2-results-f.md), [g](benchmark2-results-g.md),
[h](benchmark2-results-h.md); the re-run on clean builds:
[g](benchmark2-results-g-clean-ci.md), [h](benchmark2-results-h-clean-ci.md).

## Known risks the experiment may expose

- On XSMALL, small queries are dominated by fixed overhead; bytes ratios may overstate
  changes for tiny models.
- `QUERY_ATTRIBUTION_HISTORY` skips queries under about 100 ms, so tiny models may show
  zero credits.
- The first `predict` uses 8 runs in a short window: `runs_per_day` is inflated, but the
  comparison is per run, so that does not affect the result.
