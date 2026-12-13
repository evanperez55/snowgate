from __future__ import annotations

import pytest

from snowgate.manifest import Change, Model, models_from_manifest
from snowgate.rules import analysis_sql, cartesian_joins, normalize_size, run_rules

from .conftest import DEMO_SIZES


def _model(raw: str = "select 1", compiled: str | None = None, **config) -> Model:
    return Model(
        unique_id="model.p.m",
        name="m",
        materialized=config.pop("materialized", "table"),
        raw_code=raw,
        compiled_code=compiled,
        config={"materialized": "table", **config},
        depends_on=(),
        path="models/m.sql",
        checksum="x",
    )


@pytest.mark.parametrize(
    "sql",
    [
        "select * from a cross join b",
        "select * from a join b",
        "select * from a join b on true",
        "select * from a inner join b on 1 = 1",
        # Not single-row: grouped, a window "aggregate", LIMIT 2, or a plain column.
        "with b as (select k, max(x) m from t group by k) select * from a cross join b",
        "with b as (select max(x) over () m from t) select * from a cross join b",
        "with b as (select x from t limit 2) select * from a cross join b",
        "with b as (select x, max(y) m from t) select * from a cross join b",
        # QUALIFY that keeps one row per partition, or ties (rank), or two rows.
        "with b as (select * from t qualify row_number() over (partition by k order by d) = 1)"
        " select * from a join b",
        "with b as (select * from t qualify rank() over (order by d desc) = 1)"
        " select * from a join b",
        "with b as (select * from t qualify row_number() over (order by d) <= 2)"
        " select * from a join b",
    ],
)
def test_cartesian_detected(sql):
    assert cartesian_joins(sql) == ["b"]


@pytest.mark.parametrize(
    "sql",
    [
        # Seen 42 times in a public production project (cal-itp/data-infra, 2026-12-06):
        # a one-row aggregate CTE attached to every row with CROSS JOIN.
        "with check_start as (select min(valid_from) as first_check_date from h) "
        "select * from idx cross join check_start",
        "select * from a cross join (select max(ts) as m from t)",
        "with b as (select x from t order by x limit 1) select * from a cross join b",
        "with b as (select 1 as one) select * from a join b on true",
        # The latest row of the whole result (get-select/dbt-snowflake-monitoring, 2026-12-06).
        "with b as (select d, bal from t qualify row_number() over (order by d desc) = 1)"
        " select * from a inner join b",
        "with b as (select * from t qualify 1 = row_number() over (order by d))"
        " select * from a join b",
        "with b as (select * from t qualify row_number() over (order by d) <= 1)"
        " select * from a join b",
    ],
)
def test_join_against_a_single_row_is_not_cartesian(sql):
    assert cartesian_joins(sql) == []


@pytest.mark.parametrize(
    "sql",
    [
        "select * from a join b on a.id = b.id",
        "select * from a join b using (id)",
        "select * from a, b where a.id = b.id",
        "select * from t, lateral flatten(input => t.v) f",
        "select * from t, table(flatten(t.v)) f",
        # NATURAL and ASOF joins carry their own condition.
        "select * from a natural join b",
        "select * from a natural inner join b",
        "select * from a asof join b match_condition(a.t >= b.t)",
        "this is not sql at all (((",
    ],
)
def test_cartesian_not_flagged(sql):
    assert cartesian_joins(sql) == []


def test_analysis_sql_flattens_jinja():
    raw = (
        "select * from {{ ref('orders') }} o join {{ source('raw', 'customers') }} c "
        "on o.c = c.id {% if is_incremental() %} where o.ts > (select max(ts) from {{ this }})"
        " {% endif %} {# note #} and {{ var('x') }}"
    )
    sql = analysis_sql(_model(raw))
    assert "orders o" in sql and "raw.customers c" in sql and "__this__" in sql
    assert "{" not in sql


def test_analysis_sql_prefers_compiled():
    assert analysis_sql(_model("select {{ x }}", compiled="select 1")) == "select 1"


def test_analysis_sql_drops_config_so_the_model_parses():
    # A placeholder left where {{ config(...) }} stood made the whole file unparseable:
    # on cal-itp/data-infra only 246 of 628 models could be analyzed (519 after).
    raw = (
        "{{ config(materialized='table', tags=['a', 'b']) }}\n\n"
        "with b as (select * from {{ ref('t') }}) select * from a join b"
    )
    sql = analysis_sql(_model(raw))
    assert "config" not in sql
    assert cartesian_joins(sql) == ["b"]


