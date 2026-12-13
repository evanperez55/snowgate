"""Static cost-risk rules over a manifest diff.

Each rule looks at one Change and returns zero or more Findings. Rules never need a
Snowflake connection; they encode the dbt-on-Snowflake mistakes that most often show
up as a bill increase weeks later.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

import sqlglot
from sqlglot import exp

from .manifest import Change, Model, filters_on_is_incremental, strip_config

if TYPE_CHECKING:  # history imports normalize_size from this module
    from .history import History

Severity = Literal["high", "medium", "info"]
SEVERITY_ORDER = {"high": 0, "medium": 1, "info": 2}

# Credits per hour by standard warehouse size (Snowflake list values).
WAREHOUSE_CREDITS_PER_HOUR = {
    "XSMALL": 1,
    "SMALL": 2,
    "MEDIUM": 4,
    "LARGE": 8,
    "XLARGE": 16,
    "XXLARGE": 32,
    "XXXLARGE": 64,
    "X4LARGE": 128,
    "X5LARGE": 256,
    "X6LARGE": 512,
}

_SIZE_ALIASES = {
    "XS": "XSMALL",
    "X-SMALL": "XSMALL",
    "XSMALL": "XSMALL",
    "S": "SMALL",
    "SMALL": "SMALL",
    "M": "MEDIUM",
    "MEDIUM": "MEDIUM",
    "L": "LARGE",
    "LARGE": "LARGE",
    "XL": "XLARGE",
    "X-LARGE": "XLARGE",
    "XLARGE": "XLARGE",
    "2XL": "XXLARGE",
    "XXL": "XXLARGE",
    "2X-LARGE": "XXLARGE",
    "XXLARGE": "XXLARGE",
    "3XL": "XXXLARGE",
    "XXXL": "XXXLARGE",
    "3X-LARGE": "XXXLARGE",
    "XXXLARGE": "XXXLARGE",
    "4XL": "X4LARGE",
    "4X-LARGE": "X4LARGE",
    "X4LARGE": "X4LARGE",
    "5XL": "X5LARGE",
    "5X-LARGE": "X5LARGE",
    "X5LARGE": "X5LARGE",
    "6XL": "X6LARGE",
    "6X-LARGE": "X6LARGE",
    "X6LARGE": "X6LARGE",
}


def normalize_size(size: str | None) -> str | None:
    if not size:
        return None
    return _SIZE_ALIASES.get(size.strip().upper().replace("_", "-"))


@dataclass(frozen=True)
class Finding:
    rule_id: str
    severity: Severity
    unique_id: str
    model_name: str
    message: str
    fix: str


def has_incremental_filter(model: Model) -> bool:
    """Whether incremental runs read only new data: is_incremental() in the model's code
    or in a macro it calls, or dbt's microbatch strategy (dbt adds the time filter
    itself; microbatch models must not use is_incremental())."""
    if model.incremental_strategy == "microbatch":
        return True
    if model.macro_incremental_filter or filters_on_is_incremental(model.raw_code):
        return True
    return reads_only_changes(model) or reads_no_table(model)


# Columns only a Snowflake stream (or a CHANGES clause) has: such a read returns the rows
# changed since it was last consumed, so it needs no is_incremental() filter.
_CHANGE_READ = re.compile(
    r"(?<![\"\w$])metadata\$(?:action|isupdate|row_id)\b(?!\")|\bchanges\s*\(\s*information\s*=>",
    re.I,
)
# A column written under a stream column's name (`'INSERT' as "METADATA$ACTION"`, a model
# that imitates a stream's shape) reads nothing from a stream.
_CHANGE_ALIAS = re.compile(r"\bas\s+\"?metadata\$\w+\"?", re.I)


def reads_only_changes(model: Model) -> bool:
    code = _CHANGE_ALIAS.sub("", model.compiled_code or model.raw_code)
    return bool(_CHANGE_READ.search(code))


def reads_no_table(model: Model) -> bool:
    """Whether the model selects from no table at all (only its own CTEs or none):
    e.g. dbt_artifacts' result tables, `select null ... from dummy_cte where 1 = 0`,
    filled by an on-run-end hook. Any SQL written by a macro may read a table, so a model
    with one never counts (a model that is only `{{ get_scd_sql(source_sql) }}` flattens to
    no FROM at all)."""
    sql = analysis_sql(model)
    if JINJA_PLACEHOLDER in sql:
        return False
    try:
        trees = [t for t in sqlglot.parse(sql, read="snowflake") if t]
    except Exception:  # noqa: BLE001  (sqlglot raises several error types)
        return False
    if not trees or not all(isinstance(t, exp.Query) for t in trees):
        return False
    for tree in trees:
        ctes = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
        for clause in (*tree.find_all(exp.From), *tree.find_all(exp.Join)):
            source = clause.this
            if isinstance(source, exp.Subquery):
                continue  # its own FROM is checked in turn
            if isinstance(source, exp.Values):
                continue  # inline rows
            # A table function (`table(information_schema.query_history(...))`), a lateral
            # flatten or any other source reads something.
            if not isinstance(source, exp.Table) or source.name.lower() not in ctes:
                return False
            if source.args.get("db") or source.args.get("catalog"):
                return False
    return True


# --- SQL helpers ---------------------------------------------------------------------

_JINJA_COMMENT = re.compile(r"\{#.*?#\}", re.S)
_JINJA_BLOCK = re.compile(r"\{%-?.*?-?%\}", re.S)
_REF = re.compile(
    r"\{\{-?\s*ref\(\s*(?:['\"][^'\"]+['\"]\s*,\s*)?['\"]([^'\"]+)['\"]\s*\)\s*-?\}\}"
)
_SOURCE = re.compile(
    r"\{\{-?\s*source\(\s*['\"]([^'\"]+)['\"]\s*,\s*['\"]([^'\"]+)['\"]\s*\)\s*-?\}\}"
)
_THIS = re.compile(r"\{\{-?\s*this\s*-?\}\}")
# dbt's cross-database type macros (dbt.type_string(), type_timestamp(), ...): they render
# a type, and an identifier in a type's place made CAST unparseable.
_TYPE_EXPR = re.compile(r"\{\{-?\s*(?:\w+\.)?type_\w+\s*\(\s*\)\s*-?\}\}")
# A macro alone on its line(s), after a CTE's ")" or at the top, and followed by another
# CTE or the final SELECT: it writes CTEs of its own (dedup helpers and the like). 143 of
# MIT's 874 models had one.
_CTE_MACRO = re.compile(
    r"(\)[ \t]*\r?\n\s*|\A\s*)\{\{(?:(?!\}\}).)*\}\}"
    r"(?=[ \t]*\r?\n\s*(?:,\s*\w+\s+as\s*\(|select\b))",
    re.S | re.I,
)
# A macro right after the last column of a PARTITION BY, with no comma: it renders its
# own ", column" or nothing (fivetran_utils.partition_by_source_relation in 34 of
# HubSpot's 176 models). Dropped: partition columns never matter to join checks.
_PARTITION_MACRO = re.compile(
    r"(\bpartition\s+by\s+(?:[\w.,\s\"]|\{\{(?:(?!\}\}).)*\}\})*?[\w.\"])"
    r"\s*\{\{(?:(?!\}\}).)*\}\}",
    re.S | re.I,
)
_OTHER_EXPR = re.compile(r"\{\{.*?\}\}", re.S)
# Stands in for any other Jinja expression (a macro call, a var): an identifier, so it
# parses wherever SQL allows a column or a table, and the rules can tell "unknown, came
# from a macro" from real SQL.
JINJA_PLACEHOLDER = "__snowgate_jinja__"
_PLACEHOLDER_RUN = re.compile(rf"{JINJA_PLACEHOLDER}(?:(?:\s|--[^\n]*)+{JINJA_PLACEHOLDER})+")


def _cte_stand_in(match: re.Match[str]) -> str:
    """One-row CTE in place of the macro's CTEs, so a join against it is never a finding."""
    lead = match.group(1)
    cte = f"{JINJA_PLACEHOLDER} as (select 1 as {JINJA_PLACEHOLDER})"
    return f"{lead}, {cte}" if lead.startswith(")") else f"{lead}with {cte}"


