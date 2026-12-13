# Demo fixtures

- `base_manifest.json`, `head_manifest.json`: real dbt 1.12 output from `scripts/build_demo.py`
  (examples/shop and the examples/shop-pr overlay), trimmed to model nodes.
- `history.json`, `explain.json`: SYNTHETIC numbers chosen to look like a mid-size
  Snowflake account (hourly incremental fact table on a MEDIUM warehouse). Not measured
  on any real account. Used by tests and the README demo only.
