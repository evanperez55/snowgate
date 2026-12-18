# Changelog

## 0.1.1 (2026-12-18)

- PR comments and Markdown reports now flag partial forecasts in the heading.
  When only some changes can be priced, the amount appears below as a subtotal.
- The repository moved to `neurova-llc/snowgate`, and the package links on PyPI
  point there. Use `neurova-llc/snowgate@v0` in workflows. The previous Action
  reference still resolved when tested on the release date, but GitHub does not
  document a redirect for Actions, so update `uses:` lines.

## 0.1.0 (2026-12-16)

First release: a Snowflake cost forecast for dbt pull requests, as a CLI and a GitHub
Action.

- `snowgate check`: diffs two `manifest.json` files, prices each changed model from
  measured cost history (`QUERY_ATTRIBUTION_HISTORY`) and Snowflake `EXPLAIN`, and
  reports a monthly range with its basis, or "not sized" when evidence is missing.
  Markdown or JSON; sticky PR comment; gate on cost (`--fail-above`) or on rule
  severity (`--fail-on`). Exit codes: 0 pass, 1 gate failed, 2 usage, 3 snowgate error.
- Rules SG001-SG010, no Snowflake access needed: materialization changes, missing or
  removed incremental filters, cartesian joins, bigger warehouses, `full_refresh` left
  on, `MERGE` without `incremental_predicates`, clustering added, tags changed, and
  `unique_key` changed or removed on a merging incremental model, and dynamic tables
  (a model turned into one, a shorter `target_lag`, `refresh_mode` FULL). Opt out per
  model with `-- snowgate:ignore SG00x` or `meta.snowgate_ignore`.
- `snowgate history`: builds cost history from Snowflake or from a Snowsight CSV
  (`snowgate sql history` prints the query), split into dbt runs by session;
  `--since` / `--until` windows. Rows are read one at a time: a million-row export
  (250 MB) needs about 0.7 GB of memory.
- `snowgate audit`: most expensive models, ghost models still running in Snowflake,
  tables rebuilt many times a day, and risks already merged.
- `snowgate verify`: compares a saved forecast with billed cost before and after the
  merge.
- The gate no longer shows a plain pass over changes it could not price: with a cost
  limit, a pass names how many changes were not sized and not counted.
  `--fail-on-unsized` makes those fail; `--gate-on high` compares the limit with the top
  of the range instead of the estimate. Action inputs `fail-on-unsized` and `gate-on`.
- Lower bounds: when a changed query's plan gains a join, sort, window or count of
  distinct values, scanned bytes do not show that work, so the forecast is marked "or
  higher" and shows no range (`lower_bound` in JSON). The gate counts it at the figure
  shown and says so; `--fail-on-unsized` fails on it. `COUNT(DISTINCT ...)` added to an
  aggregate is now read from the plan: two of them over the same bytes billed 13x in
  the benchmark, where bytes forecast 1.3x.
- `examples/workflows/snowgate-verify.yml`: a scheduled workflow that posts forecast
  vs billed cost on each pull request a week after it merges.