_STATEMENT_BLOCKS = {"for", "macro", "call", "filter", "raw"}


def _first_branches(sql: str) -> str:
    """Jinja statements taken out, keeping one rendering: the first branch of each
    {% if %} chain (its {% elif %}/{% else %} branches dropped) and nothing captured by
    {% set x %}...{% endset %}, {% call %} or {% macro %}. Keeping every branch wrote
    `"database" database` or two SELECTs where a query has one (dbt_artifacts, a Snowflake
    demo project's SCD models)."""
    out: list[str] = []
    stack: list[str] = []
    skip_from: int | None = None  # stack depth whose content is being dropped
    pos = 0
    for tag in _JINJA_BLOCK.finditer(sql):
        if skip_from is None:
            out.append(sql[pos : tag.start()])
        pos = tag.end()
        inner = tag.group(0).strip("{%-} \t\r\n")
        word = inner.split(None, 1)[0] if inner else ""
        if word == "if":
            stack.append("if")
        elif word in _STATEMENT_BLOCKS or (word == "set" and "=" not in inner):
            stack.append(word)
            if word in ("set", "call", "macro") and skip_from is None:
                skip_from = len(stack)
        elif word in ("elif", "else") and stack and stack[-1] == "if":
            if skip_from is None:
                skip_from = len(stack)
        elif word.startswith("end") and stack:
            if skip_from == len(stack):
                skip_from = None
            stack.pop()
    if skip_from is None:
        out.append(sql[pos:])
    return "".join(out)