@pytest.mark.parametrize(
    "raw",
    [
        # dbt's type macros render a type (45 of fivetran/dbt_hubspot's 176 models).
        "select cast(x as {{ dbt.type_numeric() }}) as y from a join b",
        "select x::{{ type_string() }} as y from a join b",
        # A macro alone on its line that writes CTEs (143 of MIT's 874 models), after a
        # CTE, at the top, and before the final SELECT; CRLF line ends as on Windows.
        "with a as (select * from {{ ref('t') }})\n{{ dedupe('a') }}\n\n"
        ", cleaned as (select * from a)\nselect * from cleaned join b",
        "{{ dedupe(source('raw', 'x')) }}\n, cleaned as (select * from x)\n"
        "select * from cleaned join b",
        "with a as (select 1 as k)\r\n{{ dedupe('a') }}\r\nselect * from a join b",
        # A macro that adds its own ", column" to a PARTITION BY (34 of HubSpot's
        # 176 models), also after a column whose name holds Jinja.
        "select row_number() over (partition by id, f {{ by_source() }} order by t)"
        " as r from a join b",
        "select lag(x) over (partition by id, {{ p }}_key {{ by_source() }}) as y from a join b",
        # Column-list macros stacked in one SELECT, with comments between them.
        "select {{ cols('a') }}\n  {{ more() }}\n  -- note\n  {{ fill() }}\nfrom a join b",
    ],
)
def test_analysis_sql_keeps_macro_heavy_models_parseable(raw):
    assert cartesian_joins(analysis_sql(_model(raw))) == ["b"]


@pytest.mark.parametrize(
    "raw",
    [
        # Seen in mitodl/ol-data-platform (2026-12-06): UNNEST written by a macro.
        "select * from e cross join {{ unnest_json_map('e.s', 't', 'k', 'v') }}",
        # A CTE whose whole body is a macro.
        "with approval as ({{ approved_prompt() }}) select * from runs cross join approval",
        # A one-row CTE whose only column is built by a macro (may well be an aggregate).
        "with v as (select {{ md5_hex('x') }} as h from p) select * from r cross join v",
    ],
)
def test_join_against_macro_output_is_not_flagged(raw):
    assert cartesian_joins(analysis_sql(_model(raw))) == []


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("XS", "XSMALL"),
        ("x-small", "XSMALL"),
        ("2X-Large", "XXLARGE"),
        ("4XL", "X4LARGE"),
        ("Medium", "MEDIUM"),
        ("huge", None),
        (None, None),
    ],
)
def test_normalize_size(raw, expected):
    assert normalize_size(raw) == expected


def test_demo_findings(demo_changes):
    findings = run_rules(demo_changes, DEMO_SIZES)
    got = {(f.rule_id, f.model_name, f.severity) for f in findings}
    assert got == {
        ("SG001", "fct_orders", "high"),
        ("SG002", "fct_order_events", "high"),
        # The demo writes CROSS JOIN on purpose: a note, not a warning.
        ("SG003", "customer_region_matrix", "info"),
        ("SG004", "dim_customers", "high"),
        ("SG006", "fct_order_events", "info"),
        ("SG007", "dim_customers", "medium"),
    }
    # Sorted most severe first.
    assert [f.severity for f in findings] == sorted(
        (f.severity for f in findings), key=["high", "medium", "info"].index
    )


def test_removed_incremental_filter_is_high():
    base = _model(
        "select * from s {% if is_incremental() %} where ts > 1 {% endif %}",
        materialized="incremental",
    )
    head = _model("select * from s", materialized="incremental")
    findings = run_rules([Change("modified", base, head, sql_changed=True)])
    sg002 = [f for f in findings if f.rule_id == "SG002"]
    assert len(sg002) == 1 and "removed" in sg002[0].message


def test_preexisting_merge_without_predicates_not_reflagged():
    base = _model(
        "select 1 {% if is_incremental() %}{% endif %}", materialized="incremental", unique_key="id"
    )
    head = _model(
        "select 2 {% if is_incremental() %}{% endif %}", materialized="incremental", unique_key="id"
    )
    findings = run_rules([Change("modified", base, head, sql_changed=True)])
    assert not [f for f in findings if f.rule_id == "SG006"]


INC = "select 1 {% if is_incremental() %} where ts > 1 {% endif %}"


