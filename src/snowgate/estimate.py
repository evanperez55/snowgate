"""Turn a manifest diff into monthly cost deltas.

Principles:
- Start from what the model measurably costs today (history), and scale it by what
  changes (bytes scanned from EXPLAIN, warehouse size). Never invent a baseline.
- Every estimate is a range plus the reason for it. When the evidence is missing, the
  change is reported as "not sized" rather than given a made-up number.
"""

from __future__ import annotations

from dataclasses import dataclass
from statistics import median

from .ci import CiBuild
from .explain import Explainer, NullExplainer, compare_plans
from .history import History, ModelCost
from .manifest import Change, Model, object_key
from .rules import (
    WAREHOUSE_CREDITS_PER_HOUR,
    has_incremental_filter,
    lag_seconds,
    normalize_size,
)

DAYS_PER_MONTH = 30
NO_BUILD = ("view", "ephemeral")
DYNAMIC = "dynamic_table"
SPREAD = 0.5  # +/- 50% around EXPLAIN-scaled estimates: bytes are only a proxy for compute.
# New models have no history: EXPLAIN alone sized a real pass-through table 5x low
# (2026-12-05), so their range is point/5 .. point*5.
NEW_BUILD_SPREAD = 5.0
# Snowflake bills at least 60 seconds each time a warehouse resumes.
RESUME_MINIMUM_SECONDS = 60
# Table models EXPLAINed to calibrate credits per EXPLAIN byte (the most expensive first).
# EXPLAIN takes 0.2-0.4 s per model and uses no warehouse.
CALIBRATION_MODELS = 10
# A changed query whose plan gains work (a join, a sort, a window, a count of distinct
# values): bytes do not show it. The range is the point divided and multiplied by this,
# and the forecast is marked a lower bound: with EXPLAIN alone, two joins and a grouping
# column over the same bytes billed 2.5x and two COUNT(DISTINCT) billed 13x
# (docs/VALIDATION.md, benchmark2 pull request a).
PLAN_SPREAD = 2.0
# Around a model priced from its CI build: one build is one sample, and the credits
# Snowflake attributes per second of execution move from run to run.
MEASURED_SPREAD = 0.5
# An unchanged model downstream of a change is reported only when its CI build took at
# least this many times more (or fewer) warehouse seconds than its production runs, and
# the larger of the two is at least DOWNSTREAM_MIN_SECONDS. Unchanged models with
# unchanged inputs, rebuilt in CI-like builds, read 0.93-1.56x their production warehouse
# seconds (17 builds of 2 s or more, test account, 2026-12-09; see SHARING_EXPONENT).
DOWNSTREAM_FACTOR = 2.0
DOWNSTREAM_MIN_SECONDS = 5.0
# Config that changes how an incremental run executes, or adds reclustering, without
# changing what EXPLAIN or the model's history can show.
UNPRICED_CONFIG = (
    "incremental_strategy",
    "unique_key",
    "incremental_predicates",
    "cluster_by",
    "automatic_clustering",
)


@dataclass
class Estimate:
    unique_id: str
    name: str
    kind: str
    summary: str
    basis: str
    confidence: str  # "measured", "history", "explain", "heuristic", "none"
    credits_point: float | None = None
    credits_low: float | None = None
    credits_high: float | None = None
    baseline_credits: float | None = None
    # The forecast is a lower bound: the new plan gains work (a join, a sort, a window, a
    # count of distinct values) that scanned bytes do not show. `credits_high` is then
    # not a ceiling.
    floor: bool = False

    @property
    def sized(self) -> bool:
        return self.credits_point is not None

    def usd(self, credit_price: float) -> tuple[float, float, float] | None:
        if not self.sized:
            return None
        assert self.credits_low is not None and self.credits_high is not None
        return (
            self.credits_point * credit_price,  # type: ignore[operator]
            self.credits_low * credit_price,
            self.credits_high * credit_price,
        )


@dataclass
class Totals:
    point: float
    low: float
    high: float
    sized: int
    unsized: int
    floors: int = 0  # sized estimates that are lower bounds


def _num(value: float) -> str:
    """Two significant digits, never in exponent form (`.2g` prints 240 as 2.4e+02)."""
    if abs(value) >= 99.5:  # .2g would round these to 1e+02
        return f"{value:,.0f}"
    if 0 < abs(value) < 0.001:
        return f"{value:.4f}".rstrip("0")
    return f"{value:.2g}"


def _ci_data(build: CiBuild) -> str:
    """The clause of a basis that says what data the CI build read."""
    if not build.leftovers:
        return "assumes CI read the same data production does"
    rels = ", ".join(f"`{r}`" for r in build.leftovers[:3])
    more = f" and {len(build.leftovers) - 3} more" if len(build.leftovers) > 3 else ""
    return (
        f"its CI build read {rels}{more} in the build's own schema, not made in that run: "
        "a leftover of an earlier build would mean this measures other data than "
        "production's (build with `--favor-state`)"
    )


def _band(point: float, spread: float = SPREAD) -> tuple[float, float]:
    width = abs(point) * spread
    return point - width, point + width


