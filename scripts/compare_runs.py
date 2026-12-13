"""Compare two or more estimators' forecasts against the same billed results.

Each run is a checkout (or copy) of snowgate that ran `validate.py predict` on the same
measurement, for example the code before and after an estimator change:

    uv run python scripts/compare_runs.py --suite benchmark --scale 100 \\
        --run before=../snowgate-old --run after=.

It refuses unless every run measured the same base and PR windows, and every run's
predictions were recorded before the results were read (the time `report` built the PR
history). A run whose predictions were re-made after a report (`predict --in-sample`)
is labeled in-sample. Run `validate.py report` in at least one run first: it writes the
PR history this compares against.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import validate  # noqa: E402  (scripts/ is not a package)

from snowgate.history import History, load_history  # noqa: E402


class Run:
    def __init__(self, name: str, root: Path, suite: str, scale: int, label: str | None):
        self.name, self.root = name, root
        suffix = ("" if scale == 1 else f"-x{scale}") + (f"-{label}" if label else "")
        project = root / "examples" / suite
        self.state_path = project / f"state{suffix}.json"
        self.work = project / f"work{suffix}"
        if not self.state_path.exists():
            raise SystemExit(f"{name}: no {self.state_path}")
        self.state = json.loads(self.state_path.read_text(encoding="utf-8"))

    def windows(self) -> tuple:
        s = self.state
        return (
            tuple(sorted(s.get("base", {}).items())),
            tuple(sorted(s.get("pr", {}).items())),
        )

    def prediction(self, name: str) -> dict:
        return json.loads((self.work / f"prediction-{name}.json").read_text(encoding="utf-8"))


def check(runs: list[Run], credits: str) -> tuple[History, Path]:
    """The shared PR history, once every run passed the checks."""
    first = runs[0]
    if "base" not in first.state or "pr" not in first.state:
        raise SystemExit(f"{first.name}: the measurement has no base or PR window")
    for run in runs[1:]:
        if run.windows() != first.windows():
            raise SystemExit(
                f"{run.name} measured different windows from {first.name}: "
                "compare runs of the same measurement only"
            )
    tag = validate.tag(credits)
    actual_paths = [r.work / f"history-pr{tag}.json" for r in runs]
    found = [p for p in actual_paths if p.exists()]
    if not found:
        raise SystemExit(f"No history-pr{tag}.json in any run: run validate.py report first")
    actual_path = found[0]
    actual = load_history(actual_path)
    # The earliest time anyone could have read the results: a PR history being built, or
    # a report (timestamps share one sortable format, validate.now()).
    seen = [load_history(p).generated_at for p in found]
    seen += [r.state.get("reported_at") for r in runs]
    read_at = min((t for t in seen if t), default=None)
    for run in runs:
        predicted = run.state.get("predicted_at", {}).get(credits)
        if predicted is None:
            raise SystemExit(f"{run.name}: no {credits} predictions recorded")
        if read_at and predicted > read_at and "in_sample_at" not in run.state:
            raise SystemExit(
                f"{run.name}: predictions made {predicted}, after the results were read "
                f"({read_at}). Re-run predict with --in-sample to compare it labeled."
            )
    return actual, actual_path


def table(runs: list[Run], variant: str, credits: str, actual: History) -> list[str]:
    name = f"{variant}{validate.tag(credits)}"
    preds = {r.name: r.prediction(name) for r in runs}
    bases = {r.name: load_history(r.work / f"history-base-{name}.json") for r in runs}
    header = "| Model | Change | Actual credits/run |"
    rule = "|---|---|---|"
    for r in runs:
        header += f" {r.name}: predicted (range) | {r.name}: actual / predicted |"
        rule += "---|---|"
    lines = [header, rule]
    inside: dict[str, list[bool]] = {r.name: [] for r in runs}
    order = [e["unique_id"] for e in preds[runs[0].name]["estimates"]]
    for r in runs[1:]:
        order += [e["unique_id"] for e in preds[r.name]["estimates"] if e["unique_id"] not in order]
    for uid in order:
        a = actual.get(uid)
        cells, change, model, actual_cell = [], "", uid.rsplit(".", 1)[-1], "n/a"
        for r in runs:
            est = next((e for e in preds[r.name]["estimates"] if e["unique_id"] == uid), None)
            if est is None:
                cells += ["not estimated", ""]
                continue
            change = change or est["summary"]
            b = bases[r.name].get(uid)
            s = validate.score(
                est,
                b.credits_per_run if b else None,
                a.credits_per_run if a else None,
                bases[r.name].median_runs_per_day(),
            )
            if s["actual"] is not None:
                actual_cell = f"{s['actual']:.5f}"
            p = s["pred"]
            cells.append(
                f"{p['point']:.5f} ({p['low']:.5f} to {p['high']:.5f})" if p else "not sized"
            )
            if s["inside"] is None:
                cells.append("")
            else:
                inside[r.name].append(s["inside"])
                ratio = "" if s["ratio"] is None else f"{s['ratio']:.2f}x"
                cells.append(f"{ratio} {'in range' if s['inside'] else '**missed**'}".strip())
        lines.append(f"| `{model}` | {change} | {actual_cell} | " + " | ".join(cells) + " |")
    lines.append("")
    for r in runs:
        hits = inside[r.name]
        lines.append(f"- {r.name}: {sum(hits)} of {len(hits)} scored forecasts in range.")
    return lines


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--suite", choices=("validation", "benchmark"), default="benchmark")
    parser.add_argument("--scale", type=int, default=1)
    parser.add_argument("--label")
    parser.add_argument("--credits", choices=("billed", "proxy"), default="billed")
    parser.add_argument(
        "--run",
        action="append",
        required=True,
        metavar="NAME=PATH",
        help="a checkout that ran predict on this measurement (two or more)",
    )
    parser.add_argument("--output", help="also write the Markdown here")
    args = parser.parse_args()
    runs = []
    for spec in args.run:
        name, sep, path = spec.partition("=")
        if not sep or not name or not path:
            raise SystemExit(f"--run takes NAME=PATH, got {spec!r}")
        runs.append(Run(name, Path(path).resolve(), args.suite, args.scale, args.label))
    if len(runs) < 2:
        raise SystemExit("give two or more --run")
    actual, actual_path = check(runs, args.credits)

    state = runs[0].state
    lines = [
        f"# Forecasts compared: {', '.join(r.name for r in runs)}",
        "",
        f"{args.suite} suite, {15 * args.scale}M rows. Same measurement for every run: base "
        f"window {state['base']['since']} to {state['base']['until']}, PR window "
        f"{state['pr']['since']} to {state['pr']['until']} ({state['pr']['runs']} runs).",
        f"Actual credits per run: {actual_path.name} ({args.credits}), built "
        f"{actual.generated_at}.",
        "",
    ]
    for r in runs:
        when = r.state["predicted_at"][args.credits]
        note = " **in-sample** (re-made after the results)" if "in_sample_at" in r.state else ""
        lines.append(f"- {r.name} (`{r.root.name}`): predicted {when}{note}.")
    for variant in validate.VARIANTS:
        title = {
            "window": "History = measured base runs only",
            "with-full-build": "History also includes the first (full) build",
        }[variant]
        lines += ["", f"## {title}", "", *table(runs, variant, args.credits, actual)]
    text = "\n".join(lines) + "\n"
    if args.output:
        Path(args.output).write_text(text, encoding="utf-8", newline="")
    print(text)


if __name__ == "__main__":
    main()
