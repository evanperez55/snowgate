"""Load dbt manifest.json files and compare two of them.

Only models are considered: they are what a scheduled `dbt build` spends warehouse
credits on. Seeds, snapshots and tests are out of scope for v0.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

# Config keys whose change can move warehouse spend. Everything else (docs, grants,
# persist_docs, ...) is ignored when deciding whether a model "changed".
COST_CONFIG_KEYS = (
    "materialized",
    "incremental_strategy",
    "unique_key",
    "snowflake_warehouse",
    "cluster_by",
    "automatic_clustering",
    "full_refresh",
    "incremental_predicates",
    "enabled",
    "tags",
    "target_lag",
    "refresh_mode",
)


@dataclass(frozen=True)
class Model:
    unique_id: str
    name: str
    materialized: str
    raw_code: str
    compiled_code: str | None
    config: dict[str, Any]
    depends_on: tuple[str, ...]
    path: str
    checksum: str
    # True when a macro the model calls (directly or through other macros) calls
    # is_incremental(): projects often wrap their incremental filter in a macro.
    macro_incremental_filter: bool = False
    # database.schema.identifier as dbt renders it (quoted parts keep their case).
    relation_name: str | None = None

    @property
    def warehouse(self) -> str | None:
        return self.config.get("snowflake_warehouse")

    @property
    def incremental_strategy(self) -> str | None:
        strategy = self.config.get("incremental_strategy")
        if strategy is None and self.materialized == "incremental":
            # dbt-snowflake's default strategy.
            return "merge"
        return strategy

    @property
    def unique_key(self) -> Any:
        return self.config.get("unique_key")

    @property
    def cluster_by(self) -> Any:
        return self.config.get("cluster_by")

    @property
    def full_refresh(self) -> bool:
        return self.config.get("full_refresh") is True

    @property
    def incremental_predicates(self) -> Any:
        return self.config.get("incremental_predicates")

    @property
    def tags(self) -> tuple[str, ...]:
        tags = self.config.get("tags") or []
        if isinstance(tags, str):
            tags = [tags]
        return tuple(sorted(tags))

    def cost_config(self) -> dict[str, Any]:
        return {k: _normalize(self.config.get(k)) for k in COST_CONFIG_KEYS}


def _normalize(value: Any) -> Any:
    if isinstance(value, list):
        return tuple(_normalize(v) for v in value)
    if isinstance(value, str):
        return value.strip()
    return value


def load_manifest(path: str | Path) -> dict[str, Model]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"{path} is not JSON ({exc}): pass dbt's target/manifest.json") from exc
    # Another dbt artifact (run_results.json, catalog.json) parses as JSON and would
    # read as a project with no models, which makes every model of the other side "new".
    if not isinstance(data, dict) or not isinstance(data.get("nodes"), dict):
        raise ValueError(
            f'{path} is not a dbt manifest (no "nodes"): pass target/manifest.json '
            "from `dbt compile` or `dbt parse`"
        )
    return models_from_manifest(data)


_IS_INCREMENTAL_CALL = re.compile(r"\bis_incremental\s*\(\s*\)")
_NOT_INCREMENTAL = re.compile(r"\bnot\s+is_incremental\s*\(\s*\)")
_JINJA_NOTE = re.compile(r"\{#.*?#\}", re.S)
_JINJA_TAG = re.compile(r"\{%-?\s*(.*?)\s*-?%\}", re.S)
_EXPR_USING_IS_INCREMENTAL = re.compile(
    r"\{\{(?:(?!\}\}).)*\bis_incremental\s*\(\s*\)(?:(?!\}\}).)*\}\}", re.S
)
_SQL_COMMENT = re.compile(r"--[^\n]*|/\*.*?\*/", re.S)
_SET_NAME = re.compile(r"\{%-?\s*set\s+(\w+)\s*=")
_INLINE_SET = re.compile(r"^set\s+(\w+)\s*=.*\bis_incremental\s*\(\s*\)", re.S)
# What a filter writes: a WHERE / AND clause or a comparison.
_PREDICATE = re.compile(r"\b(?:where|and|or|qualify|having|between)\b|[<>]=?|!=", re.I)
_BLOCK_OPEN = {"if", "for", "macro", "call", "filter", "raw"}
_BLOCK_CLOSE = {"endif", "endfor", "endmacro", "endcall", "endfilter", "endraw", "endset"}
# SQL captured rather than rendered: {% set name %}...{% endset %} stores it in a
# variable, {% call statement(...) %}...{% endcall %} runs it as a separate query.
_BLOCK_SET = re.compile(r"\{%-?\s*set\s+(\w+)\s*-?%\}(.*?)\{%-?\s*endset\s*-?%\}", re.S)
_CALL_BLOCK = re.compile(r"\{%-?\s*call\b.*?-?%\}.*?\{%-?\s*endcall\s*-?%\}", re.S)
_CONFIG_START = re.compile(r"\{\{-?\s*config\s*\(")
_JINJA_EXPR = re.compile(r"\{\{.*?\}\}", re.S)
# A branch that reads the model's own table: `select <keys> from {{ this }}`, the
# "existing rows" side of a change comparison (an SCD macro in a Snowflake demo project).
_FROM_THIS = re.compile(r"\bfrom\s+\{\{-?\s*this\s*-?\}\}", re.I)
_JOIN = re.compile(r"\bjoin\b", re.I)
_WATERMARK = re.compile(r"\b(?:max|min)\s*\(", re.I)


def _tag_word(tag: re.Match[str]) -> str:
    words = tag.group(1).split(None, 1)
    return words[0] if words else ""


def strip_config(code: str) -> str:
    """Code without its {{ config(...) }} calls. Hooks in config are SQL strings run
    before or after the model (`"{% if not is_incremental() %} drop stream ... {% endif %}"`
    in a Snowflake demo project): they decide nothing about what the model reads.
    Parentheses are matched outside quotes, so a hook's own `{{ macro() }}` cannot end
    the call early."""
    out, pos = [], 0
    for m in _CONFIG_START.finditer(code):
        if m.start() < pos:
            continue
        depth, i, quote = 1, m.end(), ""
        while i < len(code) and depth:
            ch = code[i]
            if quote:
                if ch == "\\":
                    i += 1
                elif ch == quote:
                    quote = ""
            elif ch in "'\"":
                quote = ch
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            i += 1
        close = re.match(r"\s*-?\}\}", code[i:])
        if depth or not close:
            continue  # unbalanced: leave the code as it is
        out.append(code[pos : m.start()])
        pos = i + close.end()
    out.append(code[pos:])
    return "".join(out)


def _captured_removed(text: str) -> str:
    return _CALL_BLOCK.sub("", _BLOCK_SET.sub("", text))


def _renders(text: str) -> bool:
    """Whether Jinja text writes anything into the query: SQL or a {{ }} expression,
    once statements ({% set %}, nested tags), captured SQL and comments are taken out."""
    return bool(_SQL_COMMENT.sub("", _JINJA_TAG.sub("", _captured_removed(text))).strip())


def _writes_filter(text: str) -> bool:
    """Whether an is_incremental() branch narrows what the run reads. Anything it renders
    counts, except a plain read of the model's own table (`select <keys> from {{ this }}`
    with no predicate, join or max/min): that is the existing-rows side of a comparison,
    and the source is still read in full. A watermark (`select max(day) from {{ this }}`,
    its result moving a date spine's start in fivetran/dbt_hubspot) does narrow the run."""
    if not _renders(text):
        return False
    body = _SQL_COMMENT.sub("", _JINJA_TAG.sub("", _captured_removed(text)))
    if _FROM_THIS.search(body):
        sql = _JINJA_EXPR.sub(" ", body)
        return bool(_PREDICATE.search(sql) or _JOIN.search(sql) or _WATERMARK.search(sql))
    return True


def _if_chain(text: str, tags: list[re.Match[str]], start: int) -> list[tuple[str, str]]:
    """(condition, branch text) for each branch of the {% if %} at tags[start]; the
    {% else %} branch has condition "else"."""
    branches: list[tuple[str, str]] = []
    cond, begin, depth = tags[start].group(1), tags[start].end(), 0
    for tag in tags[start + 1 :]:
        word = _tag_word(tag)
        if depth == 0 and word in ("elif", "else", "endif"):
            branches.append((cond, text[begin : tag.start()]))
            if word == "endif":
                return branches
            cond, begin = (tag.group(1) if word == "elif" else "else"), tag.end()
        elif word in _BLOCK_OPEN or (word == "set" and "=" not in tag.group(1)):
            depth += 1
        elif word in _BLOCK_CLOSE:
            depth -= 1
    branches.append((cond, text[begin:]))
    return branches


def filters_on_is_incremental(code: str) -> bool:
    """Whether is_incremental() decides what SQL an incremental run writes: an
    {% if is_incremental() %} branch (or the {% else %} of an `if not is_incremental()`)
    that renders SQL, or a {{ }} expression that uses it. A branch that only sets
    variables (a schema check, a lookback setting) filters nothing: seeded mistakes on
    real models (mitodl/ol-data-platform, fivetran/dbt_hubspot) were missed when any
    mention of is_incremental() counted as a filter."""
    code = strip_config(_JINJA_NOTE.sub("", code))
    if _EXPR_USING_IS_INCREMENTAL.search(code):
        return True
    tags = list(_JINJA_TAG.finditer(code))
    # Variables set only on incremental runs (a stored watermark, a lookback date).
    incremental_vars: set[str] = set()
    for i, tag in enumerate(tags):
        inline = _INLINE_SET.match(tag.group(1))
        if inline:
            incremental_vars.add(inline.group(1))
        if _tag_word(tag) != "if":
            continue
        negated_before = False
        for cond, branch in _if_chain(code, tags, i):
            if cond == "else":
                if negated_before and _writes_filter(branch):
                    return True
            elif _IS_INCREMENTAL_CALL.search(cond):
                if _NOT_INCREMENTAL.search(cond):
                    negated_before = True
                elif _writes_filter(branch):
                    return True
                else:
                    incremental_vars.update(_SET_NAME.findall(branch))
                    # {% set clause %} where ... {% endset %}, written later as {{ clause }}.
                    for name, captured in _BLOCK_SET.findall(branch):
                        used = re.search(rf"\{{\{{-?\s*{name}\s*-?\}}\}}", code)
                        if used and _PREDICATE.search(_SQL_COMMENT.sub("", captured)):
                            return True
    # A branch gated on such a variable filters when it writes a predicate:
    # {% if is_incremental() %}{% set floor = run_query(...) %}{% endif %} ...
    # {% if floor is not none %} and loaded_at >= '{{ floor }}' {% endif %}
    # (mitodl/ol-data-platform). A branch that adds a column is a schema check.
    for i, tag in enumerate(tags):
        if _tag_word(tag) != "if":
            continue
        for cond, branch in _if_chain(code, tags, i):
            uses_var = any(re.search(rf"\b{v}\b", cond) for v in incremental_vars)
            text = _SQL_COMMENT.sub("", _JINJA_TAG.sub("", branch))
            if cond != "else" and uses_var and _PREDICATE.search(text):
                return True
    return False


def _macros_with_incremental_filter(data: dict[str, Any]) -> set[str]:
    """Macros that filter on is_incremental() (see filters_on_is_incremental),
    directly or through the macros they call. dbt's own is_incremental macro is
    excluded: it is the check, not a filter."""
    macros = data.get("macros") or {}
    deps = {
        mid: tuple((m.get("depends_on") or {}).get("macros") or ()) for mid, m in macros.items()
    }
    found = {
        mid
        for mid, m in macros.items()
        if m.get("name") != "is_incremental" and filters_on_is_incremental(m.get("macro_sql") or "")
    }
    changed = True
    while changed:
        changed = False
        for mid, ds in deps.items():
            if mid not in found and any(d in found for d in ds):
                found.add(mid)
                changed = True
    return found


def models_from_manifest(data: dict[str, Any]) -> dict[str, Model]:
    models: dict[str, Model] = {}
    filtering_macros = _macros_with_incremental_filter(data)
    for unique_id, node in (data.get("nodes") or {}).items():
        if node.get("resource_type") != "model":
            continue
        config = node.get("config") or {}
        if config.get("enabled") is False:
            continue
        models[unique_id] = Model(
            unique_id=unique_id,
            name=node.get("name") or unique_id.rsplit(".", 1)[-1],
            materialized=config.get("materialized") or "view",
            # dbt < 1.3 used raw_sql / compiled_sql.
            raw_code=node.get("raw_code") or node.get("raw_sql") or "",
            compiled_code=node.get("compiled_code") or node.get("compiled_sql"),
            config=config,
            depends_on=tuple((node.get("depends_on") or {}).get("nodes") or ()),
            path=node.get("original_file_path") or node.get("path") or "",
            checksum=(node.get("checksum") or {}).get("checksum") or "",
            macro_incremental_filter=any(
                m in filtering_macros for m in (node.get("depends_on") or {}).get("macros") or ()
            ),
            relation_name=node.get("relation_name"),
        )
    return models


def object_key(name: str | None) -> str | None:
    """A Snowflake object name in one canonical form, to match dbt's relation_name with
    names Snowflake reports: unquoted parts upper-cased (Snowflake resolves them so),
    quoted parts kept as written."""
    if not name:
        return None
    parts = re.findall(r'"((?:[^"]|"")*)"|([^."]+)', name.strip())
    return ".".join(q.replace('""', '"') if q else u.upper() for q, u in parts) or None


ChangeKind = Literal["added", "removed", "modified"]


@dataclass
class Change:
    kind: ChangeKind
    base: Model | None
    head: Model | None
    sql_changed: bool = False
    config_changes: dict[str, tuple[Any, Any]] = field(default_factory=dict)

    @property
    def unique_id(self) -> str:
        model = self.head or self.base
        assert model is not None
        return model.unique_id

    @property
    def name(self) -> str:
        model = self.head or self.base
        assert model is not None
        return model.name

    @property
    def model(self) -> Model:
        model = self.head or self.base
        assert model is not None
        return model


def _same_identifier(old: object, new: object) -> bool:
    """Whether two Snowflake object names are the same object: unquoted names ignore case
    (`DFLIPPO_WH` and `dflippo_wh`, a public demo project's history, 2026-12-06); a
    quoted name is matched as written."""
    if not isinstance(old, str) or not isinstance(new, str):
        return False
    if old.startswith('"') or new.startswith('"'):
        return old == new
    return old.upper() == new.upper()


def diff_manifests(base: dict[str, Model], head: dict[str, Model]) -> list[Change]:
    """Models added, removed or changed in a cost-relevant way, sorted by unique_id."""
    changes: list[Change] = []
    for uid in sorted(set(base) | set(head)):
        b, h = base.get(uid), head.get(uid)
        if b is None and h is not None:
            changes.append(Change("added", None, h, sql_changed=True))
        elif h is None and b is not None:
            changes.append(Change("removed", b, None))
        else:
            assert b is not None and h is not None
            sql_changed = _sql_fingerprint(b) != _sql_fingerprint(h)
            bc, hc = b.cost_config(), h.cost_config()
            config_changes = {k: (bc[k], hc[k]) for k in COST_CONFIG_KEYS if bc[k] != hc[k]}
            wh = config_changes.get("snowflake_warehouse")
            if wh and _same_identifier(*wh):
                del config_changes["snowflake_warehouse"]
            if sql_changed or config_changes:
                changes.append(Change("modified", b, h, sql_changed, config_changes))
    return changes


_WS = re.compile(r"\s+")
_CONFIG_CALL = re.compile(r"\{\{-?\s*config\s*\(.*?\)\s*-?\}\}", re.S)
_JINJA_COMMENT = re.compile(r"\{#.*?#\}", re.S)
# SQL comments. A '--' or '/*' inside a string literal would also be stripped; that can
# only hide a change to a literal that contains comment markers, which is rare.
_SQL_LINE_COMMENT = re.compile(r"--[^\n]*")
_SQL_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.S)


def _sql_fingerprint(model: Model) -> str:
    """The model's query text with config calls, Jinja comments and whitespace removed.

    Raw code, not compiled code: production and CI compile to different database and
    schema names, so compiled SQL differs for every model. Config changes are compared
    separately (COST_CONFIG_KEYS), so `{{ config(...) }}` must not count as a SQL edit.
    """
    text = _CONFIG_CALL.sub("", model.raw_code)
    text = _JINJA_COMMENT.sub("", text)
    text = _SQL_BLOCK_COMMENT.sub("", text)
    text = _SQL_LINE_COMMENT.sub("", text)
    return _WS.sub(" ", text).strip()
