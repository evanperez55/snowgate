"""The GitHub Action and the example workflows, checked as text (no YAML dependency)."""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ACTION = (ROOT / "action.yml").read_text(encoding="utf-8")
WORKFLOWS = [
    ROOT / "examples" / "workflows" / "snowgate.yml",
    ROOT / ".github" / "workflows" / "ci.yml",
    ROOT / "examples" / "workflows" / "snowgate-no-credentials.yml",
]


def _inputs() -> list[str]:
    block = ACTION.split("\ninputs:\n", 1)[1].split("\noutputs:\n", 1)[0]
    return re.findall(r"^  ([a-z][a-z-]*):$", block, flags=re.MULTILINE)


def test_every_action_input_reaches_a_step():
    inputs = _inputs()
    assert "base-manifest" in inputs and "ci-run-results" in inputs
    unused = [name for name in inputs if f"inputs.{name}" not in ACTION]
    assert not unused, f"declared but never read: {unused}"


def _with_keys(text: str) -> list[list[str]]:
    """The keys of the `with:` block of each step that uses the action."""
    lines = text.splitlines()
    blocks = []
    for i, line in enumerate(lines):
        if not re.search(r"uses: (\./|evanperez55/snowgate@)", line):
            continue
        start = next(j for j in range(i + 1, len(lines)) if lines[j].strip() == "with:")
        indent = len(lines[start]) - len(lines[start].lstrip()) + 2
        keys = []
        for inner in lines[start + 1 :]:
            if inner.strip() and len(inner) - len(inner.lstrip()) < indent:
                break
            match = re.match(rf"^ {{{indent}}}([a-z][a-z-]*):", inner)
            if match:
                keys.append(match.group(1))
        blocks.append(keys)
    return blocks


def test_workflows_only_pass_inputs_the_action_declares():
    inputs = set(_inputs())
    for path in WORKFLOWS:
        blocks = _with_keys(path.read_text(encoding="utf-8"))
        assert blocks and all(blocks), path.name
        for keys in blocks:
            assert set(keys) <= inputs, f"{path.name}: {sorted(set(keys) - inputs)}"
    assert "ci-run-results" in _with_keys(WORKFLOWS[1].read_text(encoding="utf-8"))[0]


def test_verify_workflow_reads_the_artifact_the_other_one_saves():
    main = (ROOT / "examples" / "workflows" / "snowgate.yml").read_text(encoding="utf-8")
    verify = (ROOT / "examples" / "workflows" / "snowgate-verify.yml").read_text(encoding="utf-8")
    assert "name: snowgate-forecast" in main
    assert "-n snowgate-forecast" in verify and "snowgate-forecast.json" in verify
    # action.yml names the file the artifact holds.
    assert 'forecast="${RUNNER_TEMP}/snowgate-forecast.json"' in ACTION
    assert "<!-- snowgate:verify -->" in verify  # posts once per pull request