def analysis_sql(model: Model) -> str:
    """SQL to parse: compiled code when available, else raw code with Jinja flattened.

    The flattening is lossy (one branch of each `{% if %}` is kept, whichever dbt would
    really render), which is fine for structural checks such as "is there a join without
    a condition".
    """
    if model.compiled_code:
        return model.compiled_code
    sql = _JINJA_COMMENT.sub("", model.raw_code)
    # config() configures the model and renders to nothing; a placeholder left at the
    # top of the file made most models unparseable. Its hooks can hold `{{ macro() }}`,
    # so the call is matched by its parentheses, not by the first `) }}`.
    sql = strip_config(sql)
    sql = _first_branches(sql)
    sql = _REF.sub(lambda m: m.group(1), sql)
    sql = _SOURCE.sub(lambda m: f"{m.group(1)}.{m.group(2)}", sql)
    sql = _THIS.sub("__this__", sql)
    sql = _TYPE_EXPR.sub("varchar", sql)
    sql = _CTE_MACRO.sub(_cte_stand_in, sql)
    sql = _PARTITION_MACRO.sub(lambda m: m.group(1), sql)
    sql = _OTHER_EXPR.sub(JINJA_PLACEHOLDER, sql)
    # Macros side by side (column-list helpers stacked in one SELECT, 13 of HubSpot's
    # staging models) are one unknown stretch of SQL, not several identifiers in a row.
    sql = _PLACEHOLDER_RUN.sub(JINJA_PLACEHOLDER, sql)
    return sql


def _is_tautology(on: exp.Expression) -> bool:
    if isinstance(on, exp.Boolean):
        return on.this is True
    if isinstance(on, exp.EQ):
        left, right = on.left, on.right
        if isinstance(left, exp.Literal) and isinstance(right, exp.Literal):
            return left.this == right.this
    return False


def _is_aggregate(projection: exp.Expression) -> bool:
    expr = projection.this if isinstance(projection, exp.Alias) else projection
    return expr.find(exp.AggFunc) is not None and expr.find(exp.Window) is None


def _from_jinja(node: exp.Expression) -> bool:
    """Whether the node contains a flattened Jinja expression (unknown SQL)."""
    if isinstance(node, (exp.Table, exp.Column)) and node.name == JINJA_PLACEHOLDER:
        return True
    return any(
        isinstance(n, (exp.Table, exp.Column)) and n.name == JINJA_PLACEHOLDER
        for n in node.find_all(exp.Table, exp.Column)
    )


def _qualify_keeps_one_row(qualify: exp.Expression | None) -> bool:
    """`qualify row_number() over (order by ...) = 1` (or `<= 1`) with no PARTITION BY:
    the latest row of the whole result (get-select/dbt-snowflake-monitoring's
    daily_rates). rank() is left out: ties keep several rows."""
    cond = qualify.this if isinstance(qualify, exp.Qualify) else None
    if not isinstance(cond, (exp.EQ, exp.LTE)):
        return False
    window, bound = cond.left, cond.right
    if isinstance(window, exp.Literal):  # 1 = row_number() over (...)
        if not isinstance(cond, exp.EQ):
            return False
        window, bound = bound, window
    return (
        isinstance(window, exp.Window)
        and isinstance(window.this, exp.RowNumber)
        and not window.args.get("partition_by")
        and isinstance(bound, exp.Literal)
        and str(bound.this) == "1"
    )


