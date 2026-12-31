"""Intake: validate a new issue, snapshot it, label it and keep one status comment.

Each command has two phases so that GitHub is never changed before the snapshot is pushed:

* ``prepare`` / ``prepare_rerun`` validate, write files under ``repo_root`` and return an
  ``IntakeResult``. They only *read* from GitHub (account age, recent issues and comments).
* ``apply`` performs the labels, first post and comment of a result. The workflow calls it
  only after the files were committed and pushed successfully.

The workflow must serialise intake runs (``concurrency: {group: intake, cancel-in-progress:
false}``); the rate limits count through the API and rely on that.

The status comment has two delimited blocks: ``pyq-results`` (written at acceptance and later by
the commit job) and ``pyq-rerun`` (the latest /rerun request). A rerun only ever replaces its own
block; refusals are separate, rate-limited reply comments.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from pyquivalent.submission import Submission

from . import comments, issue, post
from .config import RegistryConfig
from .github import GitHubTruncated
from .schedule import label_names, plan_state
from .state import dump_json, read_snapshot, utc

SUBMISSION_LABEL = "pyq:submission"
RUNNING = "pyq:running"
INVALID = "pyq:invalid"

Status = Literal["accepted", "invalid", "rate_limited", "ignored"]
CommentKind = Literal["none", "status", "rerun", "reply", "missing"]


@dataclass
class IntakeResult:
    status: Status
    comment_md: str = ""
    labels_add: list[str] = field(default_factory=list)
    labels_remove: list[str] = field(default_factory=list)
    issue: int | None = None
    # status: post/update the whole status comment; rerun: replace only its rerun block
    # (``comment_md`` is the fallback body if there is no status comment yet); reply: a new
    # standalone comment; missing: post ``comment_md`` only if there is no status comment
    # (never overwrite one); none: nothing to post.
    comment_kind: CommentKind = "none"
    rerun_block: str = ""
    form: str = ""  # the issue's body as submitted
    post: str = ""  # what replaces it (``post.rewritten``), if anything
    handled: dict[str, Any] = field(default_factory=dict)  # a comment to fold away: a /rerun


# --------------------------------------------------------------------------- apply


def apply(result: IntakeResult, gh) -> None:
    """Perform the labels, post and comment of a prepared result (call after the push succeeded).
    Labels are added before the old ones are removed (see ``schedule.plan_state``)."""
    if result.issue is None or result.status == "ignored":
        return
    if result.labels_add:
        gh.add_labels(result.issue, result.labels_add)
    for label in result.labels_remove:
        gh.remove_label(result.issue, label)
    if result.post and gh.get_issue(result.issue).get("body") == result.form:  # not edited since
        gh.update_issue(result.issue, result.post)
    if result.handled:
        gh.hide_comment(result.handled)
    if result.comment_kind == "reply":
        gh.create_comment(result.issue, result.comment_md)
    elif result.comment_kind == "missing":
        if gh.find_bot_comment(result.issue, comments.MARKER) is None:
            gh.create_comment(result.issue, result.comment_md)
    elif result.comment_kind in ("status", "rerun"):
        existing = gh.find_bot_comment(result.issue, comments.MARKER)
        if result.comment_kind == "rerun" and existing:
            body = comments.with_rerun(existing["body"], result.rerun_block)
        else:
            body = result.comment_md
        if existing:
            gh.update_comment(existing["id"], body)
        else:
            gh.create_comment(result.issue, body)


# --------------------------------------------------------------------------- helpers


def _login(user: dict[str, Any] | None) -> str:
    return str((user or {}).get("login", ""))


def _write_new(path: Path, obj: dict[str, Any]) -> None:
    """Create ``path`` with ``obj``; never overwrite (raises FileExistsError)."""
    text = dump_json(obj)  # serialise first so a failure leaves no empty file behind
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "x", encoding="utf-8", newline="\n") as f:
        f.write(text)


def _snapshot_path(root: Path, n: int) -> Path:
    return root / "submissions" / f"{n}.json"


def _limit_problems(sub: Submission, cfg: RegistryConfig) -> list[str]:
    out = []
    biggest = max(sub.data.sizes, default=0)
    if biggest > cfg.max_rows:
        out.append(
            f"The largest size is {biggest:,} rows; the limit is {cfg.max_rows:,}. "
            "Please untick the larger sizes."
        )
    if "macos" in sub.os and biggest > cfg.max_rows_macos:
        out.append(
            f"macOS runs are limited to {cfg.max_rows_macos:,} rows, but the largest size is "
            f"{biggest:,}. Please untick macos or the larger sizes."
        )
    return out


def _young(gh, login: str, cfg: RegistryConfig, now: datetime) -> int | None:
    """The account's age in days if it is below the minimum, else None."""
    age = (now - utc(gh.get_user(login))).days
    return age if age < cfg.min_account_age_days else None


