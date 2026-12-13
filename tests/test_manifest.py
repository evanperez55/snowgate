from __future__ import annotations

from snowgate.manifest import Model, diff_manifests, models_from_manifest


def _node(uid: str, raw: str, **config) -> dict:
    return {
        "resource_type": "model",
        "name": uid.rsplit(".", 1)[-1],
        "raw_code": raw,
        "config": {"materialized": "table", **config},
        "depends_on": {"nodes": []},
        "checksum": {"checksum": str(hash(raw))},
    }


def _models(**nodes) -> dict[str, Model]:
    return models_from_manifest({"nodes": nodes})


def test_real_manifests_load(demo_paths):
    from snowgate.manifest import load_manifest

    base = load_manifest(demo_paths["base"])
    head = load_manifest(demo_paths["head"])
    assert "model.shop.fct_orders" in base
    assert base["model.shop.fct_orders"].materialized == "incremental"
    assert head["model.shop.fct_orders"].materialized == "table"
    assert base["model.shop.fct_orders"].compiled_code
    assert base["model.shop.fct_orders"].warehouse == "TRANSFORM_WH"
    assert "model.shop.stg_orders" in base["model.shop.fct_orders"].depends_on


def test_demo_diff_kinds(demo_changes):
    kinds = {c.name: c.kind for c in demo_changes}
    assert kinds == {
        "agg_daily_revenue": "modified",
        "customer_region_matrix": "added",
        "dim_customers": "modified",
        "fct_order_events": "added",
        "fct_orders": "modified",
        "legacy_region_report": "removed",
    }


def test_config_block_edit_is_not_a_sql_change(demo_changes):
    dim = next(c for c in demo_changes if c.name == "dim_customers")
    assert dim.sql_changed is False
    assert set(dim.config_changes) == {"snowflake_warehouse", "cluster_by"}


def test_whitespace_only_edit_is_ignored():
    base = _models(**{"model.p.a": _node("model.p.a", "select 1\nfrom x")})
    head = _models(**{"model.p.a": _node("model.p.a", "select 1   from x\n\n")})
    assert diff_manifests(base, head) == []


def test_jinja_comment_edit_is_ignored():
    base = _models(**{"model.p.a": _node("model.p.a", "select 1 {# old note #}")})
    head = _models(**{"model.p.a": _node("model.p.a", "select 1 {# new note #}")})
    assert diff_manifests(base, head) == []


def test_sql_comment_edit_is_ignored():
    base = _models(**{"model.p.a": _node("model.p.a", "select 1 -- old\nfrom x /* a */")})
    head = _models(**{"model.p.a": _node("model.p.a", "select 1 -- new\nfrom x /* b */")})
    assert diff_manifests(base, head) == []


def test_real_sql_edit_next_to_comment_is_seen():
    base = _models(**{"model.p.a": _node("model.p.a", "select 1 -- note\nfrom x")})
    head = _models(**{"model.p.a": _node("model.p.a", "select 2 -- note\nfrom x")})
    assert [c.sql_changed for c in diff_manifests(base, head)] == [True]


def test_non_cost_config_is_ignored():
    base = _models(**{"model.p.a": _node("model.p.a", "select 1", persist_docs={})})
    head = _models(**{"model.p.a": _node("model.p.a", "select 1", persist_docs={"relation": True})})
    assert diff_manifests(base, head) == []


def test_disabled_models_and_other_resources_are_skipped():
    nodes = {
        "model.p.on": _node("model.p.on", "select 1"),
        "model.p.off": _node("model.p.off", "select 1", enabled=False),
        "test.p.t": {**_node("test.p.t", "select 1"), "resource_type": "test"},
    }
    assert list(models_from_manifest({"nodes": nodes})) == ["model.p.on"]


def test_legacy_raw_sql_key():
    node = _node("model.p.a", "")
    del node["raw_code"]
    node["raw_sql"] = "select 2"
    node["compiled_sql"] = "select 2"
    model = models_from_manifest({"nodes": {"model.p.a": node}})["model.p.a"]
    assert model.raw_code == "select 2"
    assert model.compiled_code == "select 2"


def test_default_incremental_strategy_is_merge():
    m = _models(**{"model.p.a": _node("model.p.a", "select 1", materialized="incremental")})
    assert m["model.p.a"].incremental_strategy == "merge"


def test_warehouse_name_case_is_not_a_change():
    # Unquoted Snowflake names ignore case (a public demo project's history, 2026-12-06).
    base = _models(m=_node("model.p.m", "select 1", snowflake_warehouse="DEMO_WH"))
    same = _models(m=_node("model.p.m", "select 1", snowflake_warehouse="demo_wh"))
    other = _models(m=_node("model.p.m", "select 1", snowflake_warehouse="OTHER_WH"))
    quoted = _models(m=_node("model.p.m", "select 1", snowflake_warehouse='"demo_wh"'))
    assert diff_manifests(base, same) == []
    assert len(diff_manifests(base, other)) == 1
    assert len(diff_manifests(base, quoted)) == 1


def test_object_key_matches_dbt_and_snowflake_spellings():
    from snowgate.manifest import object_key

    assert object_key("analytics.marts.fct_orders") == "ANALYTICS.MARTS.FCT_ORDERS"
    assert object_key("ANALYTICS.MARTS.FCT_ORDERS") == "ANALYTICS.MARTS.FCT_ORDERS"
    assert object_key('"Analytics".marts."Mixed""Case"') == 'Analytics.MARTS.Mixed"Case'
    assert object_key(None) is None and object_key("") is None


def test_relation_name_is_read_from_the_manifest():
    node = {
        "resource_type": "model",
        "name": "m",
        "config": {"materialized": "dynamic_table"},
        "relation_name": "db.s.m",
    }
    assert models_from_manifest({"nodes": {"model.p.m": node}})["model.p.m"].relation_name == (
        "db.s.m"
    )
