"""Guards: published numbers must match what the CLI actually prints.

Regenerate with: uv run python scripts/render_demo.py
"""

from __future__ import annotations

import html
import importlib.util
import re
import shlex
from pathlib import Path

from snowgate import cli

ROOT = Path(__file__).resolve().parents[1]

_spec = importlib.util.spec_from_file_location("render_demo", ROOT / "scripts" / "render_demo.py")
render_demo = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(render_demo)


def _fresh(tmp_path, args) -> str:
    out = tmp_path / "out.md"
    cli.main([*args, "--output", str(out)])
    return out.read_text(encoding="utf-8")


def test_demo_comment_is_current(tmp_path):
    committed = (ROOT / "docs" / "demo-comment.md").read_text(encoding="utf-8")
    assert committed == _fresh(tmp_path, render_demo.CHECK_ARGS), (
        "docs/demo-comment.md is stale: run scripts/render_demo.py"
    )


def test_demo_audit_is_current(tmp_path):
    committed = (ROOT / "docs" / "demo-audit.md").read_text(encoding="utf-8")
    assert committed == _fresh(tmp_path, render_demo.AUDIT_ARGS), (
        "docs/demo-audit.md is stale: run scripts/render_demo.py"
    )


def test_readme_quotes_current_numbers(tmp_path):
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    fresh = _fresh(tmp_path, render_demo.CHECK_ARGS)
    assert "> " + fresh.splitlines()[1] in readme, "README headline is stale"
    for line in fresh.splitlines():
        if not line.startswith("| `"):
            continue
        cells = line.split(" | ")
        model, amount = cells[0], cells[2].split("<br>")[0]
        if model in readme:
            assert amount in readme, f"README shows a stale amount for {model}"


def test_readme_rows_match_the_demo_word_for_word(tmp_path):
    # The amount check above missed a changed basis (2026-12-06). The README writes the
    # range in parentheses instead of the comment's <br><sub>; everything else is equal.
    readme = (ROOT / "README.md").read_text(encoding="utf-8").splitlines()
    fresh = _fresh(tmp_path, render_demo.CHECK_ARGS).splitlines()
    rows = {line.split(" | ")[0]: line for line in fresh if line.startswith("| `")}
    quoted = [line[2:] for line in readme if line.startswith("> | `")]
    assert quoted, "README no longer quotes the demo comment"
    for line in quoted:
        model = line.split(" | ")[0]
        want = rows[model].replace("<br><sub>", " (").replace("</sub>", ")")
        assert line == want, f"README row for {model} differs from docs/demo-comment.md"


def test_site_quotes_current_numbers(tmp_path):
    site = (ROOT / "site" / "index.html").read_text(encoding="utf-8")
    fresh = _fresh(tmp_path, render_demo.CHECK_ARGS)
    headline = fresh.splitlines()[1]  # "## ❄️ snowgate: +$X/month (range +$L to +$H)"
    total = headline.split(": ", 1)[1].split(" (")[0]
    low, high = headline.split("range ")[1].rstrip(")").split(" to ")
    for text in (total, low, high):
        assert text in site, f"site/index.html is missing current figure {text}"
    for line in fresh.splitlines():
        if line.startswith("| `"):
            cells = line.split(" | ")
            model = cells[0].strip("| `")
            amount = cells[2].split("<br>")[0].strip("*").replace("$", "").replace(",", "")
            assert f"'{model}'" in site, f"site table is missing {model}"
            assert f", {int(amount)}, " in site, f"site shows a stale amount for {model}"
    audit = _fresh(tmp_path, render_demo.AUDIT_ARGS)
    for figure in ("$86/mo", "$432/mo", "$504/mo"):
        assert figure.replace("/mo", "/month") in audit or figure.replace("/mo", "") in audit
        assert figure in site


def test_site_findings_match_the_demo(tmp_path):
    # The page quoted SG003 as a medium finding after the demo had made it a note.
    site = (ROOT / "site" / "index.html").read_text(encoding="utf-8")
    fresh = _fresh(tmp_path, render_demo.CHECK_ARGS)
    icon = {"h": "🔴", "m": "🟠"}
    quoted = re.findall(r"\['([hm])', '(SG\d{3})', '(\w+)',", site)
    assert quoted, "no findings found in site/index.html"
    for sev, rule, model in quoted:
        assert f"| {icon[sev]} | {rule} | `{model}` |" in fresh, f"site quotes {rule} {model}"


def test_site_text_never_uses_the_dark_background_colour():
    # --glacier is #0c3a50 in dark mode: as a text colour it vanished on the dark page
    # (the rule IDs, 2026-12-06). Text needs its own light-dark() pair.
    for path in (ROOT / "site").rglob("*"):
        if path.suffix in {".html", ".css"}:
            site = path.read_text(encoding="utf-8")
            assert not re.search(r"(?<![\w-])color:\s*var\(--glacier\)", site), path