class Estimator:
    def __init__(
        self,
        history: History | None,
        explainer: Explainer | None = None,
        warehouse_sizes: dict[str, str] | None = None,
        peers: dict[str, Model] | None = None,
        ci: dict[str, CiBuild] | None = None,
    ):
        self.history = history
        # The pull request's CI build, per model (snowgate.ci): measured execution time.
        self.ci = ci or {}
        self.explainer = explainer or NullExplainer()
        self.warehouse_sizes = {k: normalize_size(v) for k, v in (warehouse_sizes or {}).items()}
        # Base-manifest models, to calibrate new-build sizing against EXPLAIN on models
        # with measured cost. Without them, the history's bytes-scanned rate is used.
        self.peers = peers or {}
        self._rates: dict[str | None, tuple[float, int] | None] = {}

    # -- helpers ----------------------------------------------------------------------

    def _baseline(self, uid: str):
        return self.history.get(uid) if self.history else None

    def _size_of(self, model: Model) -> str | None:
        if model.warehouse and self.warehouse_sizes.get(model.warehouse):
            return self.warehouse_sizes[model.warehouse]
        base = self._baseline(model.unique_id)
        return base.warehouse_size if base else None

    def _credits_per_tb(self, size: str | None) -> float | None:
        if not self.history or not self.history.credits_per_tb:
            return None
        if size and size in self.history.credits_per_tb:
            return self.history.credits_per_tb[size]
        # No warehouse configured: the model runs on the profile's default warehouse,
        # which is most likely the size where the project spends most of its credits.
        dominant = self._dominant_size()
        if dominant and dominant in self.history.credits_per_tb:
            return self.history.credits_per_tb[dominant]
        values = list(self.history.credits_per_tb.values())
        return sum(values) / len(values)

    def _default_size(self) -> str | None:
        """Size of the warehouse that models without a warehouse override ran on (the
        profile's default), by credits; None when the peers cannot tell."""
        if not self.history or not self.peers:
            return None
        spend: dict[str, float] = {}
        for uid, cost in self.history.models.items():
            peer = self.peers.get(uid)
            if peer is not None and not peer.warehouse and cost.warehouse_size:
                size = cost.warehouse_size
                spend[size] = spend.get(size, 0.0) + cost.monthly_credits()
        return max(spend, key=lambda k: spend[k]) if spend else None

    def _explain_rate(self, size: str | None) -> tuple[float, int] | None:
        """Credits per TB of EXPLAIN bytesAssigned, from table models on this size with
        measured cost, and how many models it rests on. Same unit as the bytes it will
        multiply: history bytes_scanned counts pruned columns only, and EXPLAIN whole
        partitions, so mixing them overstated new tables 2-11x on a real account."""
        if size in self._rates:
            return self._rates[size]
        rate = None
        if self.history and self.peers and size:
            candidates = sorted(
                (
                    (cost.credits_per_run, self.peers[uid])
                    for uid, cost in self.history.models.items()
                    if uid in self.peers
                    and self.peers[uid].materialized == "table"
                    and cost.warehouse_size == size
                    and cost.credits_per_run > 0
                ),
                key=lambda pair: -pair[0],
            )[:CALIBRATION_MODELS]
            credits = bytes_ = 0.0
            used = 0
            for per_run, peer in candidates:
                explained = self.explainer.bytes_for(peer, "base")
                if explained:
                    credits += per_run
                    bytes_ += explained
                    used += 1
            if used and bytes_ > 0:
                rate = (credits / (bytes_ / 1e12), used)
        self._rates[size] = rate
        return rate

    def _warehouse_rate(self, warehouse: str | None, size: str) -> tuple[float, str]:
        """Credits per hour of running, and where the number comes from: this warehouse's
        meter, else list price times the account's metered/list ratio (warehouse
        generation and region), else list price."""
        list_rate = WAREHOUSE_CREDITS_PER_HOUR[size]
        usage = self.history.warehouses if self.history else {}
        own = usage.get((warehouse or "").upper())
        if own is not None and (rate := own.credits_per_hour()) is not None:
            return rate, f"{rate:.3g} credits/hour, metered on {own.name}"
        ratios = [
            r / WAREHOUSE_CREDITS_PER_HOUR[w.size]
            for w in usage.values()
            if w.size in WAREHOUSE_CREDITS_PER_HOUR and (r := w.credits_per_hour()) is not None
        ]
        if ratios:
            ratio = median(ratios)
            return (
                list_rate * ratio,
                f"{list_rate * ratio:.3g} credits/hour: {size} list x {ratio:.3g}, "
                f"the metered/list ratio of {len(ratios)} warehouse(s) on this account",
            )
        return list_rate, f"{list_rate:g} credits/hour, {size} list price"

    def _idle_tail(self, warehouse: str | None) -> tuple[float, str] | None:
        """Seconds a warehouse idles after its last query before it suspends."""
        usage = self.history.warehouses if self.history else {}
        own = usage.get((warehouse or "").upper())
        if own is not None and own.idle_seconds is not None:
            return own.idle_seconds, f"measured on {own.name}"
        tails = [w.idle_seconds for w in usage.values() if w.idle_seconds is not None]
        if tails:
            return median(tails), f"median of {len(tails)} warehouse(s) on this account"
        return None

    def _warehouse_in_use(self, warehouse: str, besides: str) -> bool:
        """Whether another model in the history runs on this warehouse."""
        if not self.history:
            return False
        return any(
            m.warehouse and m.warehouse.upper() == warehouse.upper() and m.unique_id != besides
            for m in self.history.models.values()
        )

    def _plan_shape(self, base: Model, head: Model) -> tuple[float, list[str]] | None:
        """Column-weighted bytes ratio and the operators the head plan gains, when the
        explainer returns whole plans (EXPLAIN on Snowflake; a bytes file does not)."""
        plan_for = getattr(self.explainer, "plan_for", None)
        if plan_for is None:
            return None
        base_plan, head_plan = plan_for(base, "base"), plan_for(head, "head")
        if base_plan is None or head_plan is None:
            return None
        return compare_plans(base_plan, head_plan)

    def _dominant_size(self) -> str | None:
        if not self.history:
            return None
        spend: dict[str, float] = {}
        for m in self.history.models.values():
            if m.warehouse_size:
                spend[m.warehouse_size] = spend.get(m.warehouse_size, 0.0) + m.monthly_credits()
        return max(spend, key=lambda k: spend[k]) if spend else None

    def _runs_per_day(self, model: Model) -> tuple[float | None, str]:
        if not self.history:
            return None, ""
        parent_rates = [
            m.runs_per_day for p in model.depends_on if (m := self.history.get(p)) is not None
        ]
        if parent_rates:
            return max(parent_rates), "runs as often as its most frequent parent"
        median = self.history.median_runs_per_day()
        if median is not None:
            return median, "runs at the project's median frequency"
        return None, ""

    # -- measured CI builds -----------------------------------------------------------

    def _default_warehouse(self) -> str | None:
        """The warehouse that models without a warehouse override ran on, by credits (the
        profile's default); with no base manifest, the one with the most credits."""
        if not self.history:
            return None
        spend: dict[str, float] = {}
        for uid, cost in self.history.models.items():
            peer = self.peers.get(uid)
            if cost.warehouse and (not self.peers or (peer is not None and not peer.warehouse)):
                name = cost.warehouse.upper()
                spend[name] = spend.get(name, 0.0) + cost.monthly_credits()
        return max(spend, key=lambda k: spend[k]) if spend else None

    def _target(self, head: Model, baseline: ModelCost | None) -> tuple[str | None, str | None]:
        """Warehouse (upper-cased) and size the head model will run on in production."""
        if head.warehouse:
            name = head.warehouse.upper()
            size = self.warehouse_sizes.get(head.warehouse) or self._warehouse_size(name)
            if size is None and self.history:
                sizes = {
                    m.warehouse_size
                    for m in self.history.models.values()
                    if m.warehouse and m.warehouse.upper() == name and m.warehouse_size
                }
                size = sizes.pop() if len(sizes) == 1 else None
            return name, size
        if baseline is not None and baseline.warehouse:
            return baseline.warehouse.upper(), baseline.warehouse_size
        return self._default_warehouse(), self._default_size() or self._dominant_size()

    @staticmethod
    def _kind_totals(
        cost: ModelCost, kind: str, shared: bool = False
    ) -> tuple[float, float] | None:
        """(credits, seconds) of a model's runs of one kind in the window: "full" (CREATE
        TABLE AS and nothing else) or "incremental". Seconds of execution, or with
        `shared` warehouse seconds (execution time discounted for the queries running at
        once)."""
        per_run = cost.shared_seconds_per_run if shared else cost.seconds_per_run
        full_per_run = cost.full_shared_seconds_per_run if shared else cost.full_seconds_per_run
        if per_run is None:
            return None
        n, f = cost.runs, cost.full_runs
        total = (cost.credits_per_run * n, per_run * n)
        if f in (0, n):
            return total if (kind == "full") == (f == n) else None
        if cost.full_credits_per_run is None or full_per_run is None:
            return None
        full = (cost.full_credits_per_run * f, full_per_run * f)
        return full if kind == "full" else (total[0] - full[0], total[1] - full[1])

    def _exec_rate(
        self,
        baseline: ModelCost | None,
        kind: str,
        warehouse: str | None,
        size: str | None,
        shared: bool = False,
    ) -> tuple[float, str] | None:
        """Credits per second for one kind of run, and where the rate comes from. Seconds
        of execution, or with `shared` warehouse seconds.

        Snowflake does not attribute credits in proportion to time alone: on one warehouse
        CREATE TABLE AS runs were attributed about twice the credits per second of
        incremental MERGE runs (1.5B rows, docs/VALIDATION.md, 2026-12-06). So the rate is
        the model's own for this kind of run, then the same kind of run across the
        warehouse, then across warehouses of that size, then every run there.
        """
        if not self.history:
            return None
        what = "full builds" if kind == "full" else "incremental runs"

        def on_warehouse(m: ModelCost) -> bool:
            return bool(warehouse and m.warehouse and m.warehouse.upper() == warehouse)

        def on_size(m: ModelCost) -> bool:
            return bool(size and m.warehouse_size == size)

        if baseline is not None and (warehouse is None or on_warehouse(baseline)):
            own = self._kind_totals(baseline, kind, shared)
            if own and own[0] > 0 and own[1] > 0:
                return own[0] / own[1], f"this model's own {what} today"
        pools = (
            (on_warehouse, (kind,), f"{what} on {warehouse}"),
            (on_size, (kind,), f"{what} on {size} warehouses"),
            (on_warehouse, ("full", "incremental"), f"all model runs on {warehouse}"),
            (on_size, ("full", "incremental"), f"all model runs on {size} warehouses"),
        )
        for match, kinds, label in pools:
            credits = seconds = 0.0
            models = 0
            for m in self.history.models.values():
                parts = [t for k in kinds if match(m) and (t := self._kind_totals(m, k, shared))]
                parts = [t for t in parts if t[0] > 0 and t[1] > 0]
                if parts:
                    credits += sum(t[0] for t in parts)
                    seconds += sum(t[1] for t in parts)
                    models += 1
            if credits > 0 and seconds > 0:
                plural = "s" if models != 1 else ""
                return credits / seconds, f"{label}, {models} model{plural} in the history"
        return None

    def _measured(self, change: Change) -> Estimate | None:
        """Price a model from its build in the pull request's CI run, when that build was
        the kind of run production will do. None when it was not (the caller then sizes
        the change from history and EXPLAIN)."""
        head = change.head
        build = self.ci.get(change.unique_id)
        if build is None or head is None or self.history is None or build.seconds <= 0:
            return None
        baseline = self._baseline(change.unique_id)
        new = baseline is None
        first_build_only = False
        if head.materialized == "table" or (
            head.materialized == "incremental" and head.full_refresh
        ):
            kind = "full"
            if build.full_build is False:
                return None
        elif head.materialized == "incremental":
            kind = "incremental"
            if build.full_build is not False:
                # CI built the table from scratch. That is not what an incremental run
                # does, except as the upper bound for a model with no runs yet.
                if not (new and has_incremental_filter(head)):
                    return None
                kind, first_build_only = "full", True
        else:
            return None

        target, size = self._target(head, baseline)
        if "snowflake_warehouse" in change.config_changes and not (
            target and self._warehouse_in_use(target, change.unique_id)
        ):
            return None  # alone on a warehouse: sessions and idle time, sized in _modified
        # A query that shares the warehouse runs longer for the same work, and a CI build
        # shares it differently from a production run. So both sides are counted in
        # warehouse seconds when the history has them; otherwise in execution seconds.
        shared = build.shared_seconds is not None and build.shared_seconds > 0
        rate = self._exec_rate(baseline, kind, target, size, shared) if shared else None
        if rate is None:
            shared = False
            rate = self._exec_rate(baseline, kind, target, size)
        runs, why = (
            (baseline.runs_per_day, "") if baseline is not None else self._runs_per_day(head)
        )
        if rate is None or runs is None:
            return None
        per_second, rate_basis = rate

        where = f" on {build.warehouse_size}" if build.warehouse_size else ""
        if shared:
            assert build.shared_seconds is not None
            seconds = build.shared_seconds
            ran = f"ran {build.seconds:.3g} s"
            if seconds < build.seconds * 0.98:
                ran += f", {seconds:.3g} s after allowing for the queries running at once,"
            notes = [
                f"Measured: its CI build {ran}{where} ({build.source}), priced at "
                f"{per_second * 3600:.3g} credits per hour of warehouse time ({rate_basis})"
            ]
        else:
            seconds = build.seconds
            notes = [
                f"Measured: its CI build ran {seconds:.3g} s{where} ({build.source}), priced "
                f"at {per_second * 3600:.3g} credits per hour of execution ({rate_basis})"
            ]
        low_s = high_s = point_s = seconds
        if build.warehouse_size and size and build.warehouse_size != size:
            s = WAREHOUSE_CREDITS_PER_HOUR[size] / WAREHOUSE_CREDITS_PER_HOUR[build.warehouse_size]
            low_s, high_s = sorted((seconds, seconds / s))
            point_s = (low_s * high_s) ** 0.5
            notes.append(
                f"production runs it on {size}: between the same time and {1 / s:.3g}x of it"
            )
        elif build.warehouse_size is None:
            notes.append("the CI warehouse is taken to be the size production uses")

        per_run = point_s * per_second
        scale = runs * DAYS_PER_MONTH
        point = per_run * scale
        low = low_s * per_second * scale * (1 - MEASURED_SPREAD)
        high = high_s * per_second * scale * (1 + MEASURED_SPREAD)
        if first_build_only:
            # As in _new_build: the first build is the upper bound for an incremental model.
            point, low = point * 0.25, point * 0.05
            notes.append("that was its first (full) build: incremental runs should cost far less")
        if not shared:
            notes.append(
                "the history has no warehouse-sharing data, so this reads low when "
                "production runs more queries at once than CI did"
            )
        notes.append(_ci_data(build))

        summary = "New model" if change.kind == "added" else _summarize(change)
        est = Estimate(change.unique_id, change.name, change.kind, summary, "", "measured")
        monthly = baseline.monthly_credits() if baseline is not None else 0.0
        if baseline is not None:
            est.baseline_credits = monthly
        est.credits_point, est.credits_low, est.credits_high = (
            point - monthly,
            low - monthly,
            high - monthly,
        )
        today = (
            f"Today: {_num(baseline.runs_per_day)} runs/day."
            if baseline is not None
            else f"It {why} ({_num(runs)}/day)."
        )
        est.basis = "; ".join(notes) + ". " + today
        return est

    def downstream(
        self, base: dict[str, Model], head: dict[str, Model], changes: list[Change]
    ) -> tuple[list[Estimate], list[str]]:
        """Unchanged table models that read a changed model and were built in the CI run:
        an estimate for each whose build took clearly more or less warehouse time than
        its production runs, and a note counting the ones that did not.

        The SQL is the same on both sides, so the comparison is the model's own CI build
        against its own production runs at its own rate. Only full rebuilds on the same
        warehouse size, timed by Snowflake, with warehouse seconds on both sides:
        anything looser cannot tell a real change from the build being a different run.
        """
        if not self.ci or self.history is None:
            return [], []
        changed = {c.unique_id: c for c in changes if c.head is not None}
        touched = {c.unique_id for c in changes}
        estimates: list[Estimate] = []
        quiet = 0
        for uid, build in sorted(self.ci.items()):
            model, cost = head.get(uid), self._baseline(uid)
            if uid in touched or uid not in base or model is None or cost is None:
                continue
            if model.materialized != "table" or build.full_build is not True:
                continue
            if build.source != "query history" or not build.shared_seconds:
                continue
            if not cost.shared_seconds_per_run or cost.full_runs != cost.runs:
                continue
            if cost.credits_per_run <= 0 or build.warehouse_size != cost.warehouse_size:
                continue
            causes = self._changed_ancestors(uid, head, changed)
            if not causes:
                continue
            was, now = cost.shared_seconds_per_run, build.shared_seconds
            ratio = now / was
            if max(was, now) < DOWNSTREAM_MIN_SECONDS or (
                1 / DOWNSTREAM_FACTOR < ratio < DOWNSTREAM_FACTOR
            ):
                quiet += 1
                continue
            monthly = cost.monthly_credits()
            new = monthly * ratio
            names = ", ".join(f"`{changed[c].name}`" for c in causes[:2])
            more = f" and {len(causes) - 2} more" if len(causes) > 2 else ""
            est = Estimate(
                uid, model.name, "downstream", f"Unchanged; reads {names}{more}", "", "measured"
            )
            est.baseline_credits = monthly
            est.credits_point = new - monthly
            est.credits_low = new * (1 - MEASURED_SPREAD) - monthly
            est.credits_high = new * (1 + MEASURED_SPREAD) - monthly
            ran = f"ran {build.seconds:.3g} s"
            if now < build.seconds * 0.98:
                ran += f", {now:.3g} s after allowing for the queries running at once,"
            est.basis = (
                f"Measured: its SQL did not change, what it reads did. Its CI build {ran} "
                f"on {build.warehouse_size} ({build.source}) against {was:.3g} s a run in "
                f"production, {_num(ratio)}x; priced at this model's own cost per second. "
                f"{_ci_data(build)[0].upper()}{_ci_data(build)[1:]}. "
                f"Today: {_num(cost.runs_per_day)} runs/day."
            )
            estimates.append(est)
        notes = []
        if quiet:
            plural = "s" if quiet != 1 else ""
            notes.append(
                f"{quiet} unchanged model{plural} downstream of the changes ran within "
                f"{DOWNSTREAM_FACTOR:g}x of production in the CI build (or under "
                f"{DOWNSTREAM_MIN_SECONDS:g} s): not counted as a change."
            )
        return estimates, notes

    @staticmethod
    def _changed_ancestors(
        uid: str, head: dict[str, Model], changed: dict[str, Change]
    ) -> list[str]:
        """Changed models `uid` reads, directly or through others, nearest first."""
        found: list[str] = []
        seen = {uid}
        level = [uid]
        while level:
            parents = []
            for node in level:
                model = head.get(node)
                for parent in sorted(model.depends_on) if model else ():
                    if parent not in seen:
                        seen.add(parent)
                        parents.append(parent)
                        if parent in changed:
                            found.append(parent)
            level = parents
        return found

    # -- per change -------------------------------------------------------------------

    def estimate(self, change: Change) -> Estimate:
        dynamic = [m for m in (change.base, change.head) if m and m.materialized == DYNAMIC]
        if dynamic:
            return self._dynamic(change, dynamic[-1])
        measured = self._measured(change) if self.ci else None
        if measured is not None:
            return measured
        if change.kind == "removed":
            return self._removed(change)
        if change.kind == "added":
            return self._new_build(change, "New model")
        return self._modified(change)

    def _dynamic(self, change: Change, model: Model) -> Estimate:
        summary = (
            "Model removed"
            if change.kind == "removed"
            else ("New model" if change.kind == "added" else _summarize(change))
        )
        est = Estimate(change.unique_id, change.name, change.kind, summary, "", "none")
        base, head = change.base, change.head
        lag = model.config.get("target_lag")
        if base is None or base.materialized != DYNAMIC:
            # A new dynamic table: nothing refreshed yet, and its refresh count depends on
            # how often its sources change.
            est.basis = (
                "Not sized: a new dynamic table refreshes on Snowflake's schedule "
                f"(target_lag {lag or 'not set'}), outside dbt runs, as often as its sources "
                "change; its cost shows in DYNAMIC_TABLE_REFRESH_HISTORY once it runs."
            )
            return est
        measured = self._refreshes(base)
        if measured is None:
            if self.history is not None and not self.history.dynamic_tables:
                est.basis = (
                    "Not sized: the history has no dynamic-table refreshes (build it with "
                    "`snowgate history --snowflake`, or add --dynamic-csv)."
                )
            else:
                est.basis = (
                    "Not sized: no refreshes of this dynamic table in the history window "
                    "(DYNAMIC_TABLE_REFRESH_HISTORY)."
                )
            return est
        monthly = measured.monthly_credits()
        if monthly is None:
            est.basis = "Not sized: its refreshes have no credit attribution yet."
            return est
        est.baseline_credits = monthly
        today = (
            f"Today: {measured.refreshes} refreshes in {_num(measured.window_days)} days "
            f"({measured.no_data_refreshes} with no new data), {monthly:.3g} credits/month "
            "(DYNAMIC_TABLE_REFRESH_HISTORY)."
        )
        if head is None or head.materialized in NO_BUILD:
            est.credits_point = est.credits_low = est.credits_high = -monthly
            est.confidence = "history"
            est.basis = f"Saves its measured refreshes. {today}"
            return est
        if head.materialized != DYNAMIC:
            build = self._new_build(change, summary)
            if not build.sized:
                est.basis = (
                    f"Not sized: its refreshes stop ({monthly:.3g} credits/month measured), "
                    f"but the new {head.materialized}'s builds are not sized. {build.basis}"
                )
                return est
            est.credits_point = build.credits_point - monthly  # type: ignore[operator]
            est.credits_low = build.credits_low - monthly  # type: ignore[operator]
            est.credits_high = build.credits_high - monthly  # type: ignore[operator]
            est.confidence = build.confidence
            est.basis = f"Refreshes stop (saves {monthly:.3g} credits/month); {build.basis} {today}"
            return est
        if change.sql_changed:
            est.basis = (
                "Not sized: the query changed, and EXPLAIN shows a full scan, not what an "
                f"incremental refresh reads. {today}"
            )
            return est

        low = high = point = 1.0
        notes: list[str] = []
        changes = change.config_changes
        if "target_lag" in changes:
            new_s = lag_seconds(head.config.get("target_lag"))
            seconds = measured.window_days * 86400
            rate = measured.data_refreshes() / seconds if seconds > 0 else 0.0
            if new_s is None:
                est.basis = (
                    f"Not sized: target_lag {head.config.get('target_lag')} refreshes when "
                    f"the tables that read it need it, which history cannot tell. {today}"
                )
                return est
            if rate > 0:
                # Refreshes with new data happen at most once per lag. The work per
                # refresh falls as they get closer together, so: between the same total
                # work (1x) and the same cost per refresh at the new count.
                ratio = (1 / new_s) / rate
                if ratio > 1:
                    low, high, point = 1.0, ratio, ratio**0.5
                    notes.append(
                        f"target_lag {head.config.get('target_lag')}: up to {_num(ratio)}x as "
                        "many refreshes with new data as measured, each doing less work"
                    )
                else:
                    notes.append(
                        f"target_lag {head.config.get('target_lag')} allows more refreshes "
                        "than it ran with new data, so the count should not change"
                    )
        if "refresh_mode" in changes:
            mode = str(head.config.get("refresh_mode") or "AUTO").strip().upper()
            if mode == "FULL":
                full, inc = measured.credits_per_full(), measured.credits_per_incremental()
                if full is None or not inc:
                    est.basis = (
                        "Not sized: refresh_mode FULL recomputes the whole table each "
                        "refresh, and no full refresh of it was measured to compare with "
                        f"its incremental ones. {today}"
                    )
                    return est
                f = full / inc
                f_low, f_high = _band(f)
                low, high, point = low * f_low, high * f_high, point * f
                notes.append(
                    f"refresh_mode FULL: a measured full refresh cost {_num(f)}x an "
                    f"incremental one ({measured.full_refreshes} full refreshes measured)"
                )
        if "snowflake_warehouse" in changes:
            old, new = changes["snowflake_warehouse"]
            old_size = self.warehouse_sizes.get(old or "") or self._warehouse_size(old)
            new_size = self.warehouse_sizes.get(new or "") or self._warehouse_size(new)
            if not (old_size and new_size):
                est.basis = f"Not sized: warehouse changed to one of unknown size. {today}"
                return est
            s = WAREHOUSE_CREDITS_PER_HOUR[new_size] / WAREHOUSE_CREDITS_PER_HOUR[old_size]
            lo, hi = sorted((1.0, s))
            low, high, point = low * lo, high * hi, point * (lo + hi) / 2
            notes.append(f"warehouse {old_size} -> {new_size} ({s:g}x credits/hour)")
        est.credits_point = monthly * (point - 1)
        est.credits_low = monthly * (low - 1)
        est.credits_high = monthly * (high - 1)
        est.confidence = "history"
        est.basis = ("; ".join(notes) + ". " if notes else "No change to its refreshes. ") + today
        return est

    def _refreshes(self, model: Model):
        if not self.history:
            return None
        return self.history.dynamic_tables.get(object_key(model.relation_name) or "")

    def _warehouse_size(self, name: str | None) -> str | None:
        usage = self.history.warehouses.get((name or "").upper()) if self.history else None
        return usage.size if usage else None

    def _removed(self, change: Change) -> Estimate:
        base = self._baseline(change.unique_id)
        est = Estimate(change.unique_id, change.name, "removed", "Model removed", "", "none")
        if base is None:
            est.basis = "No runs in the history window."
            if change.model.materialized in NO_BUILD:
                est.credits_point = est.credits_low = est.credits_high = 0.0
                est.basis = "Views and ephemeral models have no build cost."
                est.confidence = "heuristic"
            return est
        monthly = base.monthly_credits()
        est.credits_point = est.credits_low = est.credits_high = -monthly
        est.baseline_credits = monthly
        est.confidence = "history"
        est.basis = f"Saves its measured cost ({_num(base.runs_per_day)} runs/day)."
        return est

    def _new_build(self, change: Change, summary: str) -> Estimate:
        head = change.head
        assert head is not None
        est = Estimate(change.unique_id, change.name, change.kind, summary, "", "none")
        if head.materialized in NO_BUILD:
            est.credits_point = est.credits_low = est.credits_high = 0.0
            est.confidence = "heuristic"
            est.basis = f"`{head.materialized}` models have no build cost (readers pay)."
            return est
        if self.history is None:
            est.basis = "Not sized: no cost history supplied (run `snowgate history`)."
            return est
        scanned = self.explainer.bytes_for(head, "head")
        if scanned is None:
            est.basis = "Not sized: needs EXPLAIN (connect Snowflake) to size a new build."
            return est
        size = self._size_of(head) or self._default_size()
        calibrated = self._explain_rate(size)
        cpt = calibrated[0] if calibrated else self._credits_per_tb(size)
        runs, why = self._runs_per_day(head)
        if cpt is None or runs is None:
            est.basis = "Not sized: needs cost history to convert bytes into credits."
            return est
        rate_note = ""
        if calibrated:
            n = calibrated[1]
            rate_note = (
                f" Credits per byte from EXPLAIN on {n} table model{'s' if n > 1 else ''}"
                f" with measured cost{' on ' + size if size else ''}."
            )
        per_run = scanned / 1e12 * cpt
        point = per_run * runs * DAYS_PER_MONTH
        if head.materialized == "incremental" and has_incremental_filter(head):
            # EXPLAIN saw the first (full) build. Later runs scan less: treat the full
            # scan as the upper bound.
            est.credits_point = point * 0.25
            est.credits_low = point * 0.05
            est.credits_high = point
            est.basis = (
                f"Upper bound: full scan of {_fmt_bytes(scanned)} per run, {why} "
                f"({_num(runs)}/day). Incremental runs should scan far less.{rate_note}"
            )
        else:
            # Rough: EXPLAIN cannot see how much a model writes. On a real account, a rate
            # calibrated on aggregate models predicted 2-2.8 s for a pass-through table
            # that took 13.4 s, so the range is 5x either way.
            est.credits_point = point
            est.credits_low, est.credits_high = point / NEW_BUILD_SPREAD, point * NEW_BUILD_SPREAD
            est.basis = (
                f"Rough: scans {_fmt_bytes(scanned)} per run, {why} ({_num(runs)}/day). "
                f"With no history for this model, EXPLAIN sizes it to within about 5x.{rate_note}"
            )
        est.confidence = "explain"
        return est

    def _modified(self, change: Change) -> Estimate:
        base_model, head = change.base, change.head
        assert base_model is not None and head is not None
        summary = _summarize(change)
        baseline = self._baseline(change.unique_id)

        if base_model.materialized in NO_BUILD and head.materialized not in NO_BUILD:
            return self._new_build(change, summary)

        est = Estimate(change.unique_id, change.name, "modified", summary, "", "none")

        if baseline is None:
            if head.materialized in NO_BUILD:
                est.credits_point = est.credits_low = est.credits_high = 0.0
                est.confidence = "heuristic"
                est.basis = f"`{head.materialized}` models have no build cost."
                return est
            sized = self._new_build(change, summary)
            if sized.sized:
                sized.basis = "No history for this model; sized as a new build. " + sized.basis
            elif self.history is not None and change.unique_id in self.history.pending:
                sized.basis = (
                    "Not sized: Snowflake has not attributed credits to this model's recent "
                    "runs yet (QUERY_ATTRIBUTION_HISTORY lags by up to about 8 hours)."
                )
            elif self.history is not None:
                sized.basis = (
                    "Not sized: no runs of this model in the history window, and EXPLAIN is "
                    "needed to size it from scratch."
                )
            return sized

        monthly = baseline.monthly_credits()
        est.baseline_credits = monthly

        if head.materialized in NO_BUILD:
            est.credits_point = est.credits_low = -monthly
            est.credits_high = 0.0
            est.confidence = "history"
            est.basis = (
                "Build cost removed. Queries that read it now recompute its logic (not measured)."
            )
            return est

        factor_low = factor_high = factor_point = 1.0
        floor = False
        notes: list[str] = []
        sized_by = "history"

        # Deleting the is_incremental() filter of a model that stays incremental: every
        # run now MERGEs the whole source into the table.
        merges_everything = (
            head.materialized == "incremental"
            and has_incremental_filter(base_model)
            and not has_incremental_filter(head)
        )
        rebuilds_fully = (
            (base_model.materialized == "incremental" and head.materialized == "table")
            or (head.full_refresh and not base_model.full_refresh)
            or merges_everything
        )

        # The model's own full builds are CREATE TABLE AS. They price a switch to a table
        # or --full-refresh, not a whole-source MERGE: on a real account the MERGE billed
        # 1.7x, 9.1x and 10.5x what its first build predicted (15M, 45M and 150M rows,
        # docs/VALIDATION.md, 2026-12-06), so that case goes to EXPLAIN instead.
        measured_full = (
            rebuilds_fully
            and not merges_everything
            and baseline.full_runs > 0
            and baseline.full_credits_per_run is not None
            and baseline.credits_per_run > 0
        )
        if measured_full:
            # Best evidence: this model's own full builds (first build, --full-refresh)
            # in the history window. On a real account the first build's execution time
            # matched the rebuild-every-run time within 1% (validation trial, 2026-12-05).
            ratio = baseline.full_credits_per_run / baseline.credits_per_run  # type: ignore[operator]
            factor_point = ratio
            factor_low, factor_high = _band(ratio)
            notes.append(
                f"full rebuild every run: measured full builds of this model cost {_num(ratio)}x "
                f"an average run today ({baseline.full_runs} in the window)"
            )
            if change.sql_changed:
                notes.append("its SQL also changed, which this does not include")
        elif change.sql_changed or rebuilds_fully:
            # EXPLAIN on both sides, so both byte counts use the same measure
            # (bytesAssigned: whole partitions, all columns).
            head_bytes = self.explainer.bytes_for(head, "head")
            base_bytes = self.explainer.bytes_for(base_model, "base")
            if merges_everything:
                what = "every run merges the whole source; its full builds do not show that cost"
            else:
                what = "full rebuild" if rebuilds_fully else "new SQL"
            if head_bytes is None or not base_bytes:
                est.basis = (
                    "Not sized: the query changed and EXPLAIN is needed to compare bytes "
                    f"scanned ({what})."
                )
                return est
            ratio = head_bytes / base_bytes
            if rebuilds_fully:
                # Bytes are an upper bound here, not an estimate: incremental MERGE runs
                # carry fixed costs (joining and rewriting the target) that a full
                # CREATE TABLE AS does not. Measured on a real account: bytes 8x, time
                # 1.7x. Report the range, centred in log scale.
                lo, hi = sorted((1.0, ratio))
                factor_low, factor_high = lo, hi
                factor_point = (lo * hi) ** 0.5
                if merges_everything:
                    # Removed filter, measured: billed growth was 0.52x, 0.43x and
                    # 1.03x the byte ratio (15M, 45M, 150M rows), so not a hard bound.
                    notes.append(
                        "is_incremental() filter removed, so every run merges the whole "
                        f"source: EXPLAIN assigns {_fmt_bytes(head_bytes)} vs "
                        f"{_fmt_bytes(base_bytes)} ({_num(ratio)}x). On a real account the "
                        "cost grew between about half and all of the byte ratio"
                    )
                else:
                    notes.append(
                        f"full rebuild: EXPLAIN assigns {_fmt_bytes(head_bytes)} vs "
                        f"{_fmt_bytes(base_bytes)} ({_num(ratio)}x), an upper bound: time "
                        "grows less than bytes because incremental merges have fixed costs"
                    )
            elif (
                base_model.materialized == "table"
                and head.materialized == "incremental"
                and ratio < 1
            ):
                # The mirror of "full rebuild": an incremental run reads less, but also
                # pays to find and replace rows in the existing table, so bytes are a
                # lower bound on what is left of the cost. Centred in log scale.
                factor_low, factor_high = ratio, 1.0
                factor_point = ratio**0.5
                notes.append(
                    f"table -> incremental: EXPLAIN assigns {_fmt_bytes(head_bytes)} vs "
                    f"{_fmt_bytes(base_bytes)} ({_num(ratio)}x), a lower bound: an "
                    "incremental run also pays to update the existing table"
                )
            else:
                note = (
                    f"{what}: scans {_fmt_bytes(head_bytes)} vs {_fmt_bytes(base_bytes)} "
                    f"({ratio:.2f}x)"
                )
                gained: list[str] = []
                lower = upper = ratio
                shape = self._plan_shape(base_model, head)
                if shape is not None:
                    weighted, gained = shape
                    if abs(weighted - ratio) > 0.005 and weighted > 0:
                        # Assigned bytes count every column of a micro-partition; the query
                        # reads only some. Twice the columns over the same bytes billed
                        # 1.66x at 1.5B rows and 0.86-1.3x at 15M-150M, where a run's fixed
                        # costs dominate: the cost lies between the two ratios.
                        lower, upper = sorted((ratio, weighted))
                        ratio = (lower * upper) ** 0.5
                        note += (
                            f"; weighted by the columns it reads, {weighted:.2f}x: "
                            f"priced between the two, {ratio:.2f}x"
                        )
                factor_point = ratio
                if gained:
                    # Bytes do not show the work of a join, sort or window the plan gains:
                    # the same bytes with one more join billed 1.6-1.8x. Twice either way.
                    factor_low, factor_high = lower / PLAN_SPREAD, upper * PLAN_SPREAD
                    floor = True
                    note += (
                        f"; its plan also gains {', '.join(gained)}, which scanned bytes "
                        "do not show: a lower bound, and a CI build (--ci-run-results) "
                        "measures it"
                    )
                else:
                    factor_low, factor_high = _band(lower)[0], _band(upper)[1]
                notes.append(note)
            sized_by = "explain"

        resume_floor: float | None = None
        alone_point: float | None = None
        if "snowflake_warehouse" in change.config_changes:
            old, new = change.config_changes["snowflake_warehouse"]
            old_size = self.warehouse_sizes.get(old or "") or baseline.warehouse_size
            new_size = self.warehouse_sizes.get(new or "")
            if old_size and new_size:
                s = WAREHOUSE_CREDITS_PER_HOUR[new_size] / WAREHOUSE_CREDITS_PER_HOUR[old_size]
                # Between perfect speedup (same credits) and no speedup (s times credits).
                lo, hi = sorted((1.0, s))
                factor_low *= lo
                factor_high *= hi
                factor_point *= (lo + hi) / 2
                notes.append(f"warehouse {old_size} -> {new_size} ({s:g}x credits/hour)")
                sized_by = "explain" if sized_by == "explain" else "heuristic"
                if new and not self._warehouse_in_use(new, change.unique_id):
                    # Query history leaves idle time out. A model alone on a warehouse pays
                    # for the resume and the idle tail: measured ~10x the query's own cost
                    # (4-second model alone on SMALL, docs/VALIDATION.md, 2026-12-06).
                    rate, rate_basis = self._warehouse_rate(new, new_size)
                    tail = self._idle_tail(new)
                    runs_month = baseline.runs_per_day * DAYS_PER_MONTH
                    if tail is not None and baseline.seconds_per_run is not None:
                        # Each run is a whole session: the query (between full speedup
                        # and none on the bigger warehouse) plus the idle tail, billed
                        # at least the resume minimum.
                        idle, idle_basis = tail

                        def session(query_seconds: float) -> float:
                            billed = max(RESUME_MINIMUM_SECONDS, query_seconds + idle)
                            return runs_month * billed / 3600 * rate

                        fast = session(baseline.seconds_per_run / max(s, 1.0))
                        slow = session(baseline.seconds_per_run)
                        alone_point, resume_floor = (fast + slow) / 2, slow
                        notes.append(
                            f"{new} runs no other model in the history, so each run "
                            f"likely pays for a whole session: the query plus {idle:.0f} s "
                            f"idle until auto-suspend ({idle_basis}), at {rate_basis}"
                        )
                    else:
                        resume_floor = runs_month * RESUME_MINIMUM_SECONDS / 3600 * rate
                        at = "" if rate_basis.endswith("list price") else f" at {rate_basis}"
                        notes.append(
                            f"{new} runs no other model in the history, so each run may "
                            f"also pay to resume it ({RESUME_MINIMUM_SECONDS}-second "
                            f"minimum{at}, in the range) and to idle until auto-suspend "
                            "(not in the range)"
                        )
            else:
                est.basis = "Not sized: warehouse changed to one of unknown size."
                return est

        # Settings that change how an incremental run executes (or add reclustering) show
        # in neither the history nor EXPLAIN. Alone, the change is not sized; next to a
        # sized change, the basis says what is left out.
        unpriced = [
            k
            for k in UNPRICED_CONFIG
            if k in change.config_changes
            and (k in ("cluster_by", "automatic_clustering") or _incremental(head))
            and not (k in FOLLOWS_MATERIALIZED and "materialized" in change.config_changes)
        ]
        if unpriced and not notes:
            keys = ", ".join(unpriced)
            est.basis = (
                f"Not sized: {keys} changed. Neither this model's history nor EXPLAIN shows "
                "what that does to its runs; a CI build that runs it the way production "
                "does (--ci-run-results) measures it."
            )
            return est
        if unpriced:
            notes.append(f"its {', '.join(unpriced)} also changed, which this does not include")

        point = monthly * (factor_point - 1)
        high = monthly * (factor_high - 1)
        if resume_floor is not None:
            high = max(high, resume_floor - monthly)
        if alone_point is not None:
            # The low end stays the query alone: something outside dbt may share it.
            point = max(point, alone_point - monthly)
        est.credits_point = point
        est.credits_low = monthly * (factor_low - 1)
        est.credits_high = high
        est.confidence = sized_by
        est.floor = floor
        if notes:
            est.basis = "; ".join(notes) + f". Today: {_num(baseline.runs_per_day)} runs/day."
        else:
            est.basis = "No change to what it scans or where it runs."
        return est


