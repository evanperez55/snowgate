"""Post or update the snowgate comment on a GitHub pull request (stdlib only)."""

from __future__ import annotations

import json
import os
import urllib.request
from typing import Any

from .report import MARKER

# GitHub rejects a comment body over 65,536 characters; the report caps its own tables,
# so this only guards against what the caps do not cover (very long basis texts).
COMMENT_LIMIT = 65_536
_CUT_NOTE = "\n\n_Report cut to fit a GitHub comment: run with `--format json` for all of it._\n"


def fit_comment(body: str) -> str:
    if len(body) <= COMMENT_LIMIT:
        return body
    cut = body[: COMMENT_LIMIT - len(_CUT_NOTE)]
    return cut[: cut.rfind("\n")] + _CUT_NOTE


def pr_number_from_event(event_path: str | None = None) -> int | None:
    path = event_path or os.environ.get("GITHUB_EVENT_PATH")
    if not path or not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as fh:
        event = json.load(fh)
    number = (event.get("pull_request") or {}).get("number") or (event.get("issue") or {}).get(
        "number"
    )
    return int(number) if number else None


class GitHubClient:
    def __init__(self, token: str, api: str = "https://api.github.com"):
        self.token = token
        self.api = api.rstrip("/")

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(
            self.api + path,
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "snowgate",
                **({"Content-Type": "application/json"} if data else {}),
            },
        )
        with urllib.request.urlopen(req, timeout=30) as resp:  # noqa: S310 - fixed host
            raw = resp.read()
        return json.loads(raw) if raw else None

    def find_report_comment(self, repo: str, pr: int) -> int | None:
        page = 1
        while True:
            comments = self._request(
                "GET", f"/repos/{repo}/issues/{pr}/comments?per_page=100&page={page}"
            )
            for c in comments:
                # Only our own bot comment: a person quoting the marker must not be edited.
                if MARKER in (c.get("body") or "") and (c.get("user") or {}).get("type") == "Bot":
                    return int(c["id"])
            if len(comments) < 100:
                return None
            page += 1

    def upsert_report(self, repo: str, pr: int, body: str) -> str:
        body = fit_comment(body)
        existing = self.find_report_comment(repo, pr)
        if existing:
            self._request("PATCH", f"/repos/{repo}/issues/comments/{existing}", {"body": body})
            return "updated"
        self._request("POST", f"/repos/{repo}/issues/{pr}/comments", {"body": body})
        return "created"