def _single_row_select(query: exp.Expression | None, unknown_is_one_row: bool = True) -> bool:
    """Whether a SELECT returns at most one row, judged from its shape alone."""
    if not isinstance(query, exp.Select):
        return False
    if query.args.get("group") is not None:
        return False
    limit = query.args.get("limit")
    if limit is not None:
        value = limit.expression if isinstance(limit, exp.Limit) else None
        if isinstance(value, exp.Literal) and str(value.this) in ("0", "1"):
            return True
    if _qualify_keeps_one_row(query.args.get("qualify")):
        return True
    # The FROM key is "from_" in newer sqlglot, "from" in older ones.
    has_from = query.args.get("from_") is not None or query.args.get("from") is not None
    if not has_from and not query.args.get("joins"):
        return True  # SELECT <expressions> with no FROM: one row
    projections = query.expressions
    # A projection built by a macro is unknown: it may well be an aggregate.
    return bool(projections) and all(
        _is_aggregate(p) or (unknown_is_one_row and _from_jinja(p)) for p in projections
    )


def _single_row_relation(
    right: exp.Expression, ctes: dict[str, exp.Expression], unknown_is_one_row: bool
) -> bool:
    """Whether the joined relation returns at most one row. A macro's output (an UNNEST
    helper, a CTE that is only a macro) is unknown: it counts as one row for a deliberate
    CROSS JOIN, never to excuse a JOIN that lost its ON (seeded mistakes on real models
    were missed that way)."""
    if isinstance(right, exp.Table) and right.name == JINJA_PLACEHOLDER:
        return unknown_is_one_row
    if isinstance(right, exp.Subquery):
        return _single_row_select(right.this, unknown_is_one_row)
    if isinstance(right, exp.Table) and not right.args.get("db"):
        body = ctes.get(right.name.lower())
        if body is not None and not isinstance(body, exp.Select) and _from_jinja(body):
            return unknown_is_one_row
        return _single_row_select(body, unknown_is_one_row)
    return False


_EXPLICIT_CROSS = re.compile(r"\bcross\s+join\s+(\(|[\w.\"`$]+)", re.I)


def _explicit_cross_targets(sql: str) -> list[str]:
    """Targets written after the CROSS JOIN keyword ("(" for a subquery). sqlglot turns a
    bare JOIN into CROSS too, so only the source text tells them apart."""
    return [
        m.group(1) if m.group(1) == "(" else m.group(1).split(".")[-1].strip('"`').lower()
        for m in _EXPLICIT_CROSS.finditer(sql)
    ]


def cartesian_joins(sql: str) -> list[str]:
    """Right-hand sides of cartesian joins, explicit or not (see cartesian_join_details)."""
    return [target for target, _ in cartesian_join_details(sql)]


def cartesian_join_details(sql: str) -> list[tuple[str, bool]]:
    """(right-hand side, written on purpose) for joins that pair every row
    with every row.

    Flags explicit CROSS JOIN, JOIN / INNER JOIN without ON/USING, and ON TRUE / ON 1=1. Comma
    joins are skipped (their condition usually lives in WHERE), and so are LATERAL
    FLATTEN / TABLE(...) table functions, which are row expansions, not cartesians.
    So are joins against a CTE or subquery that returns at most one row (an aggregate
    without GROUP BY, LIMIT 1, no FROM): pairing every row with one row is the usual
    way to attach a scalar, not a cartesian product.
    """
    try:
        trees = sqlglot.parse(sql, read="snowflake")
    except Exception:  # noqa: BLE001 - unparseable SQL is not a finding
        return []
    explicit = _explicit_cross_targets(sql)
    found: list[tuple[str, bool]] = []
    for tree in trees:
        if tree is None:
            continue
        ctes = {
            cte.alias_or_name.lower(): cte.this
            for cte in tree.find_all(exp.CTE)
            if cte.alias_or_name
        }
        for join in tree.find_all(exp.Join):
            right = join.this
            if isinstance(right, (exp.Lateral, exp.Unnest, exp.TableFromRows)):
                continue
            if right.alias == JINJA_PLACEHOLDER:
                continue  # "join x {{ macro }}": the macro most likely writes the ON
            kind = (join.args.get("kind") or "").upper()
            on = join.args.get("on")
            using = join.args.get("using")
            # NATURAL and ASOF joins carry their own condition (method is set for both).
            no_condition = (
                kind in ("CROSS", "INNER")
                and on is None
                and not using
                and not join.args.get("method")
            )
            if no_condition or (on is not None and _is_tautology(on)):
                if using:
                    continue
                key = "(" if isinstance(right, exp.Subquery) else right.name.lower()
                # Deliberate: the CROSS JOIN keyword, or a condition that is always true
                # (nobody types ON TRUE by accident). Accidental: a JOIN with no ON.
                is_explicit = on is not None or (kind == "CROSS" and key in explicit)
                if kind == "CROSS" and key in explicit:
                    explicit.remove(key)
                if _single_row_relation(right, ctes, unknown_is_one_row=is_explicit):
                    continue
                found.append((right.sql(dialect="snowflake"), is_explicit))
    return found