# --------------------------------------------------------------------------- new issues


def prepare(
    event: dict[str, Any], gh, *, repo_root: Path, cfg: RegistryConfig, now: datetime
) -> IntakeResult:
    """Validate an ``issues`` event and write the snapshot; changes nothing on GitHub. An edit
    counts only when the issue's author made it (the workflow filters the same way)."""
    ev = event["issue"]
    number = int(ev["number"])
    have = label_names(ev)
    if "pull_request" in ev or SUBMISSION_LABEL not in have:
        return IntakeResult("ignored")
    if event.get("action") == "edited":
        sender = _login(event.get("sender")).lower()
        if not sender or sender != _login(ev.get("user")).lower():
            return IntakeResult("ignored")
    snap_path = _snapshot_path(repo_root, number)
    if snap_path.exists():  # accepted once: later edits never change the snapshot
        return IntakeResult("ignored")
    login = _login(ev.get("user"))

    def reject(status: Status, body: str) -> IntakeResult:
        add, remove = plan_state(have, "invalid", lift_invalid=True)
        return IntakeResult(status, body, add, remove, number, "status")

    age = _young(gh, login, cfg, now)
    if age is not None:
        return reject("invalid", comments.young_account(age, cfg.min_account_age_days))
    cutoff = now - timedelta(hours=24)
    recent = [
        i
        for i in gh.list_issues(labels=[SUBMISSION_LABEL], state="all", since=cutoff)
        if i["number"] != number
        and _login(i.get("user")).lower() == login.lower()
        and utc(i["created_at"]) >= cutoff
    ]
    if len(recent) >= cfg.submissions_per_day:
        return reject("rate_limited", comments.rate_limited(cfg.submissions_per_day))

    parsed = issue.parse_issue_body(ev.get("body") or "")
    sub, problems = issue.to_submission(parsed, title=str(ev.get("title", "")).strip())
    if sub is not None:
        problems = _limit_problems(sub, cfg)
    if sub is None or problems:
        return reject("invalid", comments.problems(problems))

    snap = {
        **sub.to_json(),
        "content_hash": sub.content_hash(),
        "id": str(number),
        "author": login,
        "created_at": str(ev.get("created_at") or now.isoformat()),
        "issue": number,
    }
    try:
        _write_new(snap_path, snap)
    except FileExistsError:
        return IntakeResult("ignored")
    add, remove = plan_state(have, "queued", lift_invalid=True)
    body = comments.accepted(sub, rotation_days=cfg.rotation_period_days)
    form = ev.get("body") or ""
    return IntakeResult("accepted", body, add, remove, number, "status", form=form,
                        post=post.rewritten(form, sub) or "")  # fmt: skip


# --------------------------------------------------------------------------- /rerun


def _rerun_line(text: str) -> str | None:
    for line in text.replace("\r", "").split("\n"):
        s = line.strip()
        if s == "/rerun" or s.startswith("/rerun "):
            return s
    return None


def _recent_reruns(gh, root: Path, login: str, cutoff: datetime, current: dict[str, Any]) -> int:
    """The user's ``/rerun`` comments on accepted submissions in the 24 h before ``current``.

    Only comments that came earlier than the one being processed count (earlier ``created_at``,
    or a lower id on a tie), so a burst is judged in order and never rejects its own first part.
    """
    count = 0
    here_at = utc(current["created_at"]) if current.get("created_at") else None
    here_id = current.get("id") or 0
    for c in gh.list_repo_comments(since=cutoff):
        if c.get("id") == current.get("id") or _login(c.get("user")).lower() != login.lower():
            continue
        if _rerun_line(str(c.get("body", ""))) is None or not c.get("created_at"):
            continue
        at = utc(c["created_at"])
        if at < cutoff:
            continue
        if here_at is not None and (
            at > here_at or (at == here_at and (c.get("id") or 0) > here_id)
        ):
            continue
        if _snapshot_path(root, int(c["issue_number"])).exists():
            count += 1
    return count


