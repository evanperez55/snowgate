# How the rules are tested on real projects

Two questions for every rule: does it stay quiet on healthy projects (false alarms),
and does it fire when someone makes the mistake (misses)? Both were measured on
2026-12-06 on three public dbt projects, from `dbt parse` manifests (no warehouse):

| Project | Commit | Models | Parsed with |
|---|---|---|---|
| [cal-itp/data-infra](https://github.com/cal-itp/data-infra) (`warehouse/`) | f38ab2b5 | 628 | dbt-bigquery 1.10 |
| [mitodl/ol-data-platform](https://github.com/mitodl/ol-data-platform) (`src/ol_dbt`) | 94d6386bda | 874 | dbt-duckdb 1.11 (the project's own lint target) |
| [fivetran/dbt_hubspot](https://github.com/fivetran/dbt_hubspot) | f8448af0eb | 176 | dbt-snowflake 1.12, placeholder profile |

The commit ids in these tables are the tested projects' own and can be looked up in
their repositories. Commit ids of snowgate itself (for example "run once on b515dc3")
are from its development history before the first public release. This repository
starts at 0.1.0 and does not contain that history, so those ids cannot be looked up
here; they are kept as the record of which rules produced each result.

## False alarms: `snowgate audit`

The audit treats every model as new, so each rule looks at the whole project.

| Project | Findings |
|---|---|
| cal-itp | 1: `fct_bigquery_data_access_referenced_tables` is incremental with no `is_incremental()` filter. Real. |
| MIT | 0 (25 before this round of fixes: deliberate CROSS JOINs, joins against macro output, `full_refresh` on a table) |
| HubSpot | 0 |

Zero is only good news if the rules looked: MIT has 23 incremental models and HubSpot
12, and SG002 counts every one as filtered. MIT's 9 that filter through macros use three
staging macros, read by hand: each adds a `where`/`and` clause under `is_incremental()`.

## Misses: seeded mistakes

`scripts/seeded_check.py` makes one mistake at a time in a real model, diffs the
result against the original manifest the way `snowgate check` does, and runs the rules.

| Mistake | cal-itp | MIT | HubSpot |
|---|---|---|---|
| SG001: incremental model turned into a table | 62 of 62 | 23 of 23 | 12 of 12 |
| SG002: the `{% if is_incremental() %}` filter deleted | 2 of 2 | 12 of 14 | 12 of 12 |
| SG003: the `ON` of an inner join deleted | 12 of 12 | 219 of 219 | none to try |

- The two SG002 "misses" are edits that left a real filter in place (a compound
  `if is_incremental() and ...` guard; a filter inside a called macro). snowgate was
  right; read by hand.
- SG003 cannot read 1 cal-itp and 7 MIT models of those it would have edited: their
  SQL does not parse once Jinja is flattened. They are counted apart, not as catches.
  (3 and 10, with 10 of 10 and 216 of 216 caught, before the second round's Jinja
  flattening change below.)
- HubSpot: the script edits only inner joins with a one-line condition; HubSpot's
  models have none.
- The first run of this test caught SG002 in 18 of 28 models: any mention of
  `is_incremental()` (a schema check, a lookback variable) counted as a filter. It also
  missed a missing `ON` when the joined CTE was entirely a macro. Both fixed, with tests.

## Real changes: history replay

`scripts/replay_history.py` runs `snowgate check` on each of a project's last 100
first-parent commits that touched its models, macros or `dbt_project.yml`, comparing
each commit with its parent (rules only; no history, no Snowflake). Every finding was
read against the commit, and every cost-related config change that drew no finding was
listed and checked.

| Project | Commits | Commits that changed models | Findings | Read by hand |
|---|---|---|---|---|
| cal-itp | 100 | 82 | 6 in 5 commits: SG001 x5 (3 table -> incremental and 1 view -> incremental as info, incremental -> view as medium), SG007 x1 (new `cluster_by`) | All real config changes. |
| MIT | 100 | 60 | 16 in 3 commits, all SG008: models newly tagged `qa_scheduled` | All real: the project's Dagster schedule selects `+tag:qa_scheduled`, and each commit says it moves models onto that daily schedule. |
| HubSpot | 88 (27 do not parse with dbt 1.12, 1 is the first commit) | 41 | 0 | One miss, fixed: see below. |

No SQL edit in any of the three histories drew a false alarm.

Config changes with no finding, all checked:

- cal-itp: `full_refresh` unset -> `false` (16; protects a table from rebuilds), strategy
  -> `microbatch` or `insert_overwrite` (14), `unique_key` dropped with those moves (5).
- MIT: `unique_key` dropped on three table models (tables never read it); `unique_key`
  changed on an incremental model in a commit that also requires one manual
  `--full-refresh` (`c860e0b3dc`). SG009 (added 2026-12-06) now notes a changed or
  removed key on a merging incremental model. Re-run over the cached manifests of
  all three replays: one new finding, this commit; cal-itp's 5 keys dropped with a
  move to microbatch or insert_overwrite stay quiet (those strategies never read
  the key), and so do the MIT tables.
- HubSpot: `int_hubspot__deals_enhanced` went from ephemeral to table (`428e9c37aa`), a
  new build on every run. SG001 now notes ephemeral -> table or incremental as it does
  for views, and the reverse as medium (commit 37510b9, with tests).

Rules used: cal-itp on 8de903e and dc0ce7f (identical results); MIT and HubSpot on the
rules of dc0ce7f, unchanged through 1e3eb03. The HubSpot commits that do not parse date
from 2020-2021 and use syntax dbt 1.12 dropped; they are counted, not checked.

## Second round: Snowflake projects, with a held-out set (2026-12-06)

Only HubSpot above is a Snowflake project, and all three had been used to fix the rules.
So the second round split five public dbt-on-Snowflake projects before any was parsed:
two to develop against (fixes allowed), three held out, to be run once on frozen rules
and reported as found. All parsed with dbt-snowflake 1.12 and a placeholder profile.

| Project | Set | Commit | Models |
|---|---|---|---|
| [dagster-io/dagster-open-platform](https://github.com/dagster-io/dagster-open-platform) (`dagster_open_platform_dbt`) | development | bdebb73 (the last with its models public) | 88, plus 10 one-line stand-ins for models the public mirror never had |
| [sfc-gh-dflippo/snowflake-dbt-demo](https://github.com/sfc-gh-dflippo/snowflake-dbt-demo) | development | bf740e3442 | 42, plus 11 from dbt_artifacts |
| [Jam516/BundleBear](https://github.com/Jam516/BundleBear) | held out | 0848c5250b | 160 (137 incremental) |
| [get-select/dbt-snowflake-monitoring](https://github.com/get-select/dbt-snowflake-monitoring) | held out | ff52462722 | 25 |
| [stewartbryson/dbt-tpcdi](https://github.com/stewartbryson/dbt-tpcdi) | held out | 99ff0ea85c | 45 (44 dynamic tables) |

### Development set: what it found, and the fixes (commit b515dc3)

- SG002 fired on 12 models that need no `is_incremental()` filter: dbt_artifacts' 11
  result tables (`select null ... where 1 = 0`, filled by a hook) and a model reading a
  Snowflake stream. A model that reads no table, or reads a stream or a `CHANGES`
  clause, is now treated as reading only new rows.
- SG002 missed 3 seeded deletions: `is_incremental()` inside a `config()` hook string
  counted as a filter; so did SQL captured by `{% set %}...{% endset %}` (run as its own
  query, not written into the model); and so did an SCD macro's
  `select <keys> from {{ this }}` (the existing rows it compares against; the source is
  still read in full). All three fixed; a watermark (`max()` from `{{ this }}`) still
  counts. The same fixes surfaced 4 real findings the old reading had hidden (a full
  reload behind a delete hook, a sequence-keyed model, two SCD models).
- SG003's Jinja flattening kept every `{% if %}` branch, writing two SELECTs or
  `"database" database` where dbt renders one. It now keeps the first branch and drops
  captured SQL. Readable models: cal-itp 519 -> 532, MIT 838 -> 855, HubSpot 159 -> 171,
  dagster 87 -> 88, demo 38 -> 51 of 53 (the other 2 are Python models).
- One dagster commit added a project-wide tag: 96 identical SG008 findings, one row per
  model. Identical findings now share a row; cost tables show the 50 largest changes and
  sum the rest; the comment is cut to GitHub's 65,536-character limit as a last resort.

Regression on the first round's three projects: audits and history replays unchanged;
seeded SG003 catches went up (above).

| Development set | dagster | demo |
|---|---|---|
| Audit | 12 SG006 (info), all real | 6 SG002, 14 SG006, all real |
| Seeded SG001 / SG002 / SG003 | 13 of 13 / 13 of 13 / 6 of 6 | 27 of 27 / 9 of 9 / 5 of 5 |
| History replay | 7 commits, 1 with findings: the 96 SG008 above, real | 100 commits (9 do not parse), 20 with findings, see below |

Demo replay, read against each commit: SG002 x30 (the 7 models with no filter, each
time they changed), SG004 x95, SG008 x49 (tag changes), SG001 x14, SG006 x11, SG009 x3
(keys moved to surrogate keys), real, with two exceptions in SG004:

- `DFLIPPO_WH -> dflippo_wh` (1): the same warehouse, since unquoted Snowflake names
  ignore case. A false alarm, fixed after this round.
- `default -> placeholder` (21): the project set `+snowflake_warehouse: "{{ target.warehouse }}"`,
  which names the profile's own warehouse and changes nothing. A manifest does not record
  the profile's warehouse, so snowgate cannot tell; one grouped row in the comment.

The 9 commits that do not parse carry a singular test that asserts macro output at parse
time and fails under a placeholder profile.

### Held out: run once on b515dc3

| | BundleBear | dbt-snowflake-monitoring | dbt-tpcdi |
|---|---|---|---|
| Audit | 48 SG006 (info) | 8 SG006 (info) | none |
| Seeded SG001 | 137 of 137 | 9 of 9 | none to try |
| Seeded SG002 | 137 of 137 | 9 of 9 | none to try |
| Seeded SG003 | 20 of 20 (13 unreadable) | 3 of 3 | 2 of 2 |
| SG003 can read | 149 of 160 | 25 of 25 | 45 of 45 |
| History replay | 100 commits, 23 with findings | 100 commits, 10 with findings | 27 commits, 3 with findings |

Every SG006 finding is a keyed MERGE without `incremental_predicates`; every keyed MERGE
that has them (77 in BundleBear) stayed quiet. Replay findings, read against each commit:

- BundleBear: SG006 x66 and SG001 x34 (33 table -> incremental, 1 incremental -> table),
  all real; SG009 x14: a key removed from 6 merging models (they now only insert) and a
  key widened on 8, both real; SG003 x5, info: new explicit `CROSS JOIN`s (4 with a list
  of chains, 1 with a summary a `WHERE` narrows to one row), noted by design ("fine when
  intended").
- dbt-snowflake-monitoring: SG006 x10 and SG001 x4, real; SG003 x2: one info (an explicit
  `CROSS JOIN` with a distinct list), real, and one medium, **a false alarm**: a join
  without a condition against `latest_remaining_balance_daily`, which is one row
  (`qualify row_number() over (order by date desc) = 1`). SG003 knows `limit 1` and an
  ungrouped aggregate as one row, not this. (`6c440e1c2b`)
- dbt-tpcdi: SG004 x44 (every model moved to a new warehouse) and SG001 x6, real.

Config changes with no finding: 83 BundleBear models gained `incremental_predicates`
(a cost cut); one BundleBear table changed its `unique_key` and `cluster_by` (a table is
rebuilt every run: neither adds a recurring cost).

What the held-out set shows that the rules do not cover: Snowflake dynamic tables.
dbt-tpcdi turned all 44 models from tables into dynamic tables, which refresh on their
own schedule (`target_lag`) outside dbt runs; snowgate said nothing about that change.

Stopping rule (written before the run): the held-out projects need no parser fix and show
no new kind of false alarm. Not met: one new kind of false alarm. SG003 unreadable
models in BundleBear (11: a date literal comparison in 8 models, a UNION in 3) are a
coverage gap, not a false alarm. A third round is registered (fivetran/dbt_shopify,
fivetran/dbt_salesforce, ScalefreeCOM/datavault4dbt-snowflake-demo) for after the
fixes.

### After the second round

Fixed once the held-out results above were written down (these fixes have not met a
held-out project yet; the third round is for that):

- SG003 treats `qualify row_number() over (order by ...) = 1` with no `PARTITION BY` as
  one row (`rank()` and partitioned windows still count as many rows). The held-out
  false alarm is gone.
- SG004 ignores a warehouse renamed only in case (unquoted names).
- SG010 (new): a model turned into a dynamic table, a dynamic table's `target_lag`
  shortened or moved off `downstream`, `refresh_mode` changed to FULL, or a new dynamic
  table (a note). Cost estimates leave dynamic tables not sized: Snowflake refreshes
  them outside dbt runs, so the dbt run history does not hold their cost.

Replays on these rules: the monitoring false alarm and the demo's case-only warehouse
change are gone; SG010 fires on all 44 dbt-tpcdi models moved to dynamic tables and on
4 demo changes (2 new dynamic tables, 1 table moved to one, 1 lag changed from
`DOWNSTREAM` to `'10 minutes'` in a commit titled "updated to DOWNSTREAM target lag":
the diff goes the other way). Nothing else changed in any replay, audit or seeded check.

## Third round: held out, run once on fe27d6b (2026-12-06)

Three more public dbt projects that run on Snowflake, named before any was cloned or
parsed, run once on the rules above (frozen at fe27d6b) and reported as found. The two
Fivetran packages were parsed from the package root (their `integration_tests` install
the parent folder, which recurses on Windows); the datavault demo's packages were
installed with git, since one exceeds Windows' path limit under `dbt deps`.

| | [fivetran/dbt_shopify](https://github.com/fivetran/dbt_shopify) | [fivetran/dbt_salesforce](https://github.com/fivetran/dbt_salesforce) | [ScalefreeCOM/datavault4dbt-snowflake-demo](https://github.com/ScalefreeCOM/datavault4dbt-snowflake-demo) |
|---|---|---|---|
| Models | 115 | 24 | 45 |
| Audit | none | none | none |
| Seeded SG001 / SG002 / SG003 | 2 of 2 / 2 of 2 / none to try | none / none / 1 of 1 | 26 of 26 / none / none to try |
| SG003 can read | 110 of 115 | 20 of 24 | 45 of 45 |
| History replay | 69 commits (16 do not parse), 2 with findings | 36 commits (10 do not parse), 1 with findings | 10 commits (6 do not parse), 1 with findings |

Replay findings, read against each commit, all real:

- dbt_shopify: a release that raised its `shopify_source` dependency from 0.11 to 0.12,
  which turned 32 staging models from tables into views (SG001 medium x32); in the same
  release `cluster_by` on 6 models (SG007 x6), 6 tables made incremental and one
  ephemeral model made a table (SG001 info x7). A later bug fix titled "Remove
  incremental logic" turned 4 incremental models back into tables (SG001 high x4).
- dbt_salesforce: two ephemeral models made tables (SG001 info x2).
- datavault demo: four staging tables made views (SG001 medium x4).

Config changes with no finding: none. Commits that do not parse: old package releases
that refuse dbt 1.12 ("This version of dbt is not supported") and, in the datavault
demo, commits whose models reference models not yet written.

SG003 cannot read 9 of the 139 Fivetran models: a macro stands in for a whole clause
(`{{ dbt_utils.group_by(n=5) }}` after a join) or appends columns inside `PARTITION BY`.
It says nothing on those models: a coverage gap, as in the second round, not a false
alarm.

Stopping rule: no new kind of false alarm, and no fix was needed to read these projects
(the SG003 gap above is the same kind the second round recorded). By that reading the
rule is met on these three projects; the rules are not changed after this round.

## What this does not show

- Cost accuracy: see [VALIDATION.md](VALIDATION.md).
- Mistakes the edits do not model: a filter that no longer narrows anything, a join on
  the wrong key, a join that fans out rows.
- SG003 parses SQL. From a `dbt parse` manifest it can read 532 of 628 cal-itp models
  (the rest is BigQuery syntax; snowgate targets Snowflake), 855 of 874 MIT and 171 of
  176 HubSpot models (519, 838 and 159 before the second round below; HubSpot 138 before
  the PARTITION BY and stacked-macro fixes). With a compiled manifest (the GitHub Action compiles both sides)
  it reads the compiled SQL instead. The other rules read config and raw text.

## Reproduce

```bash
# In a scratch folder, with dbt-core 1.12, dbt-duckdb and dbt-trino installed (the set
# used here). Parsing connects to nothing.
git clone https://github.com/mitodl/ol-data-platform
git -C ol-data-platform checkout 94d6386bda
(cd ol-data-platform/src/ol_dbt && dbt deps && dbt parse --target sqlfluff)

# In the snowgate checkout:
uv run snowgate audit --manifest <scratch>/ol-data-platform/src/ol_dbt/target/manifest.json
uv run python scripts/seeded_check.py <scratch>/ol-data-platform/src/ol_dbt/target/manifest.json
```
