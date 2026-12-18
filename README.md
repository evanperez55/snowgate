# snowgate

**Catch expensive dbt changes before they merge.** Snowgate is an open-source CLI
and GitHub Action. It compares a pull request against production, flags risky
changes and posts a per-model Snowflake cost forecast when there's evidence to price it.

**[Review a sample PR](https://snowgate.netlify.app/demo/)** ·
[Check your own PR](https://snowgate.netlify.app/trial/) ·
[Explore measured forecasts and misses](https://snowgate.netlify.app/cloud/)

Try reverting a full rebuild in the browser demo. The sample uses real dbt
manifests and synthetic cost data. No installation or sign-in required.

<details>
<summary>See the sample pull request comment with a $500 monthly limit</summary>

> ## ❄️ snowgate: +$6,734/month (range +$815 to +$39,715)
>
> **Gate: ❌ failed:** estimated increase +$6,734/month is above the $500/month limit.
>
> | Model | Change | Monthly cost change | Basis |
> |---|---|---|---|
> | `fct_order_events` | New model | **+$4,050** (+$810 to +$20,250) | Rough: scans 300 GB per run, runs at the project's median frequency (24/day). With no history for this model, EXPLAIN sizes it to within about 5x. Credits per byte from EXPLAIN on 1 table model with measured cost on MEDIUM. |
> | `fct_orders` | SQL changed, incremental -> table | **+$1,967** (~$0 to +$15,876) | full rebuild: EXPLAIN assigns 600 GB vs 12 GB (50x), an upper bound: time grows less than bytes because incremental merges have fixed costs. Today: 24 runs/day. |
> | `dim_customers` | warehouse TRANSFORM_WH -> TRANSFORM_XL_WH, cluster_by changed | **+$108** (~$0 to +$216) | warehouse MEDIUM -> XLARGE (4x credits/hour); TRANSFORM_XL_WH runs no other model in the history, so each run may also pay to resume it (60-second minimum, in the range) and to idle until auto-suspend (not in the range); its cluster_by also changed, which this does not include. Today: 1 runs/day. |
> | `legacy_region_report` | Model removed | **-$86** | Saves its measured cost (24 runs/day). |
>
> 🔴 **SG001** `fct_orders`: Materialization changed incremental -> table: the model will rebuild from scratch on every run instead of processing new rows.
> 🔴 **SG002** `fct_order_events`: Incremental model has no is_incremental() filter: each run reads the full source.

(Output of `snowgate check` on the demo project in `examples/`, with synthetic cost
history. Full comment: [docs/demo-comment.md](https://github.com/neurova-llc/snowgate/blob/main/docs/demo-comment.md).)

</details>

## Try a local check

Use your own production and PR manifests or extract the
[shop ZIP](https://snowgate.netlify.app/demo/shop.zip) and run this from the
extracted directory in a fresh Python 3.10+ environment:

```bash
python -m pip install snowgate
snowgate check --base prod/manifest.json --head target/manifest.json
```

The example flags `fct_orders` switching from incremental to table (SG001).
Manifests alone can identify the rebuild. The cost is **not sized** without
pricing evidence. [Add cost history](#quick-start) or
[tell us what it caught or missed](https://github.com/neurova-llc/snowgate/issues/11).

**Status: alpha (0.1).** The rules are tested on eleven public dbt projects, nine of them
on Snowflake (six held out until the rules were frozen); the cost forecasts are measured
against billed credits on a real Snowflake account, misses included (see
[Accuracy, honestly](https://github.com/neurova-llc/snowgate#accuracy-honestly)). Reports
of forecasts that missed are the most useful issue you can open.

## How it works

1. **What each model costs today**, measured from `QUERY_ATTRIBUTION_HISTORY`. dbt tags
   every query with the model's `node_id`, so cost is attributed per model and per run.
2. **What the PR changes**: snowgate diffs the base and PR `manifest.json` (SQL and the
   config keys that move spend: materialization, warehouse, clustering, incremental
   settings, tags).
3. **How much more (or less) it will scan**: Snowflake `EXPLAIN` on the old and new
   compiled SQL reports bytes after partition pruning, the columns each scan reads and
   any join, sort or window the change adds, without running the query or waking a
   warehouse.
4. **How long the new version really takes** (optional, the strongest evidence): give
   snowgate the `run_results.json` of the pull request's own dbt build and it prices
   each changed model from the warehouse time Snowflake measured, at the credits per
   second your account bills for that kind of run. See
   [Pricing from the pull request's own build](#pricing-from-the-pull-requests-own-build).
5. **A range, not a guess**: today's measured cost scaled by the change, with a low/high
   band and the reason in plain words. Anything it cannot size is listed as "not sized",
   never invented.

Plus ten static rules that need no Snowflake access at all:

| Rule | Catches |
|---|---|
| SG001 | Materialization changes (incremental -> table rebuilds everything, every run) |
| SG002 | Incremental model without an `is_incremental()` filter, or with it removed |
| SG003 | New cartesian joins: a `JOIN` that lost its `ON` is a warning; a deliberate `CROSS JOIN` or `ON TRUE` gets a note |
| SG004 | Warehouse moved to a bigger size |
| SG005 | `full_refresh: true` left on an incremental model (it rebuilds every run) |
| SG006 | `MERGE` without `incremental_predicates` (scans the whole target every run) |
| SG007 | `cluster_by` added (Automatic Clustering bills in the background) |
| SG008 | Tags changed (jobs that select by tag may run the model more often) |
| SG009 | `unique_key` changed or removed on a merging incremental model (plan a one-time `--full-refresh`) |
| SG010 | Dynamic tables: a model turned into one, a shorter `target_lag`, or `refresh_mode` FULL (Snowflake refreshes them outside dbt runs) |

To silence a rule on one model, put `-- snowgate:ignore SG003` in its SQL (several IDs
allowed; no ID silences every rule), or set `meta: {snowgate_ignore: [SG003]}` in its
config (`all` for every rule).

How the rules were tested on eleven public dbt projects, false alarms and missed
mistakes both, including the projects held out until the rules were frozen: [docs/rule-testing.md](https://github.com/neurova-llc/snowgate/blob/main/docs/rule-testing.md).

## Quick start

```bash
pip install "snowgate[snowflake]"

# Compare two manifests: rules only, no Snowflake needed.
snowgate check --base prod/manifest.json --head target/manifest.json
```

Add prices without giving snowgate any credentials:

```bash
snowgate sql history > history.sql      # run it in Snowsight, download the CSV
snowgate history --from-csv results.csv --output snowgate-history.json
snowgate check --base prod/manifest.json --head target/manifest.json \
  --history snowgate-history.json --warehouse-size TRANSFORM_WH=MEDIUM
```

Or let it query Snowflake directly (read-only role, see
[docs/snowflake-setup.md](https://github.com/neurova-llc/snowgate/blob/main/docs/snowflake-setup.md)):

```bash
snowgate doctor --manifest target/manifest.json   # grants, dbt's query comment, EXPLAIN
snowgate history --snowflake --output snowgate-history.json
snowgate check --base prod/manifest.json --head target/manifest.json \
  --history snowgate-history.json --snowflake --fail-above 500
```

`snowgate doctor` runs one small read-only query per kind of evidence and prints what
works, what does not and the grant or setting that fixes it, so a missing privilege
shows up there and not as "not sized" on a pull request.

snowgate reads the `manifest.json` of dbt-core 1.2 to 1.12: the demo project compiled by
each minor version in that range gives the same report. dbt Fusion is not tested.
`dbt parse` is enough for the rules and for prices from the history; EXPLAIN needs the
compiled SQL that `dbt compile` writes.

## Audit a whole project

No pull request needed:

```bash
snowgate audit --manifest target/manifest.json --history snowgate-history.json
```

It lists the most expensive models, risky patterns already merged (ranked by what the
affected model costs), tables rebuilt many times a day, and **ghost models**: models that
are no longer in the project but still run in Snowflake, usually from an old job. Models
of other dbt projects on the same account are counted in one line, not listed as ghosts.
Example output: [docs/demo-audit.md](https://github.com/neurova-llc/snowgate/blob/main/docs/demo-audit.md).

`snowgate history` also takes `--since` / `--until` to leave out a backfill or an
incident from the baseline.

## GitHub Actions

```yaml
- uses: neurova-llc/snowgate@v0
  with:
    base-manifest: base/target/manifest.json
    head-manifest: head/target/manifest.json
    history-from-snowflake: "true"   # 30 days of ACCOUNT_USAGE, cached daily
    snowflake-explain: "true"
    ci-run-results: head/target/run_results.json   # optional: the PR's own dbt build
    fail-above: "500"     # USD per month
    fail-on: high         # or block on rule severity
```

A complete workflow (compile both sides, comment, gate), with the setup steps, is in
[examples/workflows/snowgate.yml](https://github.com/neurova-llc/snowgate/blob/main/examples/workflows/snowgate.yml).

To try it without giving CI any Snowflake credentials, start from
[examples/workflows/snowgate-no-credentials.yml](https://github.com/neurova-llc/snowgate/blob/main/examples/workflows/snowgate-no-credentials.yml):
the rules on every pull request, and prices from a history file you commit. It uses
`dbt parse`, which never connects.

The comment needs `pull-requests: write` on the job. A pull request from a fork gets a
read-only token whatever the workflow says: snowgate then warns that it could not
comment, and the report (in the job summary) and the gate are unaffected.

Exit codes: `0` passed, `1` gate failed, `2` usage error, `3` snowgate itself failed. A
broken snowgate run never looks like an expensive pull request.

## Pricing from the pull request's own build

If your CI already builds the changed models (Slim CI, for example
`dbt build --select state:modified+ --defer --favor-state --state prod-artifacts`), pass
its `target/run_results.json`:

```bash
snowgate check --base prod/manifest.json --head target/manifest.json \
  --history snowgate-history.json --snowflake \
  --ci-run-results target/run_results.json
```

For each changed model snowgate reads how long Snowflake executed it in that build
(`INFORMATION_SCHEMA.QUERY_HISTORY`, which has no lag; dbt's own timing when run without
`--snowflake`) and multiplies it by the credits per second your account billed for that
kind of run: the model's own runs when it stays a table or stays incremental, otherwise
the full builds or the incremental runs on the same warehouse. The kind matters:
Snowflake does not attribute credits by time alone. On the test account a `CREATE TABLE
AS` was attributed about twice the credits per second of an incremental `MERGE` on the
same warehouse (1.5B rows).

Seconds are counted as **warehouse time**: a query's execution time, discounted at each
moment for the other queries executing on that warehouse. A query that shares the
warehouse runs longer for the same work, and a CI build of three models shares it
differently from a production run of fifty. On the test account, unchanged models built
alone in CI ran in 0.4 to 0.8x the execution time of their production runs (a 16-model
job, 4 threads), so raw seconds would have called unchanged work cheaper. Dividing by the
number of queries running overcorrects (1.3 to 1.9x), because one query alone does not
use the whole warehouse. snowgate divides by that number to the power 0.75, the value at
which builds of unchanged models agreed with production however busy the build was: 17
builds (alone, four at a time, and inside a `state:modified+` build) read 0.93 to 1.56x,
median 1.06. That exponent is fitted on one XSMALL warehouse; it is the part of this
method with the least evidence behind it. Both sides are counted the same way: the
history query computes warehouse time for production, the CI lookup for the build. A history made with an older
query (a CSV exported before this column existed) has no warehouse time; snowgate then
compares execution seconds and says so in the basis.

The build is used only when it did what production will do:

- A table model (or `full_refresh`) built in CI: used.
- An incremental model: used only if CI ran it incrementally (for example after
  `dbt clone`). A from-scratch build says nothing about an incremental run, so those
  models are sized from history and EXPLAIN as before. A new incremental model's first
  build is used as an upper bound.
- CI must read the data production reads, which `--defer` to production does. A CI
  target that samples or limits rows makes every forecast too low; the basis says
  "assumes CI read the same data production does" so a reviewer can check.
- CI must not read its own leftovers. With `--defer` alone, dbt reads a model the build
  does not select from the CI schema whenever a table of that name is there, for
  example one built from an earlier commit of the same pull request. Pass
  `--favor-state` as well, or build into an empty schema. On the test account a
  leftover upstream table ten times the size of production's made the model reading it
  forecast at four times what it then cost. snowgate reads dbt's compiled SQL from
  `run_results.json` and names, in the model's basis, every relation in the build's
  own schema that the model read and the run did not make. It still prices the model:
  a table an earlier step of the same job put there on purpose is not a mistake.
- If CI runs on a different warehouse size, the forecast is a range between the same
  time and the time scaled by the size ratio.

To read the query history, the role needs to see the CI user's queries: the same user,
or `MONITOR` on the CI warehouse. If it cannot, snowgate says so in the report and uses
dbt's timing.

**Unchanged models downstream of a change.** A change that makes a model produce ten
times the rows makes everything that reads it slower, and no diff shows that. When the
CI build also ran those models (`state:modified+` does), snowgate compares each one's
build with its own production runs and lists it as "Unchanged; reads `x`" when it took
at least 2x more, or 2x less, warehouse time. Below 2x it is not counted: unchanged
models with unchanged inputs read 0.93 to 1.56x on the test account, so a smaller
difference is the build, not the change. The report says how many were inside that
band. This needs the query history for both sides (not dbt's timing), the same
warehouse size in CI as in production, and a model that rebuilds fully on every run;
incremental models downstream of a change are not priced.

## Was the forecast right?

The Action saves each forecast (the example workflow keeps it as the `snowgate-forecast`
artifact). A week or so after the pull request merges, compare it with what Snowflake
billed for those models:

```bash
gh run download <run-id> -n snowgate-forecast
snowgate verify --forecast snowgate-forecast.json \
  --merged-at "2026-12-01 14:00:00 +0000" --snowflake --days 7
```

It measures each changed model's cost per month in the 7 days before and after the merge
and marks every forecast inside, above or below its range. The measured change includes
everything else that moved in that time (data growth, other merges), so treat a miss as
something to look at, not proof. Nothing is sent anywhere: you see the result, and you
can share it if you want to help improve the estimates.

To have that happen by itself, add
[examples/workflows/snowgate-verify.yml](https://github.com/neurova-llc/snowgate/blob/main/examples/workflows/snowgate-verify.yml):
once a day it finds the pull requests merged 7 days earlier, downloads each one's saved
forecast, runs `snowgate verify` and posts the result on the pull request, once.

## Options

| Flag | Meaning |
|---|---|
| `--history FILE` | Cost history from `snowgate history` |
| `--snowflake` / `--explain-file FILE` | Size changed queries with EXPLAIN (live, or from a file) |
| `--ci-run-results FILE` | `run_results.json` of the pull request's own dbt build: price changed models from their measured execution time |
| `--credit-price USD` | Your price per credit (default 3.00, or `$SNOWGATE_CREDIT_PRICE`) |
| `--warehouse-size NAME=SIZE` | Sizes of warehouses named in model configs (repeatable) |
| `--fail-above USD` | Fail when the estimated increase exceeds this per month |
| `--gate-on point\|high` | What `--fail-above` compares: the estimate (default) or the top of its range |
| `--fail-on SEVERITIES` | Fail on findings, e.g. `high` or `high,medium` |
| `--fail-on-unsized` | Fail when any change could not be sized, or its forecast is only a lower bound. Without it, a passing gate says how many of each |
| `--format markdown\|json` | Report format |
| `--github-comment` | Create or update the PR comment |
| `--json-output FILE` | Also save the JSON report (the forecast `snowgate verify` reads) |

## Accuracy, honestly

**Measured on a real Snowflake account, forecasts recorded first (2026-12-09).** A dbt
project of 16 models on TPC-H SF100 (600M-row fact table, XSMALL and SMALL warehouses)
ran 8 times as production. Five pull requests changing 12 models were each forecast,
then run 8 times and billed. The estimator was frozen, and every forecast written,
before Snowflake's billing data for any of it could be read. None of these models or
changes were used to build snowgate. Billed credits per run against the forecast:

| | With the pull request's CI build | History + EXPLAIN only |
|---|---|---|
| Forecasts inside their range | 10 of 12 | 3 of 11, and 1 not sized |
| Typical error (median, either direction) | 1.27x | 3.0x |
| Expensive change forecast as cheap | none | 4 |
| Whole pull request inside its range | 5 of 5 | 2 of 5 |

- **Pass the CI build (`--ci-run-results`). That is the forecast to rely on.** Actual
  cost was 0.52 to 1.27x the forecast for every changed model above 0.0005 credits a
  run. The two misses are models that build in 1 to 2 s, both forecast too high.
- **Without it, a SQL change is not priced reliably.** EXPLAIN compares scanned bytes,
  and bytes are not compute: two `COUNT(DISTINCT ...)` added over the same bytes were
  forecast at 1.3x and billed 13x; a fan-out join was forecast as no change and billed
  6.7x. History and EXPLAIN still price removals, tell you what a model costs today,
  and say "not sized" when they cannot tell.
- Because of those misses, a forecast whose new query adds a join, sort, window or
  count of distinct values is now marked "or higher" and shows no range. That change
  was made after these results; it marks three of the four forecasts that called an
  expensive change cheap. The second round, below, tested it on changes it had not seen.
- **A model nobody edited:** one pull request made an upstream table ten times its
  rows. The unchanged model reading it was listed from the CI build at 0.00079 credits
  a run (0.00039 to 0.00118) and billed 0.00074, five times its cost before. One case.
- **How noisy the unit is:** models that did not change billed 0.32 to 2.14x their
  earlier cost per run from one phase to the next. One of the five phases moved enough
  to be set aside by a rule fixed beforehand; without it the counts are 8 of 10 and 3
  of 9. A second CI build of the same changes scored 7 of 10: for a model that builds
  in a few seconds, one build is one noisy sample.

**A second round with the final code (2026-12-09).** Three more pull requests on the
same project, changing 7 models; the code was frozen and the bar written before any of
it ran.

| | With the pull request's CI build | History + EXPLAIN only |
|---|---|---|
| Forecasts inside their range | 6 of 7 | 3 of 3 that show a range |
| Typical error (median, either direction) | 1.25x | |
| Expensive change forecast as cheap | none | none |
| "Or higher" forecasts billed at or above the figure | | 4 of 4 |

- **Both rounds, with the CI build:** 16 of 19 forecasts inside their range, typical
  error 1.26x. Setting aside the two phases the noise rule excludes, 12 of 15, which is
  exactly the 80% the bar asked for, twice. A pass with no margin.
- **The "or higher" mark held on changes it had not seen,** and it is cautious: one of
  the four needed it (a count of distinct values, billed 3.8x the figure shown); the
  other three billed 1.02 to 1.29x.
- **The one miss was a stale table.** A model was forecast at four times its cost
  because its CI build read an upstream table left in the CI schema by an earlier pull
  request's build, ten times the size of production's. The same table made a second
  build list that model, unchanged, at nearly five times its cost. Rebuilt with
  `--favor-state`, the forecast matched the bill and the listing was gone; that re-run
  came after the results and is not counted.
- **What this does not show:** one account, one night, XSMALL and SMALL warehouses, a
  16-model project, costs of thousandths of a credit per run. Nothing here says how
  the forecasts hold on larger warehouses, hundreds of models, or over weeks.

Every forecast, the bar set beforehand and the method:
[docs/VALIDATION.md](https://github.com/neurova-llc/snowgate/blob/main/docs/VALIDATION.md).

### What each forecast is made from

- Baselines come from `QUERY_ATTRIBUTION_HISTORY`, which excludes warehouse idle time.
  Real bills are higher than the baseline.
- Bytes are a weak proxy for compute across statement types (on a real account a `MERGE`
  took about 10x more time per byte read than a `CREATE TABLE AS`), so changes are sized
  from the strongest evidence there is:
  - **Incremental to table (or `full_refresh`)**: the model's own full builds in the
    history window (its first build, or a `--full-refresh`). Without one, EXPLAIN's byte
    ratio is only an upper bound, so the result is a range from no increase to that ratio.
  - **Table to incremental**: the mirror case. An incremental run reads less but also
    updates the existing table, so the result is a range from EXPLAIN's byte ratio to no
    saving.
  - **A CI build of the change** (`--ci-run-results`): measured warehouse time times
    the credits per second billed for that kind of run, +/-50%. Used when the build did
    what production will do; see above.
  - **SQL changes**: EXPLAIN before vs after, +/-50%. EXPLAIN's bytes count whole
    partitions, every column, so snowgate also weights each table by the columns the
    query reads and prices the change between the two ratios. When the new plan gains a
    join, sort, window or count of distinct values, scanned bytes do not show that work:
    the forecast is marked "or higher" and shows no range, because it prices only what
    the bytes show. A CI build is what measures the rest.
  - **Incremental settings alone** (`incremental_strategy`, `unique_key`,
    `incremental_predicates`) and clustering: not sized. Neither history nor EXPLAIN
    shows what they do to a run; an incremental CI build measures it.
  - **New models**: EXPLAIN bytes times a rate calibrated on EXPLAIN of up to 10 table
    models with measured cost on the same warehouse size, within about 5x either way:
    EXPLAIN cannot see how much a model writes.
  - **Warehouse size changes**: between no change and the credits-per-hour ratio. When no
    other model in the history runs on the new warehouse, each run is priced as a whole
    session: the query plus the idle time until auto-suspend measured on your account
    (`WAREHOUSE_EVENTS_HISTORY`), at the hourly rate your warehouse meter billed, which
    includes Gen2 pricing. Without those views it falls back to the 60-second resume
    minimum at list price, and idle time is not in the range.
- A new model inherits the run frequency of its most frequent parent.
- **Dynamic tables** refresh on Snowflake's schedule, outside dbt runs, so they are
  priced from their own refreshes (`DYNAMIC_TABLE_REFRESH_HISTORY`, credits from
  `QUERY_ATTRIBUTION_HISTORY`). A shorter `target_lag`: between the same total work and
  the same cost per refresh at up to one refresh with new data per lag. `refresh_mode`
  FULL: a measured full refresh against the incremental ones. A warehouse change: the
  size ratio. Not sized: a new dynamic table, a changed query and a `downstream` lag,
  where nothing measured says how often it will refresh or what a refresh will read.
  SG010 flags those changes either way.

### Earlier measurements (2026-12-05 and 06)

Two earlier benchmarks on the same account (a TPC-H project at 15M, 45M, 150M and 1.5B
rows, history and EXPLAIN only) were also used to build the estimator, so they are not
a test of it. Re-forecast with the frozen estimator, 6 of 9, 8 of 9, 7 of 9 and 7 of 8
forecasts are inside their ranges. The same kind of evidence scored 3 of 11 on the
project above, which it had not seen: read the earlier counts as a fit, not as accuracy.
What they did establish:

- Incremental to table, the mistake snowgate exists to catch: 0.68 to 0.92x of the
  forecast at 1.5B rows, inside the range at every scale in the second benchmark.
- A warehouse move onto a warehouse that runs nothing else costs about 10x the query,
  from resume minimums and idle time. Attribution does not show it; the warehouse
  meter does, and snowgate prices it from warehouse sessions.
- Models costing thousandths of a credit a run bill erratically: 0.8 to 47 credits per
  hour of execution, against list rates of 1 and 2.

Tables and method: [docs/VALIDATION.md](https://github.com/neurova-llc/snowgate/blob/main/docs/VALIDATION.md).

## License

Apache-2.0: see [LICENSE](https://github.com/neurova-llc/snowgate/blob/main/LICENSE).