def prepare_rerun(
    event: dict[str, Any], gh, *, repo_root: Path, cfg: RegistryConfig, now: datetime
) -> IntakeResult:
    """Handle an ``issue_comment`` event: a ``/rerun`` on an accepted submission, which runs
    it again as submitted (other versions are a new issue with them pinned and
    ``variation_of``).

    Only newly created comments by people count; bots, locked or closed issues are ignored,
    and so are issues labelled ``pyq:invalid``: a maintainer stops a submission by setting
    that label (and locking the issue), and a ``/rerun`` must not queue it again. The 30-day
    account-age rule applies to the commenter, not just the issue author. Writes the request
    file only; refusals are prepared as separate reply comments (one per user per day).
    """
    ev = event["issue"]
    number = int(ev["number"])
    have = label_names(ev)
    cm = event.get("comment") or {}
    user = cm.get("user") or {}
    sender = event.get("sender") or {}
    line = _rerun_line(str(cm.get("body", "")))
    snap_path = _snapshot_path(repo_root, number)
    if (
        event.get("action") != "created"
        or line is None
        or "Bot" in (user.get("type"), sender.get("type"))
        or ev.get("locked")
        or ev.get("state") == "closed"
        or "pull_request" in ev
        or SUBMISSION_LABEL not in have
        or INVALID in have
        or not snap_path.exists()
    ):
        return IntakeResult("ignored")
    _, sub = read_snapshot(snap_path)
    login = _login(user)

    def refuse(status: Status, text: str) -> IntakeResult:
        marker = comments.refusal_marker(login, now.strftime("%Y-%m-%d"))
        if gh.find_bot_comment(number, marker):  # already told this person today
            return IntakeResult(status, issue=number)
        body = comments.refusal(marker, text)
        return IntakeResult(status, body, issue=number, comment_kind="reply")

    age = _young(gh, login, cfg, now)
    if age is not None:
        return refuse(
            "invalid",
            f"Rerun not queued: accounts must be at least {cfg.min_account_age_days} days old "
            f"to ask for a rerun, and yours is {age} days old.",
        )
    cutoff = now - timedelta(hours=24)
    try:
        recent = _recent_reruns(gh, repo_root, login, cutoff, cm)
    except GitHubTruncated:  # fail closed: the count would be incomplete
        return refuse(
            "rate_limited",
            "Rerun not queued: I can't verify the `/rerun` limit right now. "
            "Please try again later.",
        )
    if recent >= cfg.reruns_per_day:
        return refuse(
            "rate_limited",
            f"Rerun not queued: the limit is {cfg.reruns_per_day} `/rerun` requests per 24 hours "
            "for each person. Please try again later.",
        )
    if line != "/rerun":
        return refuse(
            "invalid",
            "Rerun not queued: `/rerun` takes nothing after it and runs the submission as it is. "
            "To run other versions, open a new submission with them pinned and "
            "`variation_of` set to this issue.",
        )
    d = snap_path.parent / f"{number}.reruns"
    n = max((int(p.stem) for p in d.glob("*.json") if p.stem.isdigit()), default=0) + 1
    req = {
        "id": str(number),
        "issue": number,
        "rerun": n,
        "author": login,
        "created_at": now.isoformat(),
        "content_hash": sub.content_hash(),
        "submission": sub.to_json(),
    }
    _write_new(d / f"{n}.json", req)  # an issue's intake runs are serialised: n is free
    running = RUNNING in have
    add, remove = ([], []) if running else plan_state(have, "queued", lift_invalid=False)
    if running:
        note = f"**Rerun {n} recorded**. It will start after the current run finishes."
    else:
        note = f"**Rerun {n} queued**."
    block = comments.rerun_block([note])
    fallback = comments.with_rerun(
        comments.accepted(sub, rotation_days=cfg.rotation_period_days, queued=False),
        block,
    )
    handled = {k: cm[k] for k in ("id", "node_id") if k in cm}
    return IntakeResult("accepted", fallback, add, remove, number, "rerun", block, handled=handled)
