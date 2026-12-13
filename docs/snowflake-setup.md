# Snowflake setup

snowgate needs to read two things:

1. **Cost history**: `SNOWFLAKE.ACCOUNT_USAGE.QUERY_HISTORY` and
   `QUERY_ATTRIBUTION_HISTORY`, to learn what each dbt model costs today.
2. **Query plans**: `EXPLAIN` on your models' compiled SQL, to see how much data a
   changed model would scan. EXPLAIN compiles the query; it does not run it and does not
   need a running warehouse.

It never reads table contents, and it never writes anything.

## Option A: no credentials at all (Snowsight export)

```bash
snowgate sql history --days 30 > history.sql
```

Paste `history.sql` into a Snowsight worksheet, run it, download the result as CSV, then:

```bash
snowgate history --from-csv results.csv --days 30 --output snowgate-history.json
```

Commit `snowgate-history.json` or upload it as a CI artifact, and refresh it weekly. In
this mode snowgate prices removals and warehouse changes from history and flags risky
changes, but cannot size new or rewritten queries (that needs EXPLAIN).

## Option B: a read-only role for CI

Run as `ACCOUNTADMIN` (or a role that can grant these privileges). Replace the database
and schema names with your production ones.

```sql
create role if not exists snowgate;

-- 1. Cost history (ACCOUNT_USAGE views).
grant imported privileges on database snowflake to role snowgate;

-- 2. EXPLAIN needs the same object privileges as the query it explains.
grant usage on database analytics to role snowgate;
grant usage on all schemas in database analytics to role snowgate;
grant select on all tables in database analytics to role snowgate;
grant select on all views in database analytics to role snowgate;
grant select on future tables in database analytics to role snowgate;
grant select on future views in database analytics to role snowgate;
-- Repeat for each database your models read from (raw / source databases too).

-- 3. A small warehouse for the daily history query (EXPLAIN does not use it).
create warehouse if not exists snowgate_wh
  warehouse_size = xsmall auto_suspend = 60 auto_resume = true initially_suspended = true;
grant usage on warehouse snowgate_wh to role snowgate;

-- 3b. Optional, for --ci-run-results: see the queries your CI's dbt user ran, to read
-- how long each changed model took in the pull request's build. Not needed when
-- snowgate and dbt connect as the same user.
grant monitor on warehouse ci_wh to role snowgate;

-- 4. A service user with key-pair auth.
create user if not exists snowgate_ci
  type = service
  default_role = snowgate
  default_warehouse = snowgate_wh
  rsa_public_key = '<contents of snowgate_key.pub without header lines>';
grant role snowgate to user snowgate_ci;
```

Then check the setup from where snowgate will run (your laptop, or a CI step):

```bash
snowgate doctor --manifest target/manifest.json
```

It reports, with the fix for anything missing: the connection and warehouse, whether
dbt's queries carry `node_id`, whether `QUERY_ATTRIBUTION_HISTORY` is readable and how
far behind it is, the optional views (warehouse sessions, dynamic tables), whether this
role sees the CI user's queries, and whether EXPLAIN works on your models. Exit code 0
when snowgate can price changes, 3 when something required is missing.

Generate the key pair:

```bash
openssl genrsa 2048 | openssl pkcs8 -topk8 -inform PEM -out snowgate_key.p8 -nocrypt
openssl rsa -in snowgate_key.p8 -pubout -out snowgate_key.pub
```

Use a separate service user as above, not a person's login. Trial sign-ups store the
login name in lowercase (`select current_user()` shows `jsmith`, not `JSMITH`), and
statements like `identifier(current_user())` then resolve to the uppercase name and fail.
If key-pair login fails with `JWT token is invalid`, first check that the public key is
set on that user (`desc user snowgate_ci`, property `RSA_PUBLIC_KEY_FP`).

