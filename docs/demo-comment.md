<!-- snowgate:report -->
## ❄️ snowgate: +$6,734/month (range +$815 to +$39,715)

**Gate: ❌ failed:** estimated increase +$6,734/month is above the $500/month limit.

| Model | Change | Monthly cost change | Basis |
|---|---|---|---|
| `fct_order_events` | New model | **+$4,050**<br><sub>+$810 to +$20,250</sub> | Rough: scans 300 GB per run, runs at the project's median frequency (24/day). With no history for this model, EXPLAIN sizes it to within about 5x. Credits per byte from EXPLAIN on 1 table model with measured cost on MEDIUM. |
| `fct_orders` | SQL changed, incremental -> table | **+$1,967**<br><sub>~$0 to +$15,876</sub> | full rebuild: EXPLAIN assigns 600 GB vs 12 GB (50x), an upper bound: time grows less than bytes because incremental merges have fixed costs. Today: 24 runs/day. |
| `customer_region_matrix` | New model | **+$675**<br><sub>+$135 to +$3,375</sub> | Rough: scans 50 GB per run, runs at the project's median frequency (24/day). With no history for this model, EXPLAIN sizes it to within about 5x. Credits per byte from EXPLAIN on 1 table model with measured cost on MEDIUM. |
| `dim_customers` | warehouse TRANSFORM_WH -> TRANSFORM_XL_WH, cluster_by changed | **+$108**<br><sub>~$0 to +$216</sub> | warehouse MEDIUM -> XLARGE (4x credits/hour); TRANSFORM_XL_WH runs no other model in the history, so each run may also pay to resume it (60-second minimum, in the range) and to idle until auto-suspend (not in the range); its cluster_by also changed, which this does not include. Today: 1 runs/day. |
| `legacy_region_report` | Model removed | **-$86** | Saves its measured cost (24 runs/day). |
| `agg_daily_revenue` | SQL changed | **+$20**<br><sub>-$44 to +$84</sub> | new SQL: scans 9.5 GB vs 8 GB (1.19x). Today: 24 runs/day. |

### Findings

| | Rule | Model | What | Suggested fix |
|---|---|---|---|---|
| 🔴 | SG004 | `dim_customers` | Warehouse changed TRANSFORM_WH (MEDIUM) -> TRANSFORM_XL_WH (XLARGE): 4x credits per hour. Cost rises unless the query speeds up by the same factor. | Benchmark the model on both sizes before switching. |
| 🔴 | SG002 | `fct_order_events` | Incremental model has no is_incremental() filter: each run reads the full source, so it costs as much as a table plus a merge. | Add `{% if is_incremental() %} where <ts> > (select max(<ts>) from {{ this }}) {% endif %}`. |
| 🔴 | SG001 | `fct_orders` | Materialization changed incremental -> table: the model will rebuild from scratch on every run instead of processing new rows. | Keep it incremental, or confirm the full rebuild cost is intended. |
| 🟠 | SG007 | `dim_customers` | cluster_by added (region): Automatic Clustering bills background credits whenever the table changes, outside your dbt runs. | Check that queries filter on the clustering key and the table is large. |
| 🔵 | SG003 | `customer_region_matrix` | New cross join with `(SELECT DISTINCT region FROM "shop"."main"."stg_customers") AS r`: every row is paired with every row. | Fine when intended (a date spine, a short list). Its size shows in the cost estimate when the model is sized. |
| 🔵 | SG006 | `fct_order_events` | MERGE without incremental_predicates scans the whole target table on every run to match unique keys; cost grows with table size. | Add `incremental_predicates` limiting the target scan (e.g. last 7 days). |

<details><summary>How snowgate estimates</summary>

- Credit price: $3.00 per credit. Month = 30 days.
- Baselines: measured cost of each model over the last 30 days (4 models, generated demo data (synthetic)), from QUERY_ATTRIBUTION_HISTORY. That excludes warehouse idle time, so real bills run somewhat higher.
- Changed queries are compared with Snowflake `EXPLAIN` (bytes after pruning, no warehouse used). Bytes are a proxy for compute, hence the ranges.

</details>
