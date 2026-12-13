"""Replay a dbt project's git history through `snowgate check`.

What would snowgate have said on each recent change to a real project? Used to measure
false alarms. For each of the last N first-parent commits that touched the project's
models, macros or dbt_project.yml, it parses the commit and its parent with dbt and runs
`snowgate check` on the pair (rules only: no history, no Snowflake).

The repository is checked out commit by commit (detached HEAD), so use a scratch clone.

    python scripts/replay_history.py --repo ../some-clone --project-dir warehouse \
        --dbt path/to/venv/bin/dbt --commits 40 --out replay-out
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Any


def git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True
    ).stdout.strip()


def first_parent(repo: Path, sha: str) -> str | None:
    """The commit's first parent, or None for a root commit (nothing to compare with)."""
    parents = git(repo, "rev-list", "--parents", "-n1", sha).split()[1:]
    return parents[0] if parents else None


def deps_fingerprint(project: Path) -> str:
    h = hashlib.sha256()
    for name in ("packages.yml", "package-lock.yml", "dependencies.yml"):
        f = project / name
        if f.exists():
            h.update(f.read_bytes())
    return h.hexdigest()


class Parser:
    def __init__(
        self,
        repo: Path,
        project: Path,
        dbt: str,
        out: Path,
        profiles_dir: Path | None = None,
        target: str | None = None,
        profile: str | None = None,
        skip_deps: bool = False,
    ) -> None:
        self.repo, self.project, self.dbt, self.out = repo, project, dbt, out
        self.profiles_dir = profiles_dir or project
        self.target, self.profile = target, profile
        self.cache = out / "manifests"
        self.cache.mkdir(parents=True, exist_ok=True)
        # skip_deps: packages installed by hand stay as they are (a package whose files
        # exceed Windows' path limit cannot be installed by `dbt deps`, 2026-12-06).
        self.deps_for: str | None = "skip" if skip_deps else None

    def manifest(self, sha: str) -> Path | None:
        cached = self.cache / f"{sha}.json"
        if cached.exists():
            return cached
        # --force: `dbt deps` rewrites a tracked package-lock.yml, which would block the
        # next checkout (get-select/dbt-snowflake-monitoring, 2026-12-06). Scratch clone.
        git(self.repo, "checkout", "--quiet", "--force", "--detach", sha)
        fp = deps_fingerprint(self.project)
        common = ["--project-dir", str(self.project), "--profiles-dir", str(self.profiles_dir)]
        if self.target:
            common += ["--target", self.target]
        if self.profile:
            common += ["--profile", self.profile]
        if self.deps_for != "skip" and fp != self.deps_for:
            subprocess.run([self.dbt, "deps", *common], check=False, capture_output=True)
            self.deps_for = fp
        target = self.out / "target-tmp"
        result = subprocess.run(
            [self.dbt, "parse", "--no-partial-parse", "--target-path", str(target), *common],
            check=False,
            capture_output=True,
            text=True,
        )
        produced = target / "manifest.json"
        if result.returncode != 0 or not produced.exists():
            (self.out / f"parse-error-{sha[:10]}.log").write_text(
                result.stdout[-5000:] + result.stderr[-5000:], encoding="utf-8", newline=""
            )
            return None
        shutil.copy2(produced, cached)
        produced.unlink()
        return cached


def main() -> int:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument("--repo", required=True, type=Path)
    ap.add_argument("--project-dir", default=".", help="dbt project folder inside the repo")
    ap.add_argument("--dbt", default="dbt", help="dbt executable to parse with")
    ap.add_argument("--commits", type=int, default=30)
    ap.add_argument("--profiles-dir", type=Path, help="default: the project folder")
    ap.add_argument("--target", help="dbt target to parse with (parse does not connect)")
    ap.add_argument("--profile", help="dbt profile, for a package whose project names none")
    ap.add_argument(
        "--paths",
        nargs="+",
        help="repo paths whose changes count (default: the project's models, macros, "
        "dbt_project.yml); for a package tested through integration_tests, its own folders",
    )
    ap.add_argument(
        "--skip-deps", action="store_true", help="never run `dbt deps` (packages already installed)"
    )
    ap.add_argument("--out", required=True, type=Path)
    args = ap.parse_args()

    repo, out = args.repo.resolve(), args.out.resolve()
    project = repo / args.project_dir
    out.mkdir(parents=True, exist_ok=True)
    start = git(repo, "rev-parse", "HEAD")
    paths = args.paths or [
        f"{args.project_dir}/{p}" for p in ("models", "macros", "dbt_project.yml")
    ]
    log = git(repo, "log", "--first-parent", f"-n{args.commits}", "--format=%H%x09%s", "--", *paths)
    profiles = args.profiles_dir.resolve() if args.profiles_dir else None
    parser = Parser(
        repo, project, args.dbt, out, profiles, args.target, args.profile, args.skip_deps
    )
    results = []
    try:
        for line in log.splitlines():
            sha, _, subject = line.partition("\t")
            row: dict[str, Any] = {"sha": sha, "subject": subject}
            parent = first_parent(repo, sha)
            if parent is None:
                # A project's first commit has no "before" (HubSpot, 2026-12-06: only 61
                # commits touched the models, so --commits 100 reached the root and crashed).
                row["error"] = "root commit"
                results.append(row)
                print(f"{sha[:10]} root commit, skipped", flush=True)
                continue
            base, head = parser.manifest(parent), parser.manifest(sha)
            if base is None or head is None:
                row["error"] = "dbt parse failed"
                results.append(row)
                print(f"{sha[:10]} parse failed", flush=True)
                continue
            report = out / "checks" / f"{sha}.json"
            report.parent.mkdir(exist_ok=True)
            code = subprocess.run(
                [sys.executable, "-m", "snowgate.cli", "check", "--base", str(base)]
                + ["--head", str(head), "--format", "json", "--output", str(report)],
                check=False,
                capture_output=True,
                text=True,
            ).returncode
            row["exit"] = code
            if code in (0, 1) and report.exists():
                data = json.loads(report.read_text(encoding="utf-8"))
                row["changed"] = [e["name"] for e in data.get("estimates", [])]
                row["findings"] = [
                    {k: f.get(k) for k in ("rule_id", "severity", "model_name", "message")}
                    for f in data.get("findings", [])
                ]
            results.append(row)
            n = len(row.get("findings", []))
            changed = len(row.get("changed", []))
            print(f"{sha[:10]} exit={code} changed={changed} findings={n}", flush=True)
    finally:
        git(repo, "checkout", "--quiet", "--force", "--detach", start)

    (out / "replay.json").write_text(json.dumps(results, indent=2), encoding="utf-8", newline="")
    rules = Counter(f["rule_id"] for r in results for f in r.get("findings", []))
    flagged = sum(1 for r in results if r.get("findings"))
    print(f"\n{len(results)} commits, {flagged} with findings; by rule: {dict(rules)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
