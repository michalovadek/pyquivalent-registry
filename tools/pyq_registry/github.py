"""A tiny GitHub REST client over ``urllib`` (no third-party dependencies).

The token is read only from the ``GITHUB_TOKEN`` environment variable and is never put in an
error message or log line. One retry on a 5xx answer, nothing more.
"""

from __future__ import annotations

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from typing import Any

USER_AGENT = "pyquivalent-registry"
BOT_LOGIN_ENV = "PYQ_BOT_LOGIN"
DEFAULT_BOT_LOGIN = "github-actions[bot]"
DEFAULT_API = "https://api.github.com"
TIMEOUT = 30
PER_PAGE = 100
MAX_PAGES = 20
_SHA = re.compile(r"[0-9a-f]{40}")


class GitHubError(RuntimeError):
    pass


class GitHubTruncated(GitHubError):
    """A listing hit the page cap, so the result would be incomplete."""


def bot_login() -> str:
    return os.environ.get(BOT_LOGIN_ENV, DEFAULT_BOT_LOGIN)


def is_bot(comment: dict[str, Any], login: str | None = None) -> bool:
    """Whether ``comment`` was written by our bot (``PYQ_BOT_LOGIN``, by default the job
    token's account). The markers the workflows read back count only in its comments: anyone
    can type a marker, and any installed app can comment."""
    user = comment.get("user") or {}
    return user.get("login") == (login or bot_login())