def _sg009(base_config: dict, head_config: dict) -> list:
    base = _model(INC, materialized="incremental", **base_config)
    head = _model(INC, materialized="incremental", **head_config)
    findings = run_rules([Change("modified", base, head, False, {"unique_key": (1, 2)})])
    return [f for f in findings if f.rule_id == "SG009"]


def test_changed_unique_key_on_merge_needs_a_full_refresh():
    # mitodl/ol-data-platform c860e0b3dc: the key changed with a one-time manual
    # --full-refresh that snowgate could not see.
    (f,) = _sg009({"unique_key": "id"}, {"unique_key": ["id", "source"]})
    assert f.severity == "info" and "id -> id, source" in f.message
    assert "--full-refresh" in f.fix


def test_removed_unique_key_on_merge_appends():
    (f,) = _sg009({"unique_key": "id"}, {})
    assert "removed" in f.message


@pytest.mark.parametrize(
    "base_config, head_config",
    [
        ({"unique_key": "id"}, {"unique_key": ["ID"]}),  # same key, other spelling
        ({"unique_key": ["a", "b"]}, {"unique_key": ["b", "a"]}),  # order only
        ({}, {"unique_key": "id"}),  # added: SG006 prices the new merge
        # cal-itp: key dropped with a move to strategies that never read it
        ({"unique_key": "id"}, {"incremental_strategy": "microbatch"}),
        ({"unique_key": "id"}, {"incremental_strategy": "insert_overwrite"}),
        ({"unique_key": "id"}, {"incremental_strategy": "append"}),
    ],
)
def test_unique_key_quiet_cases(base_config, head_config):
    assert _sg009(base_config, head_config) == []


def test_unique_key_on_table_models_is_ignored():
    # mitodl/ol-data-platform dropped unique_key from three tables: tables never read it.
    base = _model("select 1", unique_key="id")
    head = _model("select 1")
    findings = run_rules([Change("modified", base, head, False, {"unique_key": ("id", None)})])
    assert not [f for f in findings if f.rule_id == "SG009"]


def _sg003(sql: str, **config) -> list:
    findings = run_rules([Change("added", None, _model(sql, **config), True)])
    return [f for f in findings if f.rule_id == "SG003"]


@pytest.mark.parametrize(
    "sql, severity",
    [
        # Written as CROSS JOIN: deliberate (every such join in cal-itp and MIT's
        # projects was a date spine, a short list or a one-row value).
        ("select * from a cross join b", "info"),
        ('select * from a cross join "DB"."S"."B" as x', "info"),
        ("select * from a cross join (select region from c) r", "info"),
        # Seen in mitodl/ol-data-platform: LEFT JOIN ... ON TRUE, typed on purpose.
        ("select * from a join b on true", "info"),
        ("select * from a left join b on 1 = 1", "info"),
        # A JOIN that lost its condition: likely a mistake.
        ("select * from a join b", "medium"),
        ("select * from a inner join b", "medium"),
        # ... even against a CTE that is only a macro: what it returns is unknown, and
        # unknown must not excuse a missing ON (seeded mistakes on real models).
        ("with r as ({{ releases() }}) select * from p inner join r", "medium"),
    ],
)
def test_cartesian_severity_tells_deliberate_from_accidental(sql, severity):
    assert [f.severity for f in _sg003(sql)] == [severity]


def test_join_condition_written_by_a_macro_is_not_flagged():
    assert _sg003("select * from a join b {{ join_on('a', 'b', 'id') }}") == []


def test_cartesian_reports_each_kind_once():
    found = {f.severity: f.message for f in _sg003("select * from a cross join b join c")}
    assert set(found) == {"info", "medium"}
    assert "`b`" in found["info"] and "`c`" in found["medium"]


@pytest.mark.parametrize(
    "raw, config, silenced",
    [
        ("-- snowgate:ignore SG003\nselect * from a join b", {}, True),
        ("{# snowgate:ignore sg002, SG003 #} select * from a join b", {}, True),
        ("-- snowgate:ignore\nselect * from a join b", {}, True),
        ("-- snowgate:ignore SG002\nselect * from a join b", {}, False),
        ("select * from a join b", {"meta": {"snowgate_ignore": ["SG003"]}}, True),
        ("select * from a join b", {"meta": {"snowgate_ignore": "all"}}, True),
        ("select * from a join b", {"meta": {"snowgate_ignore": ["sg001"]}}, False),
    ],
)
def test_ignore_directives(raw, config, silenced):
    assert (_sg003(raw, **config) == []) == silenced


