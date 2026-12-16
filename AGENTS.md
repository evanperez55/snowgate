# snowgate: agent instructions

Snowflake cost forecast for dbt pull requests: open-source CLI + GitHub Action.

## Rules
- Every number shown to a user must come from measured history or EXPLAIN, with its basis
  stated. When evidence is missing, report "not sized": never invent a cost.
- Claims about accuracy only from a measurement on a real Snowflake account, linked to
  its results file in `docs/`.
- `docs/demo-comment.md` and the README sample are generated output; `tests/test_docs.py`
  fails if they drift. Regenerate, don't hand-edit.
- Exit codes are a contract: 0 pass, 1 gate failed, 2 usage, 3 snowgate error.
- No telemetry without an explicit opt-in.
- The maintainer publishes releases (version tags, PyPI and the moving `v0` tag)
  or explicitly authorizes a delegate for a specific release.

## Commands
- Tests + lint: `uv run pytest -q`, `uv run ruff check src tests scripts`,
  `uv run ruff format src tests scripts`
- Rebuild demo manifests (real dbt): `uv run --group demo python scripts/build_demo.py`
- Demo report: see the command in `tests/test_docs.py`.
- Validation on a real account: `docs/VALIDATION.md`.

## Layout
- `src/snowgate/`: manifest (diff), rules (SG001-SG010), history (ACCOUNT_USAGE),
  explain (EXPLAIN bytes), estimate (ranges), report (Markdown/JSON + gate), github
  (sticky comment), audit, verify, cli.
- `action.yml`: composite GitHub Action. `.github/workflows/ci.yml` self-tests it;
  `release.yml` publishes to PyPI on a version tag.
- `examples/shop` + `examples/shop-pr`: demo dbt project and the "expensive PR" overlay.
  `examples/validation`, `examples/benchmark`: real-account validation suites.
- `site/`: landing page.
