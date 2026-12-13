<!-- snowgate:audit -->
## ❄️ snowgate audit

**$504/month** measured across 3 of 7 models (last 30 days, $3.00/credit, warehouse idle time not included).

### Where to look first
- **1 ghost model(s), $86/month**: still running in Snowflake but no longer in this project.
- **2 table(s) rebuilt 4+ times a day, $432/month**: incremental candidates.

### Most expensive models

| Model | Materialized | Runs/day | Credits/run | Warehouse | Per month |
|---|---|---|---|---|---|
| `fct_orders` | table | 24 | 0.15 | TRANSFORM_WH (MEDIUM) | $324 |
| `agg_daily_revenue` | table | 24 | 0.05 | TRANSFORM_WH (MEDIUM) | $108 |
| `dim_customers` | table | 1 | 0.8 | TRANSFORM_WH (MEDIUM) | $72 |

### Ghost models (running, but not in the project)

| Model | Runs/day | Per month |
|---|---|---|
| `model.shop.legacy_region_report` | 24 | $86 |

Usually an old job, another branch's schedule, or a second project with the same model names. Find the job by `node_id` in `QUERY_HISTORY` and turn it off.

### Tables rebuilt many times a day

| Model | Runs/day | Per month | Suggestion |
|---|---|---|---|
| `fct_orders` | 24 | $324 | Make it incremental, or run it less often if readers can wait. |
| `agg_daily_revenue` | 24 | $108 | Make it incremental, or run it less often if readers can wait. |

### Risky patterns already in the project

| | Rule | Model | Model cost/month | What | Suggested fix |
|---|---|---|---|---|---|
| 🔴 | SG002 | `fct_order_events` | not measured | Incremental model has no is_incremental() filter: each run reads the full source, so it costs as much as a table plus a merge. | Add `{% if is_incremental() %} where <ts> > (select max(<ts>) from {{ this }}) {% endif %}`. |
| 🔵 | SG006 | `fct_order_events` | not measured | MERGE without incremental_predicates scans the whole target table on every run to match unique keys; cost grows with table size. | Add `incremental_predicates` limiting the target scan (e.g. last 7 days). |