class GitHub:
    def __init__(self, repo: str | None = None) -> None:
        token = os.environ.get("GITHUB_TOKEN", "")
        if not token:
            raise GitHubError("GITHUB_TOKEN is not set")
        self._token = token
        self.repo = repo or os.environ.get("GITHUB_REPOSITORY", "")
        self.api = os.environ.get("GITHUB_API_URL", DEFAULT_API).rstrip("/")

    # ------------------------------------------------------------------ transport
    def _request(self, method: str, path: str, body: Any = None, *, missing: tuple[int, ...] = ()):
        """The parsed answer; None for an empty one or an HTTP status in ``missing``."""
        url = self.api + path
        where = f"{method} {path.split('?')[0]}"
        data = None if body is None else json.dumps(body).encode("utf-8")
        for attempt in (1, 2):
            req = urllib.request.Request(url, data=data, method=method)
            req.add_header("User-Agent", USER_AGENT)
            req.add_header("Accept", "application/vnd.github+json")
            req.add_unredirected_header("Authorization", f"Bearer {self._token}")
            if data is not None:
                req.add_header("Content-Type", "application/json")
            try:
                with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                    raw = resp.read()
                return json.loads(raw) if raw else None
            except ValueError:  # JSONDecodeError and UnicodeDecodeError
                raise GitHubError(f"{where} gave a non-JSON answer") from None
            except urllib.error.HTTPError as e:
                if e.code >= 500 and attempt == 1:
                    time.sleep(1)
                    continue
                if e.code in missing:
                    return None
                raise GitHubError(f"{where} failed: HTTP {e.code}") from None
            except urllib.error.URLError as e:
                raise GitHubError(f"{where} failed: {e.reason}") from None
            except OSError as e:  # includes TimeoutError
                raise GitHubError(f"{where} failed: {type(e).__name__}") from None
        raise AssertionError("unreachable")  # pragma: no cover

    def _paged(self, path: str) -> list[Any]:
        sep = "&" if "?" in path else "?"
        out: list[Any] = []
        for page in range(1, MAX_PAGES + 1):
            chunk = self._request("GET", f"{path}{sep}per_page={PER_PAGE}&page={page}")
            out.extend(chunk)
            if len(chunk) < PER_PAGE:
                return out
        raise GitHubTruncated(f"{path.split('?')[0]} has more than {MAX_PAGES * PER_PAGE} items")

    def _r(self, tail: str) -> str:
        return f"/repos/{self.repo}{tail}"

    # ------------------------------------------------------------------ issues
    def get_issue(self, number: int) -> dict[str, Any]:
        return self._request("GET", self._r(f"/issues/{number}"))

    def list_issues(
        self, labels: list[str] | None = None, state: str = "open", since: datetime | None = None
    ) -> list[dict[str, Any]]:
        q = {"state": state}
        if labels:
            q["labels"] = ",".join(labels)
        if since:
            q["since"] = since.isoformat()
        items = self._paged(self._r("/issues?" + urllib.parse.urlencode(q)))
        return [i for i in items if "pull_request" not in i]

    def add_labels(self, issue: int, labels: list[str]) -> None:
        self._request("POST", self._r(f"/issues/{issue}/labels"), {"labels": list(labels)})

    def remove_label(self, issue: int, label: str) -> None:
        name = urllib.parse.quote(label, safe="")
        self._request("DELETE", self._r(f"/issues/{issue}/labels/{name}"), missing=(404,))

    # ------------------------------------------------------------------ comments
    def create_comment(self, issue: int, body: str) -> dict[str, Any]:
        return self._request("POST", self._r(f"/issues/{issue}/comments"), {"body": body})

    def update_comment(self, comment_id: int, body: str) -> dict[str, Any]:
        return self._request("PATCH", self._r(f"/issues/comments/{comment_id}"), {"body": body})

    def update_issue(self, number: int, body: str) -> None:
        """Replace the issue's first post."""
        self._request("PATCH", self._r(f"/issues/{number}"), {"body": body})

    def hide_comment(self, comment: dict[str, Any]) -> bool:
        """Fold a comment away as resolved; it stays readable, here and on GitHub. Only looks
        depend on it, so a failure is no error: False."""
        query = (
            "mutation($id: ID!) { minimizeComment(input: {subjectId: $id, classifier: RESOLVED}) "
            "{ minimizedComment { isMinimized } } }"
        )
        body = {"query": query, "variables": {"id": comment.get("node_id")}}
        try:
            return "errors" not in (self._request("POST", "/graphql", body) or {"errors": 1})
        except GitHubError:
            return False

    def find_bot_comment(self, issue: int, marker: str) -> dict[str, Any] | None:
        """The first comment by our bot login that contains ``marker``."""
        for c in self.list_comments(issue):
            if is_bot(c) and marker in (c.get("body") or ""):
                return c
        return None

    def list_comments(self, issue: int) -> list[dict[str, Any]]:
        """Every comment of ``issue``, oldest first."""
        return self._paged(self._r(f"/issues/{issue}/comments"))

    def list_repo_comments(self, since: datetime) -> list[dict[str, Any]]:
        """The repository's issue comments created or edited since ``since``, each with
        ``issue_number``."""
        q = urllib.parse.urlencode({"since": since.isoformat()})
        out = []
        for c in self._paged(self._r(f"/issues/comments?{q}")):
            tail = str(c.get("issue_url", "")).rsplit("/", 1)[-1]
            if tail.isdigit():
                out.append({**c, "issue_number": int(tail)})
        return out

    # ------------------------------------------------------------------ users, workflows
    def get_user(self, login: str) -> datetime:
        user = self._request("GET", f"/users/{urllib.parse.quote(login, safe='')}")
        return datetime.fromisoformat(user["created_at"])

    def sha(self, owner: str, repo: str, ref: str | None) -> str | None:
        """The commit that ``ref`` (None: the default branch) names in a public repository,
        or None if there is no such repository or ref."""
        o, r, c = (urllib.parse.quote(x, safe="") for x in (owner, repo, ref or "HEAD"))
        # 409: an empty repository; 422: not a ref
        got = self._request("GET", f"/repos/{o}/{r}/commits/{c}", missing=(404, 409, 422))
        if got is None:
            return None
        sha = str(got.get("sha")) if isinstance(got, dict) else ""
        if not _SHA.fullmatch(sha):
            raise GitHubError(f"GET /repos/{o}/{r}/commits gave no commit")
        return sha

    def dispatch_workflow(self, file: str, ref: str, inputs: dict[str, str]) -> None:
        path = self._r(f"/actions/workflows/{urllib.parse.quote(file, safe='')}/dispatches")
        self._request("POST", path, {"ref": ref, "inputs": inputs})

    def enable_workflow(self, file: str) -> None:
        path = self._r(f"/actions/workflows/{urllib.parse.quote(file, safe='')}/enable")
        self._request("PUT", path)

    def list_workflow_runs(self, file: str, created_since: datetime) -> list[dict[str, Any]]:
        """The runs of workflow ``file`` created on or after ``created_since``'s date."""
        path = self._r(f"/actions/workflows/{urllib.parse.quote(file, safe='')}/runs")
        since = urllib.parse.quote(">=" + created_since.date().isoformat(), safe="")
        out: list[dict[str, Any]] = []
        for page in range(1, MAX_PAGES + 1):
            got = self._request("GET", f"{path}?created={since}&per_page={PER_PAGE}&page={page}")
            items = (got or {}).get("workflow_runs")
            if not isinstance(items, list):
                raise GitHubError(f"GET {path} gave no run list")
            out.extend(items)
            if len(items) < PER_PAGE:
                return out
        raise GitHubTruncated(f"{path} has more than {MAX_PAGES * PER_PAGE} runs")

    def list_run_artifacts(self, run_id: str) -> list[dict[str, Any]]:
        """The artifacts of workflow run ``run_id`` (name, ``size_in_bytes``, ``expired``)."""
        path = self._r(f"/actions/runs/{urllib.parse.quote(str(run_id), safe='')}/artifacts")
        got = self._request("GET", f"{path}?per_page={PER_PAGE}")
        items = (got or {}).get("artifacts")
        if not isinstance(items, list):
            raise GitHubError(f"GET {path} gave no artifact list")
        if len(items) >= PER_PAGE:
            raise GitHubTruncated(f"{path} has {PER_PAGE} or more artifacts")
        return items