- `snowgate doctor`: checks the setup (connection, grants, dbt's `node_id` comment,
  attribution lag, EXPLAIN on the project's models) and prints the fix for what is
  missing. Missing `SNOWFLAKE_*` variables are named instead of raising `KeyError`.
- GitHub Action: builds and caches history itself (`history-from-snowflake`), runs
  EXPLAIN, comments, gates, and outputs the forecast JSON.
- New-model sizing calibrated per EXPLAIN byte on table models with measured cost, on
  the warehouse where models without an override run.
- Idle time for a model moved to a warehouse nothing else uses: each run is priced as a
  session (query plus the idle tail measured in `WAREHOUSE_EVENTS_HISTORY`) at the
  hourly rate the warehouse meter billed, so Gen2 pricing is measured, not assumed.
  `snowgate sql warehouses` and `history --warehouses-csv` for the CSV route.
- Dynamic tables priced from their refreshes (`DYNAMIC_TABLE_REFRESH_HISTORY` joined to
  `QUERY_ATTRIBUTION_HISTORY`): removed, turned into a view or table, a new
  `target_lag`, `refresh_mode` FULL, or a warehouse change. `snowgate sql
  dynamic-tables` and `history --dynamic-csv` for the CSV route.
- `check --ci-run-results` (Action input `ci-run-results`): prices changed models from
  the pull request's own dbt build. Time per model comes from
  `INFORMATION_SCHEMA.QUERY_HISTORY` (no lag) or dbt's timing, priced at the credits per
  second the account billed for that kind of run (full build or incremental). A
  from-scratch CI build is not used for a model production runs incrementally.
- Time is compared as warehouse time: execution seconds discounted at each moment for
  the queries executing on the warehouse (divided by their number to the power 0.75), in
  the history query and in the CI lookup alike. A quiet CI build and a busy production
  run do not compare in raw seconds (measured: 0.4 to 0.8x for unchanged models built
  alone); in warehouse time 17 builds of unchanged models read 0.93 to 1.56x.
- Unchanged table models downstream of a change are priced from the same CI build when
  it ran them and they took at least 2x more or less warehouse time than in production
  (unchanged inputs measured 0.93 to 1.56x); the report counts the ones inside that band.
- A CI build that read a leftover table is named: when dbt's compiled SQL in
  `run_results.json` shows a model read a relation in the build's own schema that the
  run did not make (`--defer` without `--favor-state` does this), the model's basis and
  the report say which. On the test account such a table, ten times the size of
  production's, made a forecast four times too high.
- SQL changes read the EXPLAIN plan, not only its total bytes: tables are weighted by
  the columns the query reads, and a plan that gains a join, sort or window gets a wider
  range.
- Table to incremental: sized as a range from EXPLAIN's byte ratio to no saving,
  instead of the byte ratio +/-50%.
- A change to `incremental_strategy`, `unique_key`, `incremental_predicates`,
  `cluster_by` or `automatic_clustering` alone is "not sized" instead of "no change".
- A deleted `is_incremental()` filter on a model that stays incremental is sized from
  EXPLAIN, not from the model's first full build: every run now merges the whole
  source, which billed 1.7-10.5x what the first build predicted.
- Release workflow: PyPI Trusted Publishing on a version tag, with a manual dry run.
- Found by running snowgate as a new user would, on a real pull request against a real
  account (2026-12-13):
  - A pull request comment that cannot be posted (a read-only token, which every pull
    request from a fork gets) is a warning. It used to end the run with exit 3, on a
    change that passed.
  - A usage mistake never exits 1, the gate-failed code: a malformed
    `--warehouse-size`, `--since` without `--until`, and a missing Snowflake connector
    did.
  - SG004 sizes a move off the profile's default warehouse from the cost history, and
    takes a named warehouse's size from the history when `--warehouse-size` is not
    passed. It used to say "size unknown" next to a cost table that had sized the move.
  - `snowgate audit` lists as ghosts only models of the audited project. Models of
    other dbt projects on the same account are counted in one line.
  - A file that is not a dbt manifest (another dbt artifact, for example) and a CSV
    that is not the export of `snowgate sql` are errors. They used to read as an empty
    project and an empty history.
  - The report no longer says changed queries were compared with EXPLAIN when no
    EXPLAIN ran. Small numbers in the audit are never in exponent form.
  - `snowgate verify` counts a removed model as inside when it stopped running. Its
    forecast is one figure with no range, so the saving measured in another window
    never matched it and every removal read as a miss. "Stopped" needs evidence:
    the time after the merge must hold at least two of the model's usual runs, with
    other models measured there; before that the verdict is `no data`.
  - A history CSV whose timestamps a spreadsheet rewrote is refused with the file,
    line and column, and what to do (use the file as Snowsight downloaded it).
  - `python -m snowgate` works.
- `examples/workflows/snowgate-no-credentials.yml`: the rules and prices from a
  committed history file, with no Snowflake credentials in CI.
- Manifests of dbt-core 1.2 to 1.12 give the same report on the demo project; tests keep
  the oldest layout (1.2) and the last before the current one (1.7).
- Tested on Python 3.10 to 3.14; CI runs 3.10, 3.12, 3.13 and 3.14.
