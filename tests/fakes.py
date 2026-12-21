"""In-memory stand-in for ``pyq_registry.github.GitHub`` (same method names and return shapes),
and the issues the tests feed it."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

BOT_LOGIN = "github-actions[bot]"  # the default PYQ_BOT_LOGIN: the job token's account
FIX = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)


def body(name: str = "valid.md") -> str:
    """A fixture issue body, bytes as they are (CRLF kept)."""
    return (FIX / name).read_bytes().decode("utf-8")


def make_issue(n, *, text=None, login="alice", labels=("pyq:submission",), created=None,
               updated=None, title="fixest vs pyfixest", state="open", **kw):  # fmt: skip
    return {
        "number": n,
        "title": title,
        "body": body() if text is None else text,
        "user": {"login": login, "type": "User"},
        "labels": [{"name": x} for x in labels],
        "created_at": (created or NOW - timedelta(minutes=1)).isoformat(),
        "updated_at": (updated or NOW - timedelta(minutes=1)).isoformat(),
        "state": state,
        **kw,
    }


class StubRefs:
    """Answers commit lookups from a table; ``None`` for an unknown ref."""

    def __init__(self, table=None, *, fail=False):
        self.table = table or {}
        self.calls: list[tuple[str, str, str | None]] = []
        self.fail = fail

    def sha(self, owner, repo, ref):
        from pyq_registry.resolve import ResolveError

        self.calls.append((owner, repo, ref))
        if self.fail:
            raise ResolveError("rate limited")
        return self.table.get((owner, repo, ref))


def fake(*issues, users=None) -> FakeGitHub:
    """A fake holding ``issues``; alice and bob have old accounts."""
    gh = FakeGitHub()
    for i in issues:
        gh.add_issue(i)
    gh.users = {"alice": NOW - timedelta(days=400), "bob": NOW - timedelta(days=400)}
    gh.users.update(users or {})
    return gh


class FakeGitHub:
    def __init__(self) -> None:
        self.issues: dict[int, dict[str, Any]] = {}
        self.labels: dict[int, set[str]] = {}
        self.comments: dict[int, list[dict[str, Any]]] = {}
        self.users: dict[str, datetime] = {}
        self.dispatched: list[tuple[str, str, dict]] = []
        self.enabled: list[str] = []
        self.artifacts: dict[str, dict[str, int]] = {}  # run id -> artifact name -> bytes
        self.calls: list[str] = []  # reads, in order (get_issue, list_comments)
        self.fail_dispatch = False
        self.clock: datetime | None = None  # when set, comments the client posts get this time
        self.truncate_comments = False
        self.truncated_issues: set[int] = set()  # list_comments raises GitHubTruncated for these
        self.writes: list[str] = []  # every write call, so tests can assert on order/absence
        self._next_comment = 1

    # --- test helpers
    def add_issue(self, issue: dict[str, Any]) -> None:
        n = issue["number"]
        self.issues[n] = issue
        self.labels.setdefault(n, {_name(x) for x in issue.get("labels", [])})

    def add_user_comment(
        self, issue: int, login: str, body: str, created_at: datetime, *, kind: str = "User"
    ) -> dict[str, Any]:
        """A comment written by a person (a test fixture; not counted as a client write)."""
        c = {
            "id": self._next_comment,
            "body": body,
            "user": {"login": login, "type": kind},
            "created_at": created_at.isoformat(),
            "issue_number": issue,
        }
        self._next_comment += 1
        self.comments.setdefault(issue, []).append(c)
        return c

    # --- client API
    def get_issue(self, number: int) -> dict[str, Any]:
        self.calls.append("get_issue")
        return {**self.issues[number], "labels": [{"name": n} for n in sorted(self.labels[number])]}

    def list_issues(
        self, labels: list[str] | None = None, state: str = "open", since: datetime | None = None
    ) -> list[dict[str, Any]]:
        out = []
        for n, issue in self.issues.items():
            if labels and not set(labels) <= self.labels[n]:
                continue
            if state != "all" and issue.get("state", "open") != state:
                continue
            if since and datetime.fromisoformat(issue["created_at"]) < since:
                continue
            out.append(self.get_issue(n))
        return out

    def add_labels(self, issue: int, labels: list[str]) -> None:
        self.writes.append("add_labels")
        self.labels.setdefault(issue, set()).update(labels)

    def remove_label(self, issue: int, label: str) -> None:
        self.writes.append("remove_label")
        self.labels.setdefault(issue, set()).discard(label)

    def create_comment(self, issue: int, body: str) -> dict[str, Any]:
        self.writes.append("create_comment")
        c = {
            "id": self._next_comment,
            "body": body,
            "user": {"login": BOT_LOGIN, "type": "Bot"},
            "issue_number": issue,
        }
        if self.clock is not None:
            c["created_at"] = self.clock.isoformat()
        self._next_comment += 1
        self.comments.setdefault(issue, []).append(c)
        return c

    def update_comment(self, comment_id: int, body: str) -> dict[str, Any]:
        self.writes.append("update_comment")
        for cs in self.comments.values():
            for c in cs:
                if c["id"] == comment_id:
                    c["body"] = body
                    if self.clock is not None:
                        c["updated_at"] = self.clock.isoformat()
                    return c
        raise KeyError(comment_id)

    def delete_comment(self, comment_id: int) -> None:
        self.writes.append("delete_comment")
        for cs in self.comments.values():
            cs[:] = [c for c in cs if c["id"] != comment_id]

    def find_bot_comment(self, issue: int, marker: str) -> dict[str, Any] | None:
        for c in self.comments.get(issue, []):
            if c["user"]["login"] == BOT_LOGIN and marker in c["body"]:
                return c
        return None

    def list_comments(self, issue: int) -> list[dict[str, Any]]:
        self.calls.append("list_comments")
        if issue in self.truncated_issues:
            from pyq_registry.github import GitHubTruncated

            raise GitHubTruncated(f"issue {issue} has too many comments")
        return [dict(c) for c in self.comments.get(issue, [])]

    def create_issue(self, title: str, body: str, labels: list[str]) -> dict[str, Any]:
        self.writes.append("create_issue")
        n = max(self.issues, default=0) + 1
        issue = {"number": n, "title": title, "body": body, "state": "open",
                 "user": {"login": BOT_LOGIN, "type": "Bot"}, "labels": list(labels),
                 "created_at": "2026-01-01T00:00:00+00:00"}  # fmt: skip
        self.add_issue(issue)
        return self.get_issue(n)

    def list_repo_comments(self, since: datetime) -> list[dict[str, Any]]:
        """Like GitHub's ``since``: comments *updated* since then (an edit counts). A comment
        this client wrote without a clock has no time and counts as just written."""
        if self.truncate_comments:
            from pyq_registry.github import GitHubTruncated

            raise GitHubTruncated("too many comments")
        out = []
        for cs in self.comments.values():
            for c in cs:
                t = c.get("updated_at") or c.get("created_at")
                if t is None or datetime.fromisoformat(t) >= since:
                    out.append(c)
        return out

    def get_user(self, login: str) -> datetime:
        return self.users[login]

    def dispatch_workflow(self, file: str, ref: str, inputs: dict[str, str]) -> None:
        self.writes.append("dispatch_workflow")
        if self.fail_dispatch:
            from pyq_registry.github import GitHubError

            raise GitHubError("POST dispatches failed: HTTP 500")
        self.dispatched.append((file, ref, inputs))

    def enable_workflow(self, file: str) -> None:
        self.enabled.append(file)

    def list_workflow_runs(self, file: str, created_since: datetime) -> list[dict[str, Any]]:
        return list(getattr(self, "workflow_runs", []))

    def list_run_artifacts(self, run_id: str) -> list[dict[str, Any]]:
        return [
            {"name": name, "size_in_bytes": size, "expired": False}
            for name, size in self.artifacts.get(str(run_id), {}).items()
        ]


def _name(label: Any) -> str:
    return label if isinstance(label, str) else label["name"]