Store `snowgate_key.p8` as the `SNOWGATE_PRIVATE_KEY` repository secret, and the account
identifier and user name as `SNOWFLAKE_ACCOUNT` and `SNOWGATE_USER`.

### Environment variables snowgate reads

| Variable | Meaning |
|---|---|
| `SNOWFLAKE_ACCOUNT` | Account identifier, e.g. `myorg-myaccount` |
| `SNOWFLAKE_USER` | User name |
| `SNOWFLAKE_PRIVATE_KEY_PATH` | Path to the `.p8` key (preferred) |
| `SNOWFLAKE_PRIVATE_KEY_PASSPHRASE` | Only if the key is encrypted |
| `SNOWFLAKE_PASSWORD` | Used when no key path is set |
| `SNOWFLAKE_ROLE`, `SNOWFLAKE_WAREHOUSE` | Optional |
| `SNOWGATE_CREDIT_PRICE` | USD per credit (default 3.00) |

With `--ci-run-results` and a connection it also reads
`INFORMATION_SCHEMA.QUERY_HISTORY` for the minutes of the pull request's dbt build:
statement type, execution time and warehouse of the queries dbt tagged with each model,
and the start and end of every query it can see in those minutes, to know how many were
sharing the warehouse. Query text is used only to find dbt's `node_id` comment. With
`MONITOR` on the CI warehouse that count includes other users' queries; without it, a CI
build that shared its warehouse with other users reads somewhat high.

## What it costs to run snowgate

- **EXPLAIN** runs in Snowflake's cloud services layer, which is free up to 10% of your
  daily warehouse usage. A pull request issues one or two EXPLAINs per changed model.
- **The history query** scans 30 days of `QUERY_HISTORY` once a day on an XSMALL
  warehouse. We expect it to be small but have not yet measured it on a large account;
  `snowgate` tags its own queries `QUERY_TAG = 'snowgate'`, so you can check the real
  cost in `QUERY_HISTORY`. Cache it as the example workflow does.

## Known limits

- `QUERY_ATTRIBUTION_HISTORY` lags by up to a few hours, leaves out warehouse idle time,
  and attributes nothing to queries shorter than about 100 ms. Baselines are therefore
  a floor: your bill is somewhat higher.
- Idle time is sized only for a model moved to a warehouse no other model uses, from
  `WAREHOUSE_EVENTS_HISTORY` (resume and suspend times) and
  `WAREHOUSE_METERING_HISTORY`, both covered by the grant above. If they cannot be read,
  `snowgate history` warns and that case falls back to the 60-second resume minimum. With
  a CSV history, add `snowgate sql warehouses` exported as `--warehouses-csv`.
- Dynamic tables are priced from `DYNAMIC_TABLE_REFRESH_HISTORY`, covered by the grant
  above, matched to models by their table name (`relation_name` in the manifest).
  Refreshes with no new data (`NO_DATA`) run without a warehouse and cost nothing there.
  If the view cannot be read, `snowgate history` warns and dynamic tables are not sized.
  With a CSV history, add `snowgate sql dynamic-tables` exported as `--dynamic-csv`.
- Models are matched to queries through the JSON comment dbt adds to every query
  (`node_id`). If your project disables or replaces `query-comment`, put `node_id` in the
  query tag instead.
- If a pull request changes an upstream model and a downstream model together, EXPLAIN of
  the downstream model reads the production version of the upstream one.
- Unchanged models downstream of a change are priced only from a CI build that ran them
  (`--ci-run-results`), only when they rebuild fully on every run, and only when the
  build took at least 2x more or less warehouse time than production. Without that
  build they are not priced, even when the change gives them more rows to read.
- `INFORMATION_SCHEMA.QUERY_HISTORY` keeps 7 days and returns at most 10,000 queries per
  lookup, of every kind. snowgate asks only for the minutes of the CI build, and when a
  lookup comes back full it halves the window and reads each half again (up to 64
  lookups). On an account busier than that, models it cannot find fall back to dbt's
  timing and the report says so.