def test_existing_cartesian_not_reflagged():
    sql = "select * from a cross join b"
    findings = run_rules([Change("modified", _model(sql), _model(sql + " where 1=1"), True)])
    assert not [f for f in findings if f.rule_id == "SG003"]


def _full_refresh_findings(base: Model, head: Model) -> list[str]:
    change = Change("modified", base, head, False, {"full_refresh": (None, True)})
    return [f.rule_id for f in run_rules([change]) if f.rule_id == "SG005"]


def test_full_refresh_flag():
    inc = {"materialized": "incremental", "unique_key": None}
    assert _full_refresh_findings(_model(**inc), _model(full_refresh=True, **inc)) == ["SG005"]


def test_full_refresh_on_a_table_is_not_flagged():
    # A table rebuilds on every run anyway: full_refresh changes nothing it costs.
    assert _full_refresh_findings(_model(), _model(full_refresh=True)) == []


def test_full_refresh_flagged_when_a_table_turns_incremental():
    base = _model(full_refresh=True)
    head = _model(full_refresh=True, materialized="incremental")
    assert _full_refresh_findings(base, head) == ["SG005"]


@pytest.mark.parametrize(
    ("old", "new", "severity"),
    [
        ("incremental", "table", "high"),
        ("table", "view", "medium"),
        ("incremental", "view", "medium"),
        ("table", "ephemeral", "medium"),
        ("incremental", "ephemeral", "medium"),
        ("view", "table", "info"),
        ("view", "incremental", "info"),
        # Missed until 2026-12-06: a HubSpot commit (428e9c37aa) made an ephemeral model
        # a table, adding a build on every run, and drew no finding.
        ("ephemeral", "table", "info"),
        ("ephemeral", "incremental", "info"),
        ("table", "incremental", "info"),
        ("view", "ephemeral", None),
        ("ephemeral", "view", None),
    ],
)
def test_materialization_changes(old, new, severity):
    change = Change(
        "modified",
        _model(materialized=old),
        _model(materialized=new),
        False,
        {"materialized": (old, new)},
    )
    found = [f.severity for f in run_rules([change]) if f.rule_id == "SG001"]
    assert found == ([severity] if severity else [])


def test_unknown_warehouse_size_asks_for_mapping():
    change = Change(
        "modified",
        _model(snowflake_warehouse="A"),
        _model(snowflake_warehouse="B"),
        False,
        {"snowflake_warehouse": ("A", "B")},
    )
    (finding,) = run_rules([change])
    assert finding.rule_id == "SG004" and "--warehouse-size" in finding.fix


def test_warehouse_downsize_is_info():
    change = Change(
        "modified",
        _model(snowflake_warehouse="BIG"),
        _model(snowflake_warehouse="SM"),
        False,
        {"snowflake_warehouse": ("BIG", "SM")},
    )
    (finding,) = run_rules([change], {"BIG": "LARGE", "SM": "SMALL"})
    assert finding.severity == "info"


# --- SG002 on real-world project shapes ------------------------------------------------
# Replaying a public production dbt project (cal-itp/data-infra, 2026-12-06) flagged 61
# incremental models; 60 were false alarms: 47 used the microbatch strategy and 12 wrapped
# is_incremental() in a project macro. Only a model with no filter at all is a finding.


def _sg002(model: Model) -> list:
    return [f for f in run_rules([Change("added", None, model)]) if f.rule_id == "SG002"]


def test_microbatch_needs_no_is_incremental_filter():
    m = _model("select * from s", materialized="incremental", incremental_strategy="microbatch")
    assert _sg002(m) == []


