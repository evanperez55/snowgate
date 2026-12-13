"""`snowgate audit`: what the whole project costs today and where the money leaks.

Needs one manifest (no pull request) and, for prices, a history file. Sections:
  1. Most expensive models, measured.
  2. Risky patterns already in the project (the PR rules, applied to every model),
     ranked by what the affected model costs.
  3. Ghost models: still running in Snowflake, no longer in the project.
  4. Rebuild-heavy tables: expensive tables rebuilt many times a day (incremental
     candidates).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from .history import History, ModelCost
from .manifest import Change, Model
from .report import ICON, _money
from .rules import SEVERITY_ORDER, Finding, run_rules

AUDIT_RULES = {"SG002", "SG003", "SG005", "SG006"}
REBUILD_MIN_RUNS_PER_DAY = 4
REBUILD_MIN_MONTHLY_USD = 100.0
AUDIT_MARKER = "<!-- snowgate:audit -->"


@dataclass
class RankedFinding:
    finding: Finding
    monthly_usd: float | None


@dataclass
class AuditResult:
    credit_price: float
    model_count: int
    priced_count: int
    total_monthly_usd: float | None
    top: list[tuple[Model | None, ModelCost, float]] = field(default_factory=list)
    findings: list[RankedFinding] = field(default_factory=list)
    ghosts: list[tuple[ModelCost, float]] = field(default_factory=list)
    rebuild_heavy: list[tuple[Model, ModelCost, float]] = field(default_factory=list)
    window_days: float | None = None


def run_audit(
    models: dict[str, Model],
    history: History | None,
    credit_price: float,
    top_n: int = 15,
) -> AuditResult:
    def usd(cost: ModelCost) -> float:
        return cost.monthly_credits() * credit_price

    # Every model as if newly added: the PR rules then describe the project as it is.
    changes = [Change("added", None, m, sql_changed=True) for m in models.values()]
    # A deliberate CROSS JOIN (SG003 at info) is a note for a PR, not a risk to list.
    raw = [
        f
        for f in run_rules(changes)
        if f.rule_id in AUDIT_RULES and not (f.rule_id == "SG003" and f.severity == "info")
    ]

    result = AuditResult(
        credit_price=credit_price,
        model_count=len(models),
        priced_count=0,
        total_monthly_usd=None,
        window_days=history.window_days if history else None,
    )

    if history:
        in_project = [(models.get(uid), c) for uid, c in history.models.items() if uid in models]
        result.priced_count = len(in_project)
        result.total_monthly_usd = sum(usd(c) for _, c in in_project)
        ranked = sorted(in_project, key=lambda mc: -usd(mc[1]))
        result.top = [(m, c, usd(c)) for m, c in ranked[:top_n]]

        result.ghosts = sorted(
            ((c, usd(c)) for uid, c in history.models.items() if uid not in models),
            key=lambda cu: -cu[1],
        )

        for uid, model in models.items():
            cost = history.get(uid)
            if cost is None or model.materialized != "table":
                continue
            monthly = usd(cost)
            if cost.runs_per_day >= REBUILD_MIN_RUNS_PER_DAY and monthly >= REBUILD_MIN_MONTHLY_USD:
                result.rebuild_heavy.append((model, cost, monthly))
        result.rebuild_heavy.sort(key=lambda t: -t[2])

    for f in raw:
        cost = history.get(f.unique_id) if history else None
        result.findings.append(RankedFinding(f, usd(cost) if cost else None))
    result.findings.sort(
        key=lambda r: (
            -(r.monthly_usd or 0.0),
            SEVERITY_ORDER[r.finding.severity],
            r.finding.model_name,
        )
    )
    return result


def _short(uid: str) -> str:
    return uid.rsplit(".", 1)[-1]


def render_audit_markdown(result: AuditResult) -> str:
    lines = [AUDIT_MARKER, "## ❄️ snowgate audit", ""]
    if result.total_monthly_usd is not None:
        lines.append(
            f"**{_money(result.total_monthly_usd, sign=False)}/month** measured across "
            f"{result.priced_count} of {result.model_count} models "
            f"(last {result.window_days:g} days, ${result.credit_price:,.2f}/credit, "
            "warehouse idle time not included)."
        )
    else:
        lines.append(
            f"{result.model_count} models scanned. No cost history supplied, so nothing is "
            "priced: run `snowgate history` first to rank by cost."
        )
    lines.append("")

    leak_lines: list[str] = []
    ghost_total = sum(u for _, u in result.ghosts)
    if result.ghosts:
        leak_lines.append(
            f"- **{len(result.ghosts)} ghost model(s), {_money(ghost_total, sign=False)}/month**: "
            "still running in Snowflake but no longer in this project."
        )
    if result.rebuild_heavy:
        total = sum(t[2] for t in result.rebuild_heavy)
        leak_lines.append(
            f"- **{len(result.rebuild_heavy)} table(s) rebuilt {REBUILD_MIN_RUNS_PER_DAY}+ times "
            f"a day, {_money(total, sign=False)}/month**: incremental candidates."
        )
    priced_findings = [r for r in result.findings if r.monthly_usd]
    if priced_findings:
        total = sum(r.monthly_usd or 0 for r in priced_findings)
        leak_lines.append(
            f"- **{len(priced_findings)} risky pattern(s) on models costing "
            f"{_money(total, sign=False)}/month** combined."
        )
    if leak_lines:
        lines.append("### Where to look first")
        lines.extend(leak_lines)
        lines.append("")

    if result.top:
        lines.append("### Most expensive models")
        lines.append("")
        lines.append("| Model | Materialized | Runs/day | Credits/run | Warehouse | Per month |")
        lines.append("|---|---|---|---|---|---|")
        for model, cost, monthly in result.top:
            mat = model.materialized if model else "?"
            wh = cost.warehouse or "?"
            if cost.warehouse_size:
                wh += f" ({cost.warehouse_size})"
            lines.append(
                f"| `{_short(cost.unique_id)}` | {mat} | {cost.runs_per_day:.3g} | "
                f"{cost.credits_per_run:.3g} | {wh} | {_money(monthly, sign=False)} |"
            )
        lines.append("")

    if result.ghosts:
        lines.append("### Ghost models (running, but not in the project)")
        lines.append("")
        lines.append("| Model | Runs/day | Per month |")
        lines.append("|---|---|---|")
        for cost, monthly in result.ghosts:
            lines.append(
                f"| `{cost.unique_id}` | {cost.runs_per_day:.3g} | {_money(monthly, sign=False)} |"
            )
        lines.append("")
        lines.append(
            "Usually an old job, another branch's schedule, or a second project with the same "
            "model names. Find the job by `node_id` in `QUERY_HISTORY` and turn it off."
        )
        lines.append("")

    if result.rebuild_heavy:
        lines.append("### Tables rebuilt many times a day")
        lines.append("")
        lines.append("| Model | Runs/day | Per month | Suggestion |")
        lines.append("|---|---|---|---|")
        for model, cost, monthly in result.rebuild_heavy:
            lines.append(
                f"| `{model.name}` | {cost.runs_per_day:.3g} | {_money(monthly, sign=False)} | "
                "Make it incremental, or run it less often if readers can wait. |"
            )
        lines.append("")

    if result.findings:
        lines.append("### Risky patterns already in the project")
        lines.append("")
        lines.append("| | Rule | Model | Model cost/month | What | Suggested fix |")
        lines.append("|---|---|---|---|---|---|")
        for r in result.findings:
            f = r.finding
            cost = _money(r.monthly_usd, sign=False) if r.monthly_usd else "not measured"
            lines.append(
                f"| {ICON[f.severity]} | {f.rule_id} | `{f.model_name}` | {cost} | "
                f"{f.message} | {f.fix} |"
            )
        lines.append("")

    if not (result.top or result.findings or result.ghosts):
        lines.append("Nothing to report.")
    return "\n".join(lines) + "\n"


def render_audit_json(result: AuditResult) -> str:
    return json.dumps(
        {
            "credit_price": result.credit_price,
            "model_count": result.model_count,
            "priced_count": result.priced_count,
            "total_monthly_usd": result.total_monthly_usd,
            "top": [
                {"unique_id": c.unique_id, "monthly_usd": u, "runs_per_day": c.runs_per_day}
                for _, c, u in result.top
            ],
            "ghosts": [{"unique_id": c.unique_id, "monthly_usd": u} for c, u in result.ghosts],
            "rebuild_heavy": [
                {"unique_id": m.unique_id, "monthly_usd": u, "runs_per_day": c.runs_per_day}
                for m, c, u in result.rebuild_heavy
            ],
            "findings": [
                {**r.finding.__dict__, "model_monthly_usd": r.monthly_usd} for r in result.findings
            ],
        },
        indent=2,
    )