def estimate_all(changes: list[Change], estimator: Estimator) -> list[Estimate]:
    return [estimator.estimate(c) for c in changes]


def totals(estimates: list[Estimate]) -> Totals:
    sized = [e for e in estimates if e.sized]
    return Totals(
        point=sum(e.credits_point for e in sized),  # type: ignore[misc]
        low=sum(e.credits_low for e in sized),  # type: ignore[misc]
        high=sum(e.credits_high for e in sized),  # type: ignore[misc]
        sized=len(sized),
        unsized=len(estimates) - len(sized),
        floors=sum(1 for e in sized if e.floor),
    )


# Incremental-only settings that follow from a materialization change.
FOLLOWS_MATERIALIZED = ("unique_key", "incremental_strategy", "incremental_predicates")


def _incremental(model: Model) -> bool:
    return model.materialized == "incremental"


def _summarize(change: Change) -> str:
    parts: list[str] = []
    if change.sql_changed:
        parts.append("SQL changed")
    keys = dict(change.config_changes)
    if "materialized" in keys:
        for k in FOLLOWS_MATERIALIZED:
            keys.pop(k, None)
    for key, (old, new) in keys.items():
        if key == "materialized":
            parts.append(f"{old} -> {new}")
        elif key == "snowflake_warehouse":
            parts.append(f"warehouse {old or 'default'} -> {new or 'default'}")
        elif key in ("target_lag", "refresh_mode"):
            parts.append(f"{key} {old or 'default'} -> {new or 'default'}")
        elif key == "full_refresh" and new:
            parts.append("full_refresh on")
        else:
            parts.append(f"{key} changed")
    return ", ".join(parts) or "changed"


def _fmt_bytes(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if abs(n) < 1000 or unit == "PB":
            return f"{n:.3g} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1000
    return f"{n:.3g} PB"