@pytest.mark.parametrize(
    "raw, filtered",
    [
        ("select * from s {% if is_incremental() %} where ts > 1 {% endif %}", True),
        (
            "select * from s {%- if is_incremental() and var('x') -%} where ts > 1 {%- endif %}",
            True,
        ),
        ("select * from s {{ 'where ts > 1' if is_incremental() }}", True),
        # The filter in the else branch of `if not is_incremental()`.
        (
            "select * from s {% if not is_incremental() %} where ts > 0 "
            "{% else %} where ts > (select max(ts) from {{ this }}) {% endif %}",
            True,
        ),
        # A watermark set under is_incremental(), then a guarded predicate
        # (mitodl/ol-data-platform's posthog staging model).
        (
            "{% set floor = none %}{% if is_incremental() %}{% set floor = run_query('x') %}"
            "{% endif %} select * from s where 1 = 1 "
            "{% if floor is not none %} and loaded >= '{{ floor }}' {% endif %}",
            True,
        ),
        # Seeded mistakes on real models that used to pass as filtered: a schema check
        # that only sets variables, a column added when a variable is set, a lookback
        # variable that is never used in a filter, and a comment.
        (
            "{%- if is_incremental() and this is string -%}{%- set has_col = true -%}"
            "{%- elif is_incremental() -%}{%- set cols = adapter.get_columns_in_relation(this) -%}"
            "{%- endif -%} select a {% if has_col %}, b{% endif %} from s",
            False,
        ),
        ("{% set lookback = 3 if is_incremental() %} select * from s", False),
        ("select * from s {# is_incremental() filter removed #}", False),
        ("select * from s {% if is_incremental() %} -- todo {% endif %}", False),
        # Hooks in config() are separate statements: a stream dropped on full refresh, or
        # rows deleted before an append that rereads everything (a Snowflake demo project).
        (
            '{{ config(pre_hook="{% if not is_incremental() %} drop stream x {% endif %}") }}'
            " select * from s",
            False,
        ),
        (
            '{{ config(pre_hook="{% if is_incremental() %} delete from {{ this }} where d = 1'
            ' {% endif %}") }} select * from s',
            False,
        ),
        # A hook's own {{ macro() }} must not end config() early and hide the real filter.
        (
            '{{ config(post_hook="{{ log_it() }}") }} select * from s'
            " {% if is_incremental() %} where ts > 1 {% endif %}",
            True,
        ),
        # SQL captured into a variable and run as its own query renders nothing...
        (
            "{% if is_incremental() %}{% set q %}select max(id) from {{ this }}{% endset %}"
            "{% set hw = run_query(q) %}{% endif %} select * from s",
            False,
        ),
        # ...unless the captured clause is written into the query later.
        (
            "{% if is_incremental() %}{% set clause %} where ts > 1 {% endset %}{% endif %}"
            " select * from s {{ clause }}",
            True,
        ),
        # The existing-rows side of a change comparison: the source is still read in full.
        (
            "with old as ({% if is_incremental() %} select id, hash from {{ this }}"
            " {% else %} select null as id, null as hash limit 0 {% endif %})"
            " select s.* from s left join old using (id) where old.id is null",
            False,
        ),
        # A watermark from the model's own table narrows the run (fivetran/dbt_hubspot's
        # calendar spines start at max(date_day)).
        (
            "{% set q %}{% if is_incremental() %} select max(d) from {{ this }}"
            " {% else %} select min(d) from s {% endif %}{% endset %}"
            "{% set first = run_query(q) %} select * from spine('{{ first }}')",
            True,
        ),
    ],
)
def test_incremental_filter_must_write_sql(raw, filtered):
    model = _model(raw, materialized="incremental")
    assert (_sg002(model) == []) == filtered


@pytest.mark.parametrize(
    "raw, flagged",
    [
        # dbt_artifacts' result tables: no table read, filled by an on-run-end hook.
        (
            "with dummy_cte as (select 1 as foo) select cast(null as varchar) as id"
            " from dummy_cte where 1 = 0",
            False,
        ),
        ("select * from (values (1, 'a')) as v (id, name)", False),
        # SQL a macro writes may read anything.
        ("{% set src %}select * from s{% endset %}{{ get_scd_sql(src) }}", True),
        # A table function reads something.
        ("select * from table(information_schema.query_history_by_user())", True),
        ("with a as (select * from raw.db.t) select * from a", True),
        # A stream, or a CHANGES clause, returns only rows changed since the last read.
        ("select * from {{ ref('orders_stream') }} where metadata$action = 'INSERT'", False),
        ("select * from s changes(information => default) at(offset => -60)", False),
        # Columns named like a stream's are not a stream read.
        ("select 'INSERT' as \"METADATA$ACTION\", * from s", True),
    ],
)
def test_incremental_without_filter_but_nothing_to_filter(raw, flagged):
    model = _model(raw, materialized="incremental")
    assert (len(_sg002(model)) == 1) == flagged


def _manifest(model_macros, macros):
    """A minimal manifest: one incremental model calling `model_macros`."""
    return {
        "nodes": {
            "model.p.m": {
                "resource_type": "model",
                "name": "m",
                "config": {"materialized": "incremental"},
                "raw_code": "select * from s where d between {{ lo() }} and {{ hi() }}",
                "depends_on": {"nodes": [], "macros": list(model_macros)},
            }
        },
        "macros": {
            mid: {"name": mid.rsplit(".", 1)[-1], "macro_sql": sql, "depends_on": {"macros": deps}}
            for mid, (sql, deps) in macros.items()
        },
    }


