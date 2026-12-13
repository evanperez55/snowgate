"""Forecast vs actual: was snowgate right about a pull request that has merged?

`snowgate check --json-output forecast.json` saves the forecast when the PR is open.
After the PR has merged and the models have run for a while, `snowgate verify` measures
each changed model's cost before and after the merge (the same history as `check` uses)
and compares the measured change with the forecast range.

The actual change is everything that moved the model's cost between the two windows:
the PR, but also data growth, other merges and warehouse load. Short after-windows are
noisy; a week of runs is a reasonable minimum for daily models.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Literal

from .history import History, ModelCost
from .report import _money, _range

Status = Literal["inside", "above", "below", "not sized", "no data"]


@dataclass
class Verdict:
    unique_id: str
    name: str
    summary: str
    # Forecast change in credits per month: (point, low, high), or None when not sized.
    forecast: tuple[float, float, float] | None
    before_month: float | None
    after_month: float | None
    runs_before: int
    runs_after: int
    status: Status

    @property
    def actual(self) -> float | None:
        if self.before_month is None or self.after_month is None:
            return None
        return self.after_month - self.before_month


# A removed model has "stopped" only when the time after the merge would have held at
# least this many of its usual runs.
MIN_EXPECTED_RUNS = 2.0


def _stopped(uid: str, before_cost: ModelCost | None, after: History) -> bool:
    """Is "no runs after the merge" evidence that a removed model stopped running?

    Not when the window is too short for its usual schedule, not when Snowflake has
    measured nothing at all after the merge yet (its cost views lag by hours), and not
    when the model has runs there that are not attributed yet. An hour after a merge
    every model has no runs: that says nothing about the one that was removed.
    """
    if uid in after.models or uid in after.pending or not after.models:
        return False
    if before_cost is None:
        return False
    return before_cost.runs_per_day * after.window_days >= MIN_EXPECTED_RUNS


def compare(forecast: dict[str, Any], before: History, after: History) -> list[Verdict]:
    verdicts: list[Verdict] = []
    for e in forecast.get("estimates", []):
        uid = e["unique_id"]
        kind = e.get("kind")
        b, a = before.models.get(uid), after.models.get(uid)
        # A model with no runs in a window costs nothing there only if the PR added it
        # (nothing before) or removed it (nothing after, and the window is long enough to
        # show that); otherwise the data is missing.
        before_month = b.monthly_credits() if b else (0.0 if kind == "added" else None)
        stopped = kind == "removed" and _stopped(uid, b, after)
        after_month = a.monthly_credits() if a else (0.0 if stopped else None)
        credits = e.get("credits_month")
        fc = (
            (float(credits["point"]), float(credits["low"]), float(credits["high"]))
            if e.get("sized") and credits
            else None
        )
        status: Status
        if fc is None:
            status = "not sized"
        elif before_month is None or after_month is None:
            status = "no data"
        elif kind == "removed":
            # The forecast for a removed model is one figure with no range: "its cost
            # goes away". The saving measured here comes from another window than the
            # forecast's, so the two figures never match exactly (on the test account a
            # removal read "below" at ~$0 against ~$0). What can be judged is whether the
            # model stopped running.
            status = "inside" if stopped else "above"
        else:
            change = after_month - before_month
            tol = 1e-9 + 1e-6 * max(abs(fc[1]), abs(fc[2]), abs(change))
            status = (
                "below" if change < fc[1] - tol else "above" if change > fc[2] + tol else "inside"
            )
        verdicts.append(
            Verdict(
                unique_id=uid,
                name=e.get("name") or uid,
                summary=e.get("summary") or "",
                forecast=fc,
                before_month=before_month,
                after_month=after_month,
                runs_before=b.runs if b else 0,
                runs_after=a.runs if a else 0,
                status=status,
            )
        )
    return verdicts


def _span(days: float) -> str:
    if days >= 1:
        return _count(f"{days:.3g}", "day")
    if days * 24 >= 1:
        return _count(f"{days * 24:.2g}", "hour")
    return _count(f"{max(days * 24 * 60, 1):.0f}", "minute")


def _count(number: str, unit: str) -> str:
    return f"{number} {unit}" if number == "1" else f"{number} {unit}s"


def render_markdown(
    verdicts: list[Verdict],
    credit_price: float,
    merged_at: str,
    before: History,
    after: History,
) -> str:
    sized = [v for v in verdicts if v.status in ("inside", "above", "below")]
    inside = sum(v.status == "inside" for v in sized)
    above = sum(v.status == "above" for v in sized)
    below = sum(v.status == "below" for v in sized)
    lines = [
        "<!-- snowgate:verify -->",
        "## ❄️ snowgate verify: forecast vs actual",
        "",
        f"Merged {merged_at}. Cost per month from {_span(before.window_days)} before and "
        f"{_span(after.window_days)} after the merge, at ${credit_price:.2f} per credit.",
        "",
    ]
    if sized:
        lines.append(
            f"**{inside} of {len(sized)} sized forecasts were inside their range** "
            f"({above} above, {below} below)."
        )
    else:
        lines.append("**No forecast could be checked yet.**")
    lines += [
        "",
        "| Model | Change | Forecast /month | Actual /month | Runs before / after | Verdict |",
        "|---|---|---|---|---|---|",
    ]
    marks = {"inside": "✅ inside", "above": "🔺 above", "below": "🔻 below"}
    for v in verdicts:
        if v.forecast is None:
            fc_text = "not sized"
        else:
            p, lo, hi = (x * credit_price for x in v.forecast)
            rng = _range(lo, hi)
            fc_text = f"{_money(p)}" + (f" ({rng})" if rng else "")
        actual = v.actual
        actual_text = "no data" if actual is None else _money(actual * credit_price)
        lines.append(
            f"| `{v.name}` | {v.summary} | {fc_text} | {actual_text} | "
            f"{v.runs_before} / {v.runs_after} | {marks.get(v.status, v.status)} |"
        )
    pending = sorted(set(before.pending) | set(after.pending))
    lines += [
        "",
        "<details><summary>How to read this</summary>",
        "",
        "- Actual = measured cost per month after the merge minus before, from "
        "QUERY_ATTRIBUTION_HISTORY. It includes everything that changed in between: data "
        "growth, other merges, warehouse load. A miss is worth a look, not proof.",
        "- `no data`: the model has no measured runs in one of the windows. For a removed "
        "model: it is too early to tell that it stopped (the time after the merge must "
        "hold at least two of its usual runs, and Snowflake must have measured other "
        "models there).",
    ]
    if pending:
        lines.append(
            f"- {len(pending)} model(s) had runs Snowflake had not attributed credits to yet; "
            "those runs are left out. Run verify again later for a complete picture."
        )
    lines += ["", "</details>", ""]
    return "\n".join(lines)


def render_json(verdicts: list[Verdict], credit_price: float, merged_at: str) -> str:
    payload = {
        "merged_at": merged_at,
        "credit_price": credit_price,
        "verdicts": [
            {
                "unique_id": v.unique_id,
                "name": v.name,
                "summary": v.summary,
                "status": v.status,
                "forecast_credits_month": None
                if v.forecast is None
                else dict(zip(("point", "low", "high"), v.forecast, strict=True)),
                "before_credits_month": v.before_month,
                "after_credits_month": v.after_month,
                "actual_change_credits_month": v.actual,
                "runs_before": v.runs_before,
                "runs_after": v.runs_after,
            }
            for v in verdicts
        ],
    }
    return json.dumps(payload, indent=2)
