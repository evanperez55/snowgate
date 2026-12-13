from __future__ import annotations

import json
from dataclasses import replace

import pytest

from snowgate import cli
from snowgate.audit import render_audit_markdown, run_audit
from snowgate.manifest import load_manifest


@pytest.fixture
def head_models(demo_paths):
    return load_manifest(demo_paths["head"])


def test_audit_finds_ghosts_and_rebuild_heavy(head_models, demo_history):
    result = run_audit(head_models, demo_history, credit_price=3.0)
    # legacy_region_report is in the history but was deleted from the project.
    assert [c.unique_id for c, _ in result.ghosts] == ["model.shop.legacy_region_report"]
    assert result.ghosts[0][1] == pytest.approx(24 * 30 * 0.04 * 3)
    # Hourly tables over $100/month.
    assert [m.name for m, _, _ in result.rebuild_heavy] == ["fct_orders", "agg_daily_revenue"]
    # Total covers only models still in the project.
    assert result.total_monthly_usd == pytest.approx((108 + 36 + 24) * 3)
    assert result.priced_count == 3 and result.model_count == 7
    assert [c.unique_id for _, c, _ in result.top][0] == "model.shop.fct_orders"


def test_audit_findings_are_existing_patterns(head_models, demo_history):
    result = run_audit(head_models, demo_history, credit_price=3.0)
    got = [(r.finding.rule_id, r.finding.model_name) for r in result.findings]
    # Unpriced findings fall back to severity order. The demo's deliberate CROSS JOIN
    # (customer_region_matrix) is a PR note, not a risk, so the audit leaves it out.
    assert got == [
        ("SG002", "fct_order_events"),
        ("SG006", "fct_order_events"),
    ]


def test_audit_ranks_findings_by_model_cost(demo_paths, demo_history):
    # Give a model with an accidental cartesian join (a JOIN that lost its ON) a measured
    # cost: it must then outrank the unpriced high-severity finding.
    models = load_manifest(demo_paths["head"])
    uid = "model.shop.customer_region_matrix"
    sql = "select c.customer_id, r.region from customers c join regions r"
    models[uid] = replace(models[uid], raw_code=sql, compiled_code=sql)
    history = demo_history
    history.models["model.shop.customer_region_matrix"] = history.models[
        "model.shop.fct_orders"
    ].__class__("model.shop.customer_region_matrix", 30, 1.0, 1.0, None, "WH", "MEDIUM")
    result = run_audit(models, history, credit_price=3.0)
    assert result.findings[0].finding.model_name == "customer_region_matrix"
    assert result.findings[0].monthly_usd == pytest.approx(90)


def test_audit_without_history(head_models):
    result = run_audit(head_models, None, credit_price=3.0)
    text = render_audit_markdown(result)
    assert "No cost history supplied" in text
    assert result.ghosts == [] and result.top == []
    assert len(result.findings) == 2


def test_audit_cli_json(demo_paths, tmp_path):
    out = tmp_path / "a.json"
    code = cli.main(
        [
            "audit",
            "--manifest",
            str(demo_paths["head"]),
            "--history",
            str(demo_paths["history"]),
            "--format",
            "json",
            "--output",
            str(out),
        ]
    )
    assert code == 0
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["ghosts"][0]["unique_id"] == "model.shop.legacy_region_report"
    assert data["total_monthly_usd"] == pytest.approx(504)