def _model_from(manifest) -> Model:
    return models_from_manifest(manifest)["model.p.m"]


def test_filter_inside_a_project_macro_counts():
    m = _model_from(
        _manifest(
            ["macro.p.lo"],
            {
                "macro.p.lo": (
                    "{% macro lo() %}{% if is_incremental() %}x{% endif %}{% endmacro %}",
                    ["macro.dbt.is_incremental"],
                )
            },
        )
    )
    assert m.macro_incremental_filter and _sg002(m) == []


def test_filter_two_macros_deep_counts():
    m = _model_from(
        _manifest(
            ["macro.p.outer"],
            {
                "macro.p.outer": (
                    "{% macro outer() %}{{ inner() }}{% endmacro %}",
                    ["macro.p.inner"],
                ),
                "macro.p.inner": (
                    "{% macro inner() %}{{ 'x' if is_incremental() }}{% endmacro %}",
                    [],
                ),
            },
        )
    )
    assert m.macro_incremental_filter and _sg002(m) == []


def test_unrelated_macros_do_not_hide_a_missing_filter():
    m = _model_from(
        _manifest(
            ["macro.dbt_utils.generate_surrogate_key"],
            {
                "macro.dbt_utils.generate_surrogate_key": (
                    "{% macro generate_surrogate_key() %}md5(x){% endmacro %}",
                    [],
                )
            },
        )
    )
    assert not m.macro_incremental_filter and len(_sg002(m)) == 1


def test_macro_that_only_checks_the_schema_is_not_a_filter():
    m = _model_from(
        _manifest(
            ["macro.p.lo"],
            {
                "macro.p.lo": (
                    "{% macro lo() %}{% if is_incremental() %}"
                    "{% set c = adapter.get_columns_in_relation(this) %}{% endif %}"
                    "{{ return(c) }}{% endmacro %}",
                    ["macro.dbt.is_incremental"],
                )
            },
        )
    )
    assert not m.macro_incremental_filter and len(_sg002(m)) == 1


def test_calling_dbt_is_incremental_alone_is_not_a_macro_filter():
    # A direct is_incremental() call shows up in raw_code; the dependency on dbt's own
    # macro must not count by itself.
    m = _model_from(
        _manifest(
            ["macro.dbt.is_incremental"],
            {"macro.dbt.is_incremental": ("{% macro is_incremental() %}...{% endmacro %}", [])},
        )
    )
    assert not m.macro_incremental_filter


def _dt(**config) -> Model:
    return _model(materialized="dynamic_table", snowflake_warehouse="DT_WH", **config)


def _sg010(base, head, **changed):
    kind = "added" if base is None else "modified"
    return [
        f for f in run_rules([Change(kind, base, head, False, changed)]) if f.rule_id == "SG010"
    ]


def test_dynamic_table_rule():
    # dbt-tpcdi turned all 44 models into dynamic tables (2026-12-06).
    (f,) = _sg010(_model(), _dt(target_lag="20 minutes"), materialized=("table", "dynamic_table"))
    assert f.severity == "medium" and "target_lag 20 minutes" in f.message and "DT_WH" in f.message
    (f,) = _sg010(None, _dt(target_lag="downstream", refresh_mode="full"))
    assert f.severity == "info" and "needs fresh data" in f.message and "FULL" in f.message
    # Lag shortened: up to 6x the refreshes. Lengthened: nothing to say.
    (f,) = _sg010(
        _dt(target_lag="1 hour"), _dt(target_lag="10 minutes"), target_lag=("1 hour", "10 minutes")
    )
    assert f.severity == "medium" and "up to 6x" in f.message
    assert _sg010(_dt(target_lag="10 minutes"), _dt(target_lag="1 hour"), target_lag=(1, 2)) == []
    (f,) = _sg010(
        _dt(target_lag="DOWNSTREAM"), _dt(target_lag="5 minutes"), target_lag=("d", "5 minutes")
    )
    assert "downstream -> 5 minutes" in f.message
    (f,) = _sg010(_dt(), _dt(refresh_mode="FULL"), refresh_mode=(None, "FULL"))
    assert "AUTO -> FULL" in f.message
    assert _sg010(_dt(refresh_mode="FULL"), _dt(), refresh_mode=("FULL", None)) == []
    # Not a dynamic table: SG010 says nothing.
    assert _sg010(_dt(), _model(), materialized=("dynamic_table", "table")) == []