# --- rules ---------------------------------------------------------------------------


def _materialization(change: Change) -> list[Finding]:
    if change.kind != "modified" or "materialized" not in change.config_changes:
        return []
    old, new = change.config_changes["materialized"]
    uid, name = change.unique_id, change.name
    if old == "incremental" and new == "table":
        return [
            Finding(
                "SG001",
                "high",
                uid,
                name,
                "Materialization changed incremental -> table: the model will rebuild "
                "from scratch on every run instead of processing new rows.",
                "Keep it incremental, or confirm the full rebuild cost is intended.",
            )
        ]
    if old in ("table", "incremental") and new in ("view", "ephemeral"):
        readers = (
            "every query and downstream model that reads it"
            if new == "view"
            else "every downstream model that references it"
        )
        return [
            Finding(
                "SG001",
                "medium",
                uid,
                name,
                f"Materialization changed {old} -> {new}: build cost drops, but "
                f"{readers} now recomputes the logic.",
                "Check how often it is read (dashboards, downstream models).",
            )
        ]
    # Ephemeral -> table seen in a real project's history (HubSpot 428e9c37aa).
    if old in ("view", "ephemeral") and new in ("table", "incremental"):
        return [
            Finding(
                "SG001",
                "info",
                uid,
                name,
                f"Materialization changed {old} -> {new}: adds a recurring build.",
                "Usually worth it when the model is read often.",
            )
        ]
    if old == "table" and new == "incremental":
        return [
            Finding(
                "SG001",
                "info",
                uid,
                name,
                "Materialization changed table -> incremental: likely saves credits.",
                "Make sure the is_incremental() filter is selective.",
            )
        ]
    return []


def _incremental_filter(change: Change) -> list[Finding]:
    head = change.head
    if head is None or head.materialized != "incremental":
        return []
    if has_incremental_filter(head):
        return []
    base = change.base
    if base is not None and base.materialized == "incremental" and has_incremental_filter(base):
        message = (
            "The is_incremental() filter was removed: each run now reads the full "
            "source and merges every row."
        )
    else:
        message = (
            "Incremental model has no is_incremental() filter: each run reads the "
            "full source, so it costs as much as a table plus a merge."
        )
    return [
        Finding(
            "SG002",
            "high",
            change.unique_id,
            change.name,
            message,
            "Add `{% if is_incremental() %} where <ts> > (select max(<ts>) from {{ this }}) "
            "{% endif %}`.",
        )
    ]


def _cartesian(change: Change) -> list[Finding]:
    head = change.head
    if head is None:
        return []
    new_joins = cartesian_join_details(analysis_sql(head))
    old_joins = cartesian_join_details(analysis_sql(change.base)) if change.base else []
    added = list(new_joins)
    for j in old_joins:
        if j in added:
            added.remove(j)
    findings: list[Finding] = []
    accidental = [t for t, explicit in added if not explicit]
    deliberate = [t for t, explicit in added if explicit]
    if accidental:
        targets = ", ".join(f"`{j}`" for j in accidental[:3])
        findings.append(
            Finding(
                "SG003",
                "medium",
                change.unique_id,
                change.name,
                f"Join without a join condition (cartesian product) against {targets}.",
                "Add the join keys, or confirm the right-hand side is a single-row relation.",
            )
        )
    if deliberate:
        targets = ", ".join(f"`{j}`" for j in deliberate[:3])
        findings.append(
            Finding(
                "SG003",
                "info",
                change.unique_id,
                change.name,
                f"New cross join with {targets}: every row is paired with every row.",
                "Fine when intended (a date spine, a short list). Its size shows in the "
                "cost estimate when the model is sized.",
            )
        )
    return findings