def test_validation_setup_avoids_current_user_identifier():
    # identifier(current_user()) resolves to the uppercase name and fails for the
    # lowercase login names trial sign-ups create (seen on the first real account).
    sql = (ROOT / "examples" / "validation" / "setup.sql").read_text(encoding="utf-8").lower()
    assert "identifier($" not in sql and "current_user()" not in sql
    assert "run all" in sql


def test_readme_links_are_absolute():
    # The README is also the PyPI page, where relative links are dead.
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    relative = re.findall(r"\]\((?!https?://|#)([^)]+)\)", readme)
    assert relative == []


def test_license_file_present():
    assert "Apache License" in (ROOT / "LICENSE").read_text(encoding="utf-8")


def test_every_rule_is_documented_on_readme_and_site():
    # A new rule must reach the README table, the site's rule list and their counts.
    source = (ROOT / "src" / "snowgate" / "rules.py").read_text(encoding="utf-8")
    rules = sorted(set(re.findall(r'"(SG\d{3})"', source)))
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    site = (ROOT / "site" / "index.html").read_text(encoding="utf-8")
    words = {8: "eight", 9: "nine", 10: "ten", 11: "eleven", 12: "twelve"}
    for rule in rules:
        assert f"| {rule} |" in readme, f"{rule} missing from the README rules table"
        assert f"['{rule}'," in site, f"{rule} missing from the site rule list"
    count = words[len(rules)]
    assert f"Plus {count} static rules" in readme
    assert f"All {count} rules" in site
    assert f"{count.capitalize()} mistakes it catches" in site


def test_readme_commands_keep_their_line_breaks():
    # A script edit once ate a `\` line continuation, gluing two lines of a command
    # together with a run of spaces. Commands in code blocks must not contain one.
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    blocks = re.findall(r"```(?:bash|sh)\n(.*?)```", readme, re.S)
    assert blocks
    for block in blocks:
        for line in block.splitlines():
            assert "   --" not in line.strip(), f"glued command line: {line!r}"


def test_paragraphs_after_lists_start_on_their_own():
    # Markdown folds a line that directly follows a list item into that item. The
    # README's second accuracy heading once rendered as the tail of the bullet above it.
    item = re.compile(r"^\s*([-*+]|\d+[.)])\s")
    for path in (ROOT / "README.md", ROOT / "CHANGELOG.md", *sorted((ROOT / "docs").glob("*.md"))):
        in_list = fenced = False
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if line.lstrip().startswith("```"):
                fenced = not fenced
            if fenced or not line.strip():
                in_list = False
            elif item.match(line):
                in_list = True
            elif in_list:
                assert line.startswith(" "), (
                    f"{path.name}:{number} needs a blank line above it, or Markdown "
                    f"renders it inside the list item before it: {line[:60]!r}"
                )


def _documented_commands() -> list[tuple[str, str]]:
    """(file, command line) for every snowgate command line shown to users: inside code
    fences in the Markdown documents, any line that starts with the command in the
    example workflows, or a shell block in a blog article. Exclude inline prose."""
    files = [
        ROOT / "README.md",
        ROOT / "docs" / "snowflake-setup.md",
        *sorted((ROOT / "examples" / "workflows").glob("*.yml")),
        *sorted((ROOT / "site" / "blog").glob("*/index.html")),
    ]
    start = re.compile(
        r"(?:\$ |if |uv run )?(snowgate (?:check|history|sql|audit|verify|doctor)\b.*)"
    )
    found = []
    for path in files:
        fenced = False
        text = path.read_text(encoding="utf-8")
        if path.suffix == ".html":
            blocks = re.findall(r'<code class="language-bash">(.*?)</code>', text, re.S)
            text = html.unescape("\n".join(blocks))
        for line in text.replace("\\\n", " ").splitlines():
            stripped = line.strip()
            if stripped.startswith("```"):
                fenced = not fenced
            elif (fenced or path.suffix != ".md") and (m := start.match(stripped)):
                found.append((path.relative_to(ROOT).as_posix(), m.group(1)))
    return found


def test_every_documented_command_line_is_accepted_by_the_cli():
    from snowgate.cli import build_parser

    commands = _documented_commands()
    assert len(commands) >= 14  # the extraction still finds them
    assert any(name.startswith("site/blog/") for name, _ in commands)
    assert {c.split()[1] for _, c in commands} >= {
        "check",
        "history",
        "sql",
        "audit",
        "verify",
        "doctor",
    }
    parser = build_parser()
    rejected = []
    for name, command in commands:
        command = re.split(r"\s+#\s", command)[0]  # trailing comment
        command = re.split(r"\s*(?:>|\|\||&&|\||;)\s*", command)[0]  # redirect, pipe, chain
        command = re.sub(r'"?\$\{?DAYS\}?"?', "7", command)  # a number at run time
        try:
            parser.parse_args(shlex.split(command)[1:])
        except SystemExit:
            rejected.append(f"{name}: {command}")
    assert rejected == []
