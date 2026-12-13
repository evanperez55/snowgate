# Contributing

Issues and pull requests are welcome. The most useful issues are forecasts that missed
(the output of `snowgate verify` helps) and rules that fired on a healthy change.

## Setup

```bash
uv sync
uv run pytest -q
uv run ruff check src tests scripts
uv run ruff format src tests scripts
```

## Ground rules

- **Every number needs a basis.** A cost shown to a user comes from measured history or
  `EXPLAIN`, with the reason in the report. When the evidence is missing, the change is
  "not sized"; never invent a cost.
- **Exit codes are a contract**: 0 pass, 1 gate failed, 2 usage error, 3 snowgate error.
  A crash must never exit 1.
- **Rules stay quiet on healthy projects.** A new or changed rule comes with tests for
  the cases it must not flag, and a note in `docs/rule-testing.md` on how it behaved on
  real projects.
- **Generated docs are not edited by hand.** `docs/demo-comment.md` and
  `docs/demo-audit.md` come from `uv run python scripts/render_demo.py`; the README and
  site quote them, and `tests/test_docs.py` fails when they drift.
- No telemetry.
