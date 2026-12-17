"""Render results as a pull request comment (Markdown) or JSON, and apply the gate."""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from .estimate import Estimate, Totals
from .history import History
from .rules import SEVERITY_ORDER, Finding

MARKER = "<!-- snowgate:report -->"
ICON = {"high": "🔴", "medium": "🟠", "info": "🔵"}


@dataclass
class GateResult:
    failed: bool
    reasons: list[str] = field(default_factory=list)
    configured: bool = False
    # Changes the cost limit could not count, because they are not sized.
    uncounted: int = 0
    # Changes the cost limit counted at a lower bound (see Estimate.floor).
    floors: int = 0


def evaluate_gate(
    totals: Totals,
    findings: list[Finding],
    credit_price: float,
    fail_above: float | None,
    fail_on: set[str],
    gate_on: str = "point",
    fail_on_unsized: bool = False,
) -> GateResult:
    """The cost limit compares the estimate (`gate_on` "point") or the top of its range
    ("high"). It can only count sized changes, and counts a lower-bound forecast at
    that bound: a pass says how many of each, and `fail_on_unsized` turns both into a
    failure."""
    reasons: list[str] = []
    top = gate_on == "high"
    monthly = (totals.high if top else totals.point) * credit_price
    if fail_above is not None and monthly > fail_above:
        limit = _money(fail_above, sign=False)
        what = "the top of the estimated range" if top else "estimated increase"
        reasons.append(f"{what} {_money(monthly)}/month is above the {limit}/month limit")
    if fail_on_unsized and totals.unsized:
        reasons.append(f"{totals.unsized} change(s) could not be sized")
    if fail_on_unsized and totals.floors:
        reasons.append(f"{totals.floors} forecast(s) are only lower bounds")
    hits = [f for f in findings if f.severity in fail_on]
    if hits:
        rules = sorted({f.rule_id for f in hits})
        reasons.append(f"{len(hits)} finding(s) at a blocking severity ({', '.join(rules)})")
    return GateResult(
        failed=bool(reasons),
        reasons=reasons,
        configured=fail_above is not None or bool(fail_on) or fail_on_unsized,
        uncounted=totals.unsized if fail_above is not None else 0,
        floors=totals.floors if fail_above is not None else 0,
    )


def _money(value: float, sign: bool = True) -> str:
    if abs(value) < 1:
        return "<$1" if not sign else ("~$0")
    text = f"${abs(value):,.0f}"
    if not sign:
        return text
    return ("+" if value > 0 else "-") + text


def _range(low: float, high: float) -> str:
    if round(low) == round(high):
        return ""
    return f"{_money(low)} to {_money(high)}"


def _cell(point: float, low: float, high: float, floor: bool) -> str:
    """One cost cell. A lower bound shows no range: the figure prices what scanned bytes
    show, and the work they do not show comes on top. "or higher" also reads right for
    a saving (-$50 or higher)."""
    if floor:
        return f"**{_money(point)} or higher**"
    cell = f"**{_money(point)}**"
    rng = _range(low, high)
    if rng:
        cell += f"<br><sub>{rng}</sub>"
    return cell


# One config line can touch every model (a project-wide tag: 96 identical SG008 findings
# and 96 cost rows in one commit of a public project), and GitHub rejects comments over
# 65,536 characters. Models named in one findings row before the rest are counted, and
# cost rows shown before the rest are summed into one.
MODELS_PER_ROW = 3
ROWS_SHOWN = 50


def _grouped(findings: list[Finding]) -> list[list[Finding]]:
    """Findings saying the same thing (rule, severity, message, fix) about several models,
    one group each, most severe first."""
    groups: dict[tuple[str, str, str, str], list[Finding]] = {}
    for f in sorted(findings, key=lambda f: (SEVERITY_ORDER[f.severity], f.model_name)):
        groups.setdefault((f.severity, f.rule_id, f.message, f.fix), []).append(f)
    return sorted(groups.values(), key=lambda g: (SEVERITY_ORDER[g[0].severity], g[0].model_name))


def _model_list(group: list[Finding]) -> str:
    names = [f"`{f.model_name}`" for f in group]
    if len(names) <= MODELS_PER_ROW + 1:
        return ", ".join(names)
    return ", ".join(names[:MODELS_PER_ROW]) + f" and {len(names) - MODELS_PER_ROW} more"