def _history_size(history: History | None, name: str) -> str | None:
    """The size the cost history recorded for a warehouse, when its models agree on one."""
    if history is None:
        return None
    sizes = {
        m.warehouse_size
        for m in history.models.values()
        if m.warehouse and m.warehouse.upper() == name.upper() and m.warehouse_size
    }
    return sizes.pop() if len(sizes) == 1 else None


def _warehouse(
    change: Change, sizes: dict[str, str], history: History | None = None
) -> list[Finding]:
    if change.kind != "modified" or "snowflake_warehouse" not in change.config_changes:
        return []
    old, new = change.config_changes["snowflake_warehouse"]

    def named(name: str | None) -> str | None:
        if not name:
            return None
        return normalize_size(sizes.get(name)) or _history_size(history, name)

    old_size, new_size = named(old), named(new)
    old_text = f"{old} ({old_size})" if old else "default"
    new_text = f"{new} ({new_size})" if new else "default"
    if not old and history is not None:
        # The profile's default warehouse is not named in the manifest. For a model
        # leaving it, the cost history shows where the model runs today.
        cost = history.get(change.unique_id)
        if (
            cost is not None
            and cost.warehouse
            and cost.warehouse_size
            and (not new or cost.warehouse.upper() != new.upper())
        ):
            old_size = cost.warehouse_size
            old_text = f"{cost.warehouse} ({old_size}, where it runs today)"
    if old_size and new_size:
        ratio = WAREHOUSE_CREDITS_PER_HOUR[new_size] / WAREHOUSE_CREDITS_PER_HOUR[old_size]
        if ratio > 1:
            return [
                Finding(
                    "SG004",
                    "high" if ratio >= 4 else "medium",
                    change.unique_id,
                    change.name,
                    f"Warehouse changed {old_text} -> {new_text}: "
                    f"{ratio:g}x credits per hour. Cost rises unless the query speeds up "
                    "by the same factor.",
                    "Benchmark the model on both sizes before switching.",
                )
            ]
        if ratio < 1:
            return [
                Finding(
                    "SG004",
                    "info",
                    change.unique_id,
                    change.name,
                    f"Warehouse changed {old_text} -> {new_text}: "
                    "smaller warehouse, likely cheaper.",
                    "Watch run time for spilling to remote storage.",
                )
            ]
        return []
    # A size is missing. Say which: asking for --warehouse-size helps only for a
    # warehouse that has a name, and the profile's default has none in the manifest.
    unknown = [name for name, size in ((old, old_size), (new, new_size)) if name and not size]
    if unknown:
        fix = f"Pass --warehouse-size {unknown[0]}=SIZE so the cost change can be sized."
    else:
        fix = (
            "Compare the two sizes yourself: the default is the warehouse in the dbt "
            "profile, which the manifest does not name."
        )
    return [
        Finding(
            "SG004",
            "medium",
            change.unique_id,
            change.name,
            f"Warehouse changed {old or 'default'} -> {new or 'default'} "
            "(size unknown to snowgate).",
            fix,
        )
    ]


def _always_rebuilds(model: Model | None) -> bool:
    # full_refresh only changes an incremental model: a table already rebuilds every run
    # (seen on a table in mitodl/ol-data-platform, 2026-12-06: no cost effect).
    return model is not None and model.full_refresh and model.materialized == "incremental"


def _full_refresh(change: Change) -> list[Finding]:
    if not _always_rebuilds(change.head) or _always_rebuilds(change.base):
        return []
    return [
        Finding(
            "SG005",
            "high",
            change.unique_id,
            change.name,
            "`full_refresh: true` is set: the model rebuilds completely on every run.",
            "Remove it after the one-off rebuild; run `dbt run --full-refresh -s` instead.",
        )
    ]


def _merge_predicates(change: Change) -> list[Finding]:
    head = change.head
    if head is None or head.materialized != "incremental":
        return []
    if head.incremental_strategy != "merge" or not head.unique_key:
        return []
    if head.incremental_predicates:
        return []
    base = change.base
    if (
        base is not None
        and base.materialized == "incremental"
        and base.incremental_strategy == "merge"
        and base.unique_key
        and not base.incremental_predicates
    ):
        return []  # Pre-existing; only flag when this PR introduces it.
    return [
        Finding(
            "SG006",
            "info",
            change.unique_id,
            change.name,
            "MERGE without incremental_predicates scans the whole target table on every "
            "run to match unique keys; cost grows with table size.",
            "Add `incremental_predicates` limiting the target scan (e.g. last 7 days).",
        )
    ]


