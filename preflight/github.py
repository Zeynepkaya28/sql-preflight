"""Minimal GitHub integration (stdlib only): sticky PR comment, job summary, step outputs.

Environment variables set by GitHub Actions are used:
GITHUB_TOKEN (passed in by the action), GITHUB_REPOSITORY, GITHUB_EVENT_PATH,
GITHUB_API_URL (GitHub Enterprise), GITHUB_STEP_SUMMARY, GITHUB_OUTPUT,
GITHUB_SERVER_URL + GITHUB_RUN_ID (link to the run).
"""

from __future__ import annotations

from preflight.i18n import msg

import json
import os
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any


class GitHubError(RuntimeError):
    pass


GITHUB_ACTIONS_BOT = "github-actions[bot]"


@dataclass
class GitHubContext:
    token: str | None
    repository: str | None
    pr_number: int | None
    api_url: str = "https://api.github.com"
    run_url: str | None = None

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "GitHubContext":
        env = dict(os.environ if env is None else env)
        pr = None
        event_path = env.get("GITHUB_EVENT_PATH")
        if event_path and Path(event_path).exists():
            try:
                event = json.loads(Path(event_path).read_text(encoding="utf-8"))
                pr = (event.get("pull_request") or {}).get("number") or event.get("number")
            except (OSError, ValueError):
                pr = None
        run_url = None
        if env.get("GITHUB_SERVER_URL") and env.get("GITHUB_REPOSITORY") and env.get("GITHUB_RUN_ID"):
            run_url = f"{env['GITHUB_SERVER_URL']}/{env['GITHUB_REPOSITORY']}/actions/runs/{env['GITHUB_RUN_ID']}"
        return cls(
            token=env.get("GITHUB_TOKEN") or env.get("GH_TOKEN"),
            repository=env.get("GITHUB_REPOSITORY"),
            pr_number=int(pr) if pr else None,
            api_url=env.get("GITHUB_API_URL", "https://api.github.com").rstrip("/"),
            run_url=run_url,
        )

    @property
    def can_comment(self) -> bool:
        return bool(self.token and self.repository and self.pr_number)


class GitHubClient:
    def __init__(self, token: str, repository: str, api_url: str = "https://api.github.com", timeout: float = 20) -> None:
        self.token = token
        self.repository = repository
        self.api_url = api_url.rstrip("/")
        self.timeout = timeout

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(
            f"{self.api_url}{path}",
            data=data,
            method=method,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "sql-preflight",
                **({"Content-Type": "application/json"} if data is not None else {}),
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                payload = resp.read()
        except urllib.error.HTTPError as exc:
            hint = ""
            if exc.code in (403, 404):
                hint = (msg(" (token'ın 'pull-requests: write' izni olmayabilir; fork'tan gelen PR'larda GITHUB_TOKEN "
                        "salt-okunurdur)", " (the token may lack the 'pull-requests: write' permission; GITHUB_TOKEN is read-only for "
"pull requests from forks)"))
            raise GitHubError(f"GitHub API {method} {path}: HTTP {exc.code}{hint}") from exc
        except urllib.error.URLError as exc:
            raise GitHubError(msg(f"GitHub API'ye ulaşılamadı: {exc.reason}", f"Cannot reach the GitHub API: {exc.reason}")) from exc
        return json.loads(payload) if payload else None

    def own_login(self) -> str:
        """The account the token acts as. GITHUB_TOKEN cannot read /user (HTTP 403); its comments
        are posted as github-actions[bot]."""
        if not hasattr(self, "_login"):
            try:
                self._login = (self._request("GET", "/user") or {}).get("login") or GITHUB_ACTIONS_BOT
            except GitHubError:
                self._login = GITHUB_ACTIONS_BOT
        return self._login

    def find_comment(self, pr_number: int, marker: str) -> dict[str, Any] | None:
        """Our earlier report comment: it starts with the marker AND was written by this token's
        account. Anyone can post a comment starting with the marker; updating theirs would let
        them edit the report afterwards (e.g. into a fake green one)."""
        me = self.own_login()
        page = 1
        while True:
            comments = self._request(
                "GET", f"/repos/{self.repository}/issues/{pr_number}/comments?per_page=100&page={page}")
            for comment in comments or []:
                author = (comment.get("user") or {}).get("login")
                if author == me and (comment.get("body") or "").startswith(marker):
                    return comment
            if not comments or len(comments) < 100:
                return None
            page += 1

    def upsert_comment(self, pr_number: int, body: str, marker: str) -> tuple[str, str]:
        """Update the existing report comment or create one. Returns (action, html_url)."""
        existing = self.find_comment(pr_number, marker)
        if existing is not None:
            updated = self._request("PATCH", f"/repos/{self.repository}/issues/comments/{existing['id']}", {"body": body})
            return "updated", updated.get("html_url", "")
        created = self._request("POST", f"/repos/{self.repository}/issues/{pr_number}/comments", {"body": body})
        return "created", created.get("html_url", "")


def write_step_summary(markdown: str, env: dict[str, str] | None = None) -> bool:
    path = (os.environ if env is None else env).get("GITHUB_STEP_SUMMARY")
    if not path:
        return False
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(markdown + "\n")
    return True


def write_outputs(values: dict[str, str], env: dict[str, str] | None = None) -> bool:
    path = (os.environ if env is None else env).get("GITHUB_OUTPUT")
    if not path:
        return False
    with open(path, "a", encoding="utf-8") as fh:
        for key, value in values.items():
            fh.write(f"{key}={value}\n")
    return True