def render_markdown(
    estimates: list[Estimate],
    findings: list[Finding],
    totals: Totals,
    credit_price: float,
    history: History | None,
    gate: GateResult,
    explain_errors: dict[str, str] | None = None,
    notes: list[str] | None = None,
    explain_used: bool = True,
) -> str:
    lines = [MARKER]
    if not estimates:
        lines.append("## ❄️ snowgate: no cost-relevant model changes")
        lines.append("")
        lines.append("This pull request does not add, remove or change any dbt model.")
        return "\n".join(lines) + "\n"

    point, low, high = (
        totals.point * credit_price,
        totals.low * credit_price,
        totals.high * credit_price,
    )
    if totals.sized and totals.floors:
        forecast = f"{_money(point)}/month or higher"
    elif totals.sized:
        forecast = f"{_money(point)}/month"
        rng = _range(low, high)
        if rng:
            forecast += f" (range {rng})"
    else:
        forecast = "cost change not sized"

    if totals.sized and totals.unsized:
        # A view can be the only priced change alongside a costly, unpriced rebuild.
        count = totals.sized + totals.unsized
        lines.append(f"## ❄️ snowgate: partial forecast ({totals.unsized} of {count} not sized)")
        lines.append("")
        lines.append(f"**Sized changes only:** {forecast}")
    else:
        lines.append(f"## ❄️ snowgate: {forecast}")
    lines.append("")

    if gate.configured:
        if gate.failed:
            lines.append("**Gate: ❌ failed:** " + "; ".join(gate.reasons) + ".")
        elif gate.uncounted or gate.floors:
            line = "**Gate: ✅ passed** on the changes that could be sized."
            if gate.uncounted:
                line += (
                    f" {gate.uncounted} not sized (listed below) are not counted against the limit."
                )
            if gate.floors:
                line += f' {gate.floors} marked "or higher" are counted at the figure shown.'
            lines.append(line)
        else:
            lines.append("**Gate: ✅ passed.**")
        lines.append("")

    sized = sorted((e for e in estimates if e.sized), key=lambda e: -abs(e.credits_point or 0.0))
    unsized = [e for e in estimates if not e.sized]

    if sized:
        lines.append("| Model | Change | Monthly cost change | Basis |")
        lines.append("|---|---|---|---|")
        for e in sized[:ROWS_SHOWN]:
            usd = e.usd(credit_price)
            assert usd is not None
            p, lo, hi = usd
            cell = _cell(p, lo, hi, e.floor)
            lines.append(f"| `{e.name}` | {e.summary} | {cell} | {e.basis} |")
        rest = sized[ROWS_SHOWN:]
        if rest:
            usds = [u for u in (e.usd(credit_price) for e in rest) if u is not None]
            p, lo, hi = (sum(u[i] for u in usds) for i in range(3))
            cell = _cell(p, lo, hi, any(e.floor for e in rest))
            lines.append(
                f"| {len(rest)} more models | smaller changes | {cell} | "
                "Each model is in `--format json`. |"
            )
        lines.append("")

    if unsized:
        lines.append(f"**Not sized ({len(unsized)}):**")
        for e in unsized[:ROWS_SHOWN]:
            lines.append(f"- `{e.name}` ({e.summary}): {e.basis}")
        if len(unsized) > ROWS_SHOWN:
            lines.append(f"- and {len(unsized) - ROWS_SHOWN} more (each in `--format json`)")
        lines.append("")

    if findings:
        lines.append("### Findings")
        lines.append("")
        lines.append("| | Rule | Model | What | Suggested fix |")
        lines.append("|---|---|---|---|---|")
        for group in _grouped(findings):
            f = group[0]
            lines.append(
                f"| {ICON[f.severity]} | {f.rule_id} | {_model_list(group)} | {f.message} "
                f"| {f.fix} |"
            )
        lines.append("")

    lines.append("<details><summary>How snowgate estimates</summary>")
    lines.append("")
    lines.append(f"- Credit price: ${credit_price:,.2f} per credit. Month = 30 days.")
    if history:
        when = f", generated {history.generated_at}" if history.generated_at else ""
        lines.append(
            f"- Baselines: measured cost of each model over the last {history.window_days:g} "
            f"days ({len(history.models)} models{when}), from QUERY_ATTRIBUTION_HISTORY. "
            "That excludes warehouse idle time, so real bills run somewhat higher."
        )
    else:
        lines.append("- No cost history supplied, so changes can be flagged but not priced.")
    if explain_used:
        lines.append(
            "- Changed queries are compared with Snowflake `EXPLAIN` (bytes after pruning, "
            "no warehouse used). Bytes are a proxy for compute, hence the ranges."
        )
    else:
        lines.append(
            "- EXPLAIN was not used (snowgate was not connected to Snowflake), so new and "
            "rewritten queries are not sized: only changes the cost history can price are."
        )
    if totals.floors:
        lines.append(
            f'- {totals.floors} forecast(s) marked "or higher" price only what scanned '
            "bytes show: the new query also adds a join, sort, window or count of distinct "
            "values, and bytes do not show that work. Pass the pull request's CI build "
            "(`--ci-run-results`) to measure them."
        )
    if explain_errors:
        lines.append(f"- EXPLAIN failed for {len(explain_errors)} query(ies); those are not sized.")
    measured = sum(1 for e in estimates if e.confidence == "measured")
    if measured:
        lines.append(
            f"- {measured} model(s) are priced from this pull request's CI build: the time "
            "Snowflake measured, allowing for the queries sharing the warehouse, x the "
            "credits per second this account bills for that kind of run."
        )
    for note in notes or []:
        lines.append(f"- {note}")
    lines.append("")
    lines.append("</details>")
    return "\n".join(lines) + "\n"


def render_json(
    estimates: list[Estimate],
    findings: list[Finding],
    totals: Totals,
    credit_price: float,
    gate: GateResult,
) -> str:
    def est(e: Estimate) -> dict:
        usd = e.usd(credit_price)
        return {
            "unique_id": e.unique_id,
            "name": e.name,
            "kind": e.kind,
            "summary": e.summary,
            "basis": e.basis,
            "confidence": e.confidence,
            "sized": e.sized,
            "lower_bound": e.floor,
            "usd_month": None if usd is None else {"point": usd[0], "low": usd[1], "high": usd[2]},
            "credits_month": None
            if not e.sized
            else {"point": e.credits_point, "low": e.credits_low, "high": e.credits_high},
            "baseline_credits_month": e.baseline_credits,
        }

    payload = {
        "credit_price": credit_price,
        "total_usd_month": {
            "point": totals.point * credit_price,
            "low": totals.low * credit_price,
            "high": totals.high * credit_price,
        },
        "sized": totals.sized,
        "unsized": totals.unsized,
        "lower_bounds": totals.floors,
        "gate": {
            "failed": gate.failed,
            "reasons": gate.reasons,
            "configured": gate.configured,
            "uncounted": gate.uncounted,
            "lower_bounds": gate.floors,
        },
        "estimates": [est(e) for e in estimates],
        "findings": [f.__dict__ for f in findings],
    }
    return json.dumps(payload, indent=2)