def _clustering(change: Change) -> list[Finding]:
    if change.kind != "modified" or "cluster_by" not in change.config_changes:
        return []
    old, new = change.config_changes["cluster_by"]
    if new and not old:
        return [
            Finding(
                "SG007",
                "medium",
                change.unique_id,
                change.name,
                f"cluster_by added ({_fmt_list(new)}): Automatic Clustering bills background "
                "credits whenever the table changes, outside your dbt runs.",
                "Check that queries filter on the clustering key and the table is large.",
            )
        ]
    return []


def _tags(change: Change) -> list[Finding]:
    if change.kind != "modified" or "tags" not in change.config_changes:
        return []
    old, new = change.config_changes["tags"]
    return [
        Finding(
            "SG008",
            "info",
            change.unique_id,
            change.name,
            f"Tags changed {_fmt_list(old)} -> {_fmt_list(new)}. Jobs that select by tag "
            "may now run this model more or less often.",
            "Check the job selectors that use these tags.",
        )
    ]


# Strategies that match rows on unique_key (dbt-snowflake); append, insert_overwrite and
# microbatch ignore it, so a key dropped with a move to those is not a finding.
_KEYED_STRATEGIES = {"merge", "delete+insert"}


def _key_columns(value: object) -> tuple[str, ...]:
    if not value:
        return ()
    items = value if isinstance(value, (list, tuple)) else [value]
    return tuple(sorted(str(v).strip().strip('"').lower() for v in items))


def _unique_key(change: Change) -> list[Finding]:
    base, head = change.base, change.head
    if change.kind != "modified" or base is None or head is None:
        return []
    if base.materialized != "incremental" or head.materialized != "incremental":
        return []
    if head.incremental_strategy not in _KEYED_STRATEGIES:
        return []
    old, new = _key_columns(base.unique_key), _key_columns(head.unique_key)
    if not old or old == new:
        return []  # Adding a key turns appends into merges: SG006 covers that cost.
    if not new:
        return [
            Finding(
                "SG009",
                "info",
                change.unique_id,
                change.name,
                f"unique_key removed ({_fmt_list(base.unique_key)}): the merge now only "
                "inserts, so rows it reprocesses are added again and the table keeps growing.",
                "Keep the key, or switch to `append` deliberately.",
            )
        ]
    return [
        Finding(
            "SG009",
            "info",
            change.unique_id,
            change.name,
            f"unique_key changed {_fmt_list(base.unique_key)} -> {_fmt_list(head.unique_key)}: "
            "rows already in the table were written under the old key, so merges on the new "
            "one can leave duplicates until the table is rebuilt.",
            "Plan one `dbt run --full-refresh -s` after merging (a one-time full build).",
        )
    ]


# Dynamic tables (seen in two public Snowflake projects, 2026-12-06: dbt-tpcdi turned all
# 44 models into dynamic tables). Snowflake refreshes them on its own schedule, outside
# dbt runs, so dbt's job schedule no longer says how often they are built.
_LAG = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(second|minute|hour|day)s?\s*$", re.I)
_LAG_SECONDS = {"second": 1, "minute": 60, "hour": 3600, "day": 86400}


def lag_seconds(lag: object) -> float | None:
    """`target_lag` in seconds; None for DOWNSTREAM, a missing value or one not understood."""
    m = _LAG.match(lag) if isinstance(lag, str) else None
    return float(m.group(1)) * _LAG_SECONDS[m.group(2).lower()] if m else None


def _is_downstream(lag: object) -> bool:
    return isinstance(lag, str) and lag.strip().lower() == "downstream"


def _lag_text(lag: object) -> str:
    return f"target_lag {lag}" if lag else "no target_lag"


def _refresh_mode(model: Model) -> str:
    return str(model.config.get("refresh_mode") or "AUTO").strip().upper()


