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
    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status  # HTTP status, None when the API could not be reached


GITHUB_ACTIONS_BOT = "github-actions[bot]"


@dataclass
class GitHubContext:
    token: str | None
    repository: str | None
    pr_number: int | None
    api_url: str = "https://api.github.com"
    run_url: str | None = None
    # The account the report comment is posted as, when the token cannot tell (a GitHub App's
    # installation token): e.g. "my-app[bot]". PREFLIGHT_COMMENT_AUTHOR / action input comment-author.
    comment_author: str | None = None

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
            comment_author=(env.get("PREFLIGHT_COMMENT_AUTHOR") or "").strip() or None,
        )

    @property
    def can_comment(self) -> bool:
        return bool(self.token and self.repository and self.pr_number)


class GitHubClient:
    def __init__(self, token: str, repository: str, api_url: str = "https://api.github.com", timeout: float = 20,
                 comment_author: str | None = None) -> None:
        self.token = token
        self.repository = repository
        self.api_url = api_url.rstrip("/")
        self.timeout = timeout
        self.ambiguous_authors: list[str] = []
        if comment_author:
            # given by the user: only this account's comments are ever updated, no guessing
            self._login = comment_author
            self._author_fixed = True
        else:
            self._author_fixed = False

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
            raise GitHubError(f"GitHub API {method} {path}: HTTP {exc.code}{hint}", exc.code) from exc
        except urllib.error.URLError as exc:
            raise GitHubError(msg(f"GitHub API'ye ulaşılamadı: {exc.reason}", f"Cannot reach the GitHub API: {exc.reason}")) from exc
        return json.loads(payload) if payload else None

    def own_login(self) -> str | None:
        """The account the token acts as, or None for an installation token.

        Installation tokens (GITHUB_TOKEN, or a GitHub App's token) cannot read /user: HTTP 403
        (or 401). Their comments are posted by a bot account: github-actions[bot] for GITHUB_TOKEN,
        <app-slug>[bot] for an App, which the token cannot look up. Any other failure (network,
        5xx) is raised, not guessed: guessing wrong would post a new comment on every run.
        https://docs.github.com/en/rest/users/users#get-the-authenticated-user"""
        if not hasattr(self, "_login"):
            try:
                self._login = (self._request("GET", "/user") or {}).get("login")
            except GitHubError as exc:
                if exc.status not in (401, 403):
                    raise
                self._login = None
        return self._login

    @staticmethod
    def _is_bot(user: dict[str, Any]) -> bool:
        return user.get("type") == "Bot" and str(user.get("login") or "").endswith("[bot]")

    def find_comment(self, pr_number: int, marker: str) -> dict[str, Any] | None:
        """Our earlier report comment: it starts with the marker AND was written by this token's
        account. Anyone can post a comment starting with the marker; updating theirs would let
        them edit the report afterwards (e.g. into a fake green one).

        With an installation token the account name is unknown, so a comment by a bot account
        (type "Bot", login "...[bot]") is accepted; people cannot post as a bot, only an App
        installed on the repository can. github-actions[bot] is preferred when several match;
        when comments of several other bots match, ``ambiguous_authors`` lists them so the caller
        can ask for the account to be named (``comment_author``). With ``comment_author`` given,
        only that account's comment is ever matched."""
        self.ambiguous_authors: list[str] = []
        me = self.own_login()
        found: list[dict[str, Any]] = []
        page = 1
        while True:
            comments = self._request(
                "GET", f"/repos/{self.repository}/issues/{pr_number}/comments?per_page=100&page={page}")
            for comment in comments or []:
                user = comment.get("user") or {}
                if not (comment.get("body") or "").startswith(marker):
                    continue
                if me is not None and user.get("login") == me:
                    return comment
                if me is None and self._is_bot(user):
                    found.append(comment)
            if not comments or len(comments) < 100:
                break
            page += 1
        found.sort(key=lambda c: (c.get("user") or {}).get("login") != GITHUB_ACTIONS_BOT)
        logins = sorted({(c.get("user") or {}).get("login") for c in found})
        if len(logins) > 1 and GITHUB_ACTIONS_BOT not in logins:
            self.ambiguous_authors = logins
        return found[0] if found else None

    def upsert_comment(self, pr_number: int, body: str, marker: str) -> tuple[str, str]:
        """Update the existing report comment or create one. Returns (action, html_url)."""
        existing = self.find_comment(pr_number, marker)
        if existing is not None:
            updated = self._request("PATCH", f"/repos/{self.repository}/issues/comments/{existing['id']}", {"body": body})
            return "updated", updated.get("html_url", "")
        created = self._request("POST", f"/repos/{self.repository}/issues/{pr_number}/comments", {"body": body})
        # The comment's author is the token's account: from now on match exactly that login.
        login = ((created or {}).get("user") or {}).get("login")
        if login and self._author_fixed and login != self._login:
            # the named account is not the one this token posts as: every run would add a comment
            raise GitHubError(msg(
                f"Yorum {login} olarak yazıldı, ama comment-author / PREFLIGHT_COMMENT_AUTHOR {self._login} "
                f"diyor; her çalıştırmada yeni yorum açılır. Değeri {login} yapın.",
                f"The comment was posted as {login}, but comment-author / PREFLIGHT_COMMENT_AUTHOR says "
                f"{self._login}; every run would add a new comment. Set it to {login}."))
        if login:
            self._login = login
        return "created", (created or {}).get("html_url", "")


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