def _dynamic_table(change: Change) -> list[Finding]:
    base, head = change.base, change.head
    if head is None or head.materialized != "dynamic_table":
        return []
    uid, name = change.unique_id, change.name
    lag = head.config.get("target_lag")
    schedule = (
        "only when a dynamic table that reads it needs fresh data"
        if _is_downstream(lag)
        else f"on Snowflake's schedule ({_lag_text(lag)}) whenever its sources changed"
    )
    full = _refresh_mode(head) == "FULL"
    rebuild = " Refresh mode FULL recomputes the whole table on every refresh." if full else ""
    if base is None or base.materialized != "dynamic_table":
        what = (
            "New dynamic table"
            if base is None
            else (f"Materialization changed {base.materialized} -> dynamic_table")
        )
        return [
            Finding(
                "SG010",
                "info" if base is None else "medium",
                uid,
                name,
                f"{what}: it refreshes {schedule}, outside dbt runs, on warehouse "
                f"`{head.warehouse or 'default'}`.{rebuild}",
                "Set target_lag to the freshness readers need; `downstream` refreshes only "
                "when a dependent dynamic table does.",
            )
        ]
    findings: list[Finding] = []
    old_lag = base.config.get("target_lag")
    old_s, new_s = lag_seconds(old_lag), lag_seconds(lag)
    if "target_lag" in change.config_changes:
        if old_s and new_s and new_s < old_s:
            findings.append(
                Finding(
                    "SG010",
                    "medium",
                    uid,
                    name,
                    f"target_lag shortened {old_lag} -> {lag}: up to {old_s / new_s:.3g}x as "
                    "many refreshes when its sources change that often.",
                    "Check that readers need data this fresh.",
                )
            )
        elif _is_downstream(old_lag) and new_s:
            findings.append(
                Finding(
                    "SG010",
                    "medium",
                    uid,
                    name,
                    f"target_lag changed downstream -> {lag}: it now refreshes on its own "
                    "schedule, not only when a dependent dynamic table needs it.",
                    "Keep `downstream` unless something reads this table directly.",
                )
            )
    if full and _refresh_mode(base) != "FULL":
        findings.append(
            Finding(
                "SG010",
                "medium",
                uid,
                name,
                f"refresh_mode changed {_refresh_mode(base)} -> FULL: every refresh recomputes "
                "the whole table instead of only the changed rows.",
                "Keep AUTO or INCREMENTAL unless the query cannot refresh incrementally.",
            )
        )
    return findings


def _fmt_list(value: object) -> str:
    if not value:
        return "none"
    if isinstance(value, (list, tuple)):
        return ", ".join(str(v) for v in value)
    return str(value)


_IGNORE = re.compile(r"snowgate:ignore\b([ \t]+(?:SG\d{3}[ \t,]*)+)?", re.I)


def ignored_rules(model: Model) -> set[str]:
    """Rules a model opts out of: a `snowgate:ignore SG003` comment in its SQL (no list
    means every rule), or `meta: {snowgate_ignore: [SG003]}` ("all" for every rule)."""
    ignored: set[str] = set()
    for m in _IGNORE.finditer(model.raw_code):
        listed = re.findall(r"SG\d{3}", (m.group(1) or "").upper())
        ignored.update(listed or {"*"})
    meta = model.config.get("meta") or {}
    value = meta.get("snowgate_ignore") if isinstance(meta, dict) else None
    if isinstance(value, str):
        value = [value]
    for item in value or []:
        item = str(item).strip().upper()
        ignored.add("*" if item == "ALL" else item)
    return ignored


def run_rules(
    changes: list[Change],
    warehouse_sizes: dict[str, str] | None = None,
    history: History | None = None,
) -> list[Finding]:
    """`history` is optional evidence for SG004 only: the sizes of warehouses the cost
    history saw, and where a model on the profile's default warehouse runs today."""
    sizes = warehouse_sizes or {}
    findings: list[Finding] = []
    for change in changes:
        if change.kind == "removed":
            continue
        found: list[Finding] = []
        found += _materialization(change)
        found += _incremental_filter(change)
        found += _cartesian(change)
        found += _warehouse(change, sizes, history)
        found += _full_refresh(change)
        found += _merge_predicates(change)
        found += _clustering(change)
        found += _tags(change)
        found += _unique_key(change)
        found += _dynamic_table(change)
        ignored = ignored_rules(change.head) if change.head else set()
        findings += [f for f in found if "*" not in ignored and f.rule_id not in ignored]
    findings.sort(key=lambda f: (SEVERITY_ORDER[f.severity], f.model_name, f.rule_id))
    return findings
