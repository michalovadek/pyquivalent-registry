"""The scheduler: which runs to dispatch now, which stuck runs to requeue, what to publish.

Pure logic. ``now`` is always passed in (UTC) and nothing here touches the network or reads
files, so the same inputs always give the same ordered result. ``state`` reads the files.

**Contract with the caller and the commit job.** Markers count only in comments of our own
bot account; the caller passes no other comments.

- **Dispatch markers.** After each dispatch the caller appends ``dispatch_marker(d, run_id)``
  as one line to the issue's single marker comment (``MARKERS``; ``with_marker`` builds its
  body) by editing it, and posts a new comment only for an issue's first dispatch, so a
  rotation notifies nobody. Then it sets ``pyq:running``. A line records the key, the
  trigger, the OS, the rerun request, the UTC date the key was made for and the
  dispatched run id, whose first 15 characters are the dispatch time (``run_time``). The
  comment keeps the newest ``MAX_MARKER_LINES`` lines. Only the scheduler job writes it, and
  that job is serialised, so no two writers race on it. A create retried after a 5xx can
  still leave a second marker comment: readers take the lines of every marker comment,
  dropping repeated run ids and ordering them by dispatch time (``posted``), and the next
  dispatch merges the extra comment into the first one (``with_marker``).
- **Attempt, cap, give-up and terminal markers** are separate comments with visible text, in
  the same comment: ``ATTEMPT_MARKER`` (the reaper's requeue), ``FINALIZE_ATTEMPT_MARKER`` (a
  failed run's requeue), ``CAP_MARKER``, ``GAVE_UP_MARKER`` and ``final_marker`` (finalize is
  done with a run: ``in_flight`` stops counting it). They are ordered against the dispatch
  lines by time, a comment's ``created_at`` against the dispatch time in the run id; related
  events are minutes to hours apart, far more than GitHub's and a runner's clocks differ.
- Attempts are the attempt markers posted since the first dispatch of the latest key not seen
  before (a requeue re-dispatches under the same key, so it does not reset the count; the
  next day's dispatch has a new key and does). With no dispatch marker, those after the latest
  ``CAP_MARKER``. A retrying issue waits for the UTC day after its latest ``CAP_MARKER``.
- A ``/rerun`` request is served when a *published* record on that OS has trigger ``rerun``
  and that request number. The commit job writes the number into a sidecar
  next to the record, ``records/<id[:2]>/<id>/<run-id>.meta.json``
  (``pending/<id>/<run-id>.meta.json`` for a held-back run), as ``{"request": "<n>"}``. A
  held-back run does not serve its request: on a later UTC day the request is dispatched
  again, with its request (a new key), until a run of it is published. Every
  unserved request is dispatched, oldest first, one per (submission, OS) per cycle, whatever
  the issue's state label, except while it is running.
- Issues that are missing from ``issues`` or are ``pyq:invalid`` get no rerun, retry or rotation.
  ``pyq:invalid`` wins over any other state label (a maintainer stops a submission by adding
  it), so an issue labelled both ``pyq:queued`` and ``pyq:invalid`` is invalid.

Order of dispatches: new submissions and ``/rerun`` requests, then retries (runs the failure
policy held back, and runs the reaper gave up on), then rotation, oldest first. The total is
capped by free runner jobs, and rotation by the daily budget.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from .config import RegistryConfig
from .state import (
    BASE_TRIGGERS,
    CURRENT_TRIGGERS,
    FAILURES,
    RERUN_TRIGGERS,
    RunSummary,
    SubmissionInfo,
    utc,
)

STATES = ("queued", "running", "done", "invalid", "retrying")
STUCK_HOURS = 7
MAX_ATTEMPTS = 3
MARKERS = "<!-- pyq-markers -->"
MARKERS_TEXT = (
    "_Run log: the registry records each dispatch of this submission here, hidden, and edits "
    "this comment instead of posting a new one. The results are in the status comment._"
)
MAX_MARKER_LINES = 200
DISPATCH_PREFIX = "<!-- pyq-dispatch "
FINAL_PREFIX = "<!-- pyq-final "
ATTEMPT_PREFIX = "<!-- pyq-attempt"
ATTEMPT_MARKER = "<!-- pyq-attempt by=reaper -->"
FINALIZE_ATTEMPT_MARKER = "<!-- pyq-attempt by=finalize -->"
CAP_MARKER = "<!-- pyq-cap -->"
CAPPED_COMMENT = (
    f"It did not complete in {MAX_ATTEMPTS} attempts today, so the registry tries again "
    "tomorrow. Nothing from the failed attempts is published."
)
GAVE_UP_MARKER = "<!-- pyq-gave-up -->"
GAVE_UP_COMMENT = (
    "This run did not complete on {days} days in a row, so the registry has stopped retrying "
    "it. Nothing from the failed attempts is published. A maintainer can queue it again by "
    "setting the label pyq:queued."
)


def label_names(issue: dict[str, Any]) -> set[str]:
    """The names of an issue's labels (the API gives objects, events sometimes names)."""
    return {x if isinstance(x, str) else x["name"] for x in issue.get("labels", [])}


def state_of_labels(names: set[str]) -> str | None:
    """The issue's state: ``invalid`` whenever ``pyq:invalid`` is set (a maintainer's stop
    wins over any other state label), else the first state label present."""
    if "pyq:invalid" in names:
        return "invalid"
    return next((s for s in STATES if f"pyq:{s}" in names), None)


def plan_state(current: set[str], state: str, *, lift_invalid: bool) -> tuple[list[str], list[str]]:
    """Labels to add and to remove so that ``pyq:<state>`` is the only state label. Callers
    add before they remove, so an issue never has no state label (the sweep would take that
    for an issue no intake run processed). ``pyq:invalid`` is removed only if
    ``lift_invalid``: only intake's own validation lifts it (an author's edit that fixes the
    issue), never a run."""
    new = f"pyq:{state}"
    keep = {new} if lift_invalid else {new, "pyq:invalid"}
    remove = [f"pyq:{s}" for s in STATES if f"pyq:{s}" not in keep and f"pyq:{s}" in current]
    return ([] if new in current else [new]), remove


@dataclass(frozen=True)
class Dispatch:
    submission_id: str
    trigger: str
    os: str
    request: str | None
    idempotency_key: str
    date: str = ""  # the UTC date the key was made for


def _line(key: str, trigger: str, os: str, request: str | None, date: str, run: str) -> str:
    return (
        f"{DISPATCH_PREFIX}key={key} trigger={trigger} os={os} "
        f"request={request or '-'} date={date} run={run} -->"
    )


def dispatch_marker(d: Dispatch, run: str) -> str:
    """The marker line the caller appends once ``d`` is dispatched as run ``run``."""
    return _line(d.idempotency_key, d.trigger, d.os, d.request, d.date, run)


def final_marker(key: str, run: str, outcome: str) -> str:
    """Finalize's terminal marker: run ``run`` of ``key`` is over (``outcome`` says how)."""
    return f"{FINAL_PREFIX}key={key} run={run} outcome={outcome} -->"


_DISPATCH = re.compile(
    r"<!-- pyq-dispatch key=(\S+) trigger=(\S+) os=(\S+) request=(\S+) date=(\S+) run=(\S+) -->"
)
_FINAL = re.compile(r"<!-- pyq-final key=(\S+) run=(\S+) outcome=(\S+) -->")


def run_time(run: str) -> datetime | None:
    """The dispatch time a run id starts with (``<UTC yyyymmddTHHMMSS>-...``)."""
    try:
        return datetime.strptime(run[:15], "%Y%m%dT%H%M%S").replace(tzinfo=UTC)
    except ValueError:
        return None


@dataclass(frozen=True)
class Posted:
    """One dispatch marker line read back from an issue."""

    key: str
    trigger: str
    os: str
    request: str | None
    date: str
    run: str

    @property
    def at(self) -> datetime | None:
        return run_time(self.run)

    @property
    def line(self) -> str:
        """The marker line this was read from."""
        return _line(self.key, self.trigger, self.os, self.request, self.date, self.run)


def posted(comments: list[dict[str, Any]]) -> list[Posted]:
    """Every dispatch marker line in ``comments``, each run id once, oldest dispatch first.
    The order is the dispatch time in the run id, then the order in the comments (lines of
    one cycle share a time); a line without a readable time sorts first. So a second marker
    comment holding stale lines (a create retried after a 5xx) cannot pass for the latest."""
    seen: set[str] = set()
    out = []
    for c in comments:
        for m in _DISPATCH.finditer(str(c.get("body", ""))):
            if m.group(6) in seen:
                continue
            seen.add(m.group(6))
            req = None if m.group(4) == "-" else m.group(4)
            out.append(Posted(m.group(1), m.group(2), m.group(3), req, m.group(5), m.group(6)))
    return sorted(out, key=lambda p: (p.at is not None, p.at or datetime.min.replace(tzinfo=UTC)))


def marker_comments(comments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The marker comments among the bot's ``comments`` (normally one), oldest first."""
    return [c for c in comments if MARKERS in str(c.get("body", ""))]


def with_marker(body: str | None, line: str) -> str:
    """The marker comment's body with ``line`` appended (a new body when ``body`` is None).
    ``body`` may join the bodies of several marker comments: only dispatch lines are kept,
    each run id once, oldest first, the newest ``MAX_MARKER_LINES`` of them."""
    lines = [p.line for p in posted([{"body": body or ""}, {"body": line}])]
    return "\n".join([MARKERS, MARKERS_TEXT, "", *lines[-MAX_MARKER_LINES:]]) + "\n"


def _comment_time(c: dict[str, Any]) -> datetime | None:
    at = c.get("created_at")
    return utc(at) if at else None


def idempotency_key(
    content_hash: str, trigger: str, date: str, os: str, request: str | None, submission_id: str
) -> str:
    """``sha256(content_hash|trigger|date|os|request|submission_id)`` as hex; ``date`` is a UTC
    ISO date. The submission id keeps identical submissions on two issues apart (the content
    hash leaves out the title, so their hashes are equal)."""
    blob = "|".join((content_hash, trigger, date, os, request or "", submission_id))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _id_order(sid: str) -> tuple[int, str]:
    return (int(sid), sid) if sid.isdigit() else (1 << 62, sid)


def _req_order(req: str | None) -> int:
    if req is None:
        return -1
    return int(req) if req.isdigit() else 1 << 62


def _latest(runs: list[RunSummary], os: str, triggers: tuple[str, ...]) -> RunSummary | None:
    mine = [r for r in runs if r.os == os and r.trigger in triggers]
    return max(mine, key=lambda r: (r.finished, r.run_id), default=None)


def served(runs: list[RunSummary], os: str) -> set[str]:
    """The ``/rerun`` requests a published run on ``os`` served (held-back runs do not)."""
    return {
        r.request
        for r in runs
        if r.os == os and r.published and r.trigger in RERUN_TRIGGERS and r.request
    }


def held_back(runs: list[RunSummary], os: str, today: Any) -> list[tuple[str, str | None]]:
    """``(trigger, request)`` to dispatch again for the runs on ``os`` that the failure policy
    held back before ``today``: the latest run of the submission as submitted is retried as
    ``retry``; the latest run of each unserved ``/rerun`` request with that run's own trigger
    and request (read from its sidecar), never as the submission itself."""
    groups: dict[str | None, list[RunSummary]] = {}
    for r in runs:
        if r.os != os:
            continue
        if r.trigger in BASE_TRIGGERS:
            groups.setdefault(None, []).append(r)
        elif r.trigger in RERUN_TRIGGERS and r.request:
            groups.setdefault(r.request, []).append(r)
    done = served(runs, os)
    out: list[tuple[str, str | None]] = []
    for req in sorted(groups, key=_req_order):
        last = max(groups[req], key=lambda r: (r.finished, r.run_id))
        if last.published or last.outcome_class not in FAILURES or last.finished.date() >= today:
            continue
        if req is None:
            out.append(("retry", None))
        elif req not in done:
            out.append((last.trigger, req))
    return out


def minutes_used(runs: list[dict[str, Any]], now: datetime, cfg: RegistryConfig) -> float:
    """Minutes today's run workflows (created on ``now``'s UTC date) have used: a finished
    run counts from its start to its last update, one not finished at its job timeout
    (``cfg.per_job_minutes``), as if it were to use all of it."""
    today = utc(now).date()
    total = 0.0
    for r in runs:
        if not r.get("created_at") or utc(r["created_at"]).date() != today:
            continue
        if r.get("status") != "completed":
            total += cfg.per_job_minutes
            continue
        start = r.get("run_started_at") or r["created_at"]
        end = r.get("updated_at") or start
        total += max((utc(end) - utc(start)).total_seconds(), 0.0) / 60
    return total


def plan(
    now: datetime,
    *,
    submissions: dict[str, SubmissionInfo],
    history: dict[str, list[RunSummary]],
    issues: list[dict[str, Any]],
    cfg: RegistryConfig,
    running: int,
    in_flight_rotations: int = 0,
    running_by_author: dict[str, int] | None = None,
    in_flight_keys: set[str] | None = None,
    minutes_today: float = 0.0,
) -> list[Dispatch]:
    """The dispatches to make now. ``running`` is the number of runner jobs in flight and
    ``in_flight_rotations`` how many of them are rotations (they use today's rotation budget).
    ``running_by_author`` counts the jobs in flight per issue author (the issues' ``user``):
    no author gets more than ``cfg.max_running_per_author`` at once, and an issue whose
    author is unknown is not dispatched (the cap fails closed). A key in ``in_flight_keys``
    (see ``in_flight``) is not dispatched again while it is in flight. Issues carry the bot's
    ``comments`` when they are running or retrying. ``minutes_today`` is what today's runs
    have used of ``cfg.daily_runner_minutes`` (``minutes_used``); each new dispatch is
    counted at ``cfg.per_job_minutes``, the longest its runner job may take."""
    now = utc(now)
    today = now.date()
    midnight = datetime.combine(today, datetime.min.time(), tzinfo=now.tzinfo)
    date = today.isoformat()
    slots = cfg.max_concurrent_jobs - running
    room = max(cfg.daily_runner_minutes - minutes_today, 0.0)
    slots = min(slots, int(room // cfg.per_job_minutes))
    if slots <= 0:
        return []
    by_issue = {
        str(i["number"]): (
            state_of_labels(label_names(i)),
            utc(i["updated_at"]) if i.get("updated_at") else None,
        )
        for i in issues
    }
    order = sorted(submissions, key=_id_order)
    issue_by_id = {str(i["number"]): i for i in issues}
    out: list[Dispatch] = []
    taken: set[tuple[str, str]] = set()  # (submission, os) already given a dispatch
    keys = {r.idempotency_key for runs in history.values() for r in runs}
    authors = {str(i["number"]): author(i) for i in issues}
    flying = set(in_flight_keys or ())
    used: dict[str, int] = {}
    for who, n in (running_by_author or {}).items():
        used[who.lower()] = used.get(who.lower(), 0) + n

    def emit(s: SubmissionInfo, trigger: str, os: str, request: str | None = None) -> bool:
        content_hash = s.content_hash
        if request is not None:
            content_hash = next((r.content_hash for r in s.reruns if r.request == request), "")
            if not content_hash:
                return False
        key = idempotency_key(content_hash, trigger, date, os, request, s.id)
        if (s.id, os) in taken or key in keys or key in flying:
            return False
        who = authors.get(s.id, "")
        if not who or used.get(who, 0) >= cfg.max_running_per_author:
            return False
        taken.add((s.id, os))
        used[who] = used.get(who, 0) + 1
        out.append(Dispatch(s.id, trigger, os, request, key, date))
        return True

    def state_of(sid: str) -> str | None:
        return by_issue.get(sid, (None, None))[0]

    def eligible(sid: str) -> bool:
        """The issue exists, is neither running nor invalid, and is not a run the reaper or
        finalize gave up on today (that one waits for the next UTC day, timed from its
        latest cap marker, so a comment cannot postpone it)."""
        st = state_of(sid)
        if st in (None, "running", "invalid"):
            return False
        if st != "retrying":
            return True
        issue = issue_by_id[sid]
        if _gave_up(issue):
            return False
        capped = _capped_at(issue) or by_issue[sid][1] or midnight
        return capped < midnight

    # 1. new submissions, then /rerun requests
    for sid in order:
        s = submissions[sid]
        if state_of(sid) == "queued":
            for os in s.os:
                if _latest(history.get(sid, []), os, BASE_TRIGGERS) is None:
                    emit(s, "new", os)
    for sid in order:
        s = submissions[sid]
        if not eligible(sid):
            continue
        for os in s.os:
            done = served(history.get(sid, []), os)
            for req in sorted(s.reruns, key=lambda r: int(r.request)):
                if req.request not in done:
                    emit(s, "rerun", os, req.request)
                    break

    # 2. retries: held-back failures the next UTC day, and runs the reaper gave up on
    for sid in order:
        s = submissions[sid]
        if not eligible(sid):
            continue
        runs_all = history.get(sid, [])
        for os in s.os:
            for trigger, request in held_back(runs_all, os, today):
                emit(s, trigger, os, request)
        if state_of(sid) == "retrying":
            stuck = _stuck_runs(issue_by_id[sid])
            for os in s.os if not stuck else sorted(stuck):
                trigger, request, since = stuck.get(os, ("retry", None, None))
                if request is not None and not any(r.request == request for r in s.reruns):
                    trigger, request = "retry", None
                if request is not None and request in served(runs_all, os):
                    continue  # that rerun request is served
                base = [r for r in runs_all if r.os == os and r.trigger in BASE_TRIGGERS]
                if (
                    request is None
                    and since is not None
                    and any(r.finished.date().isoformat() >= since for r in base)
                ):
                    continue  # the run finished after it was dispatched
                emit(s, trigger, os, request)

    # 3. rotation: unpinned, last current run on that OS older than the period, oldest first
    spent = sum(
        1
        for runs in history.values()
        for r in runs
        if r.trigger == "rotation" and r.finished.date() == today
    )
    budget = cfg.rotation_daily_budget - spent - in_flight_rotations
    cutoff = now - timedelta(days=cfg.rotation_period_days)
    due: list[tuple[datetime, tuple[int, str], str, int, str]] = []
    for sid in order:
        s = submissions[sid]
        if s.fully_pinned or not eligible(sid):
            continue
        for idx, os in enumerate(s.os):
            last = _latest(history.get(sid, []), os, CURRENT_TRIGGERS)
            if last is not None and last.finished < cutoff:  # never-run: new/retry's job
                due.append((last.finished, _id_order(sid), sid, idx, os))
    for _, _, sid, _, os in sorted(due):
        if budget <= 0:
            break
        if emit(submissions[sid], "rotation", os):
            budget -= 1

    return out[:slots]


def _same_request(a: RunSummary, b: RunSummary) -> bool:
    """Whether ``a`` and ``b`` ran the same thing: both the submission as submitted, or both
    the same ``/rerun`` request (its own immutable request file)."""
    return (a.trigger in RERUN_TRIGGERS) == (b.trigger in RERUN_TRIGGERS) and a.request == b.request


def publish_decision(prior: list[RunSummary], run: RunSummary) -> Literal["publish", "pending"]:
    """The failure policy for a finished run, given the submission's earlier runs.

    A run that could not install or fetch is published only if the previous run of the same
    request (the submission as submitted, or one ``/rerun`` request) on the same OS, on an
    earlier UTC date, failed the same way; otherwise it is held back as pending. A run of
    the base submission never reproduces a rerun's failure, nor the other way round.
    """
    if run.outcome_class not in FAILURES:
        return "publish"
    earlier = [
        r
        for r in prior
        if r.os == run.os
        and _same_request(r, run)
        and r.run_id != run.run_id
        and r.finished.date() < run.finished.date()
    ]
    last = max(earlier, key=lambda r: (r.finished, r.run_id), default=None)
    return "publish" if last is not None and last.outcome_class == run.outcome_class else "pending"


# --------------------------------------------------------------------------- reaper


def latest_dispatches(issue: dict[str, Any]) -> dict[str, Posted]:
    """OS -> the marker of the latest dispatch group on the issue (the markers sharing the
    last marker's date); empty if there is none. The caller passes only the bot's comments."""
    ps = posted(issue.get("comments", []))
    if not ps:
        return {}
    last_date = ps[-1].date
    return {p.os: p for p in ps if p.date == last_date}


def _stuck_runs(issue: dict[str, Any]) -> dict[str, tuple[str, str | None, str]]:
    """OS -> (trigger, request, dispatch date) of the latest dispatch group on the issue."""
    return {os: (p.trigger, p.request, p.date) for os, p in latest_dispatches(issue).items()}


@dataclass(frozen=True)
class InFlight:
    """A dispatched run that may still be using a runner."""

    issue: int
    key: str
    trigger: str
    os: str


def in_flight(
    comments: list[dict[str, Any]], *, now: datetime, window: timedelta, committed: set[str]
) -> list[InFlight]:
    """The runs in flight, whatever the issues' labels: one per key of a dispatch marker line
    whose dispatch time (in its run id) is within ``window`` (``runflow.in_flight_window``),
    whose key has no record or pending record yet, and whose run has no terminal marker.
    ``comments`` are the bot's comments updated within the window (with ``issue_number``); a
    key dispatched twice (a requeue) is one job."""
    since = utc(now) - window
    finals = {m.group(2) for c in comments for m in _FINAL.finditer(str(c.get("body", "")))}
    out: dict[str, InFlight] = {}
    for c in comments:
        for p in posted([c]):
            at = p.at
            if at is None or at < since or p.key in committed or p.run in finals:
                continue
            out.setdefault(p.key, InFlight(int(c.get("issue_number") or 0), p.key, p.trigger, p.os))
    return list(out.values())


def run_id(now: datetime, os: str, key: str) -> str:
    """``<UTC yyyymmddTHHMMSS>-<os>-<6 hex of the idempotency key>``."""
    return f"{utc(now):%Y%m%dT%H%M%S}-{os}-{key[:6]}"


def attempts(issue: dict[str, Any]) -> int:
    """Attempt markers posted since the first dispatch of the latest key not seen before;
    with no dispatch marker, those after the latest cap marker. An attempt comment without a
    time counts (the count fails closed, towards the cap)."""
    comments = issue.get("comments", [])
    seen: set[str] = set()
    start: datetime | None = None
    for p in posted(comments):
        if p.key not in seen:
            seen.add(p.key)
            start = p.at
    bodies = [str(c.get("body", "")) for c in comments]
    if not seen:
        first = max((i for i, b in enumerate(bodies) if CAP_MARKER in b), default=-1) + 1
        return sum(ATTEMPT_PREFIX in b for b in bodies[first:])
    count = 0
    for c, b in zip(comments, bodies, strict=True):
        t = _comment_time(c)
        if ATTEMPT_PREFIX in b and (start is None or t is None or t >= start):
            count += 1
    return count


def author(issue: dict[str, Any]) -> str:
    """The issue author's login, lower-cased ("" if unknown)."""
    return str((issue.get("user") or {}).get("login") or "").lower()


def _dispatched_at(issue: dict[str, Any]) -> datetime:
    """When the latest run was dispatched: the newest dispatch time of the marker lines, else
    (no marker, or no readable time) the issue's ``updated_at``."""
    times = [t for p in posted(issue.get("comments", [])) if (t := p.at) is not None]
    return max(times) if times else utc(issue["updated_at"])


def _capped_at(issue: dict[str, Any]) -> datetime | None:
    """When the run was last capped: the ``created_at`` of the latest cap marker comment."""
    times = [
        t
        for c in issue.get("comments", [])
        if CAP_MARKER in str(c.get("body", "")) and (t := _comment_time(c)) is not None
    ]
    return max(times, default=None)


def _gave_up(issue: dict[str, Any]) -> bool:
    """A give-up comment after the latest dispatch (a later dispatch, made by hand, ends it).
    A give-up comment without a time counts as the latest."""
    comments = issue.get("comments", [])
    gave = [c for c in comments if GAVE_UP_MARKER in str(c.get("body", ""))]
    if not gave:
        return False
    times = [_comment_time(c) for c in gave]
    if any(t is None for t in times):
        return True
    dispatched = [t for p in posted(comments) if (t := p.at) is not None]
    return not dispatched or max(t for t in times if t is not None) > max(dispatched)


def give_up(comments: list[dict[str, Any]], today: Any, limit: int) -> bool:
    """Whether capping the run today makes ``limit`` capped UTC days in a row: a
    ``CAP_MARKER`` comment on each of the ``limit - 1`` days before ``today``."""
    days = {
        utc(c["created_at"]).date()
        for c in comments
        if CAP_MARKER in str(c.get("body", "")) and c.get("created_at")
    }
    return all(today - timedelta(days=k) in days for k in range(1, limit))


def reap(issues_running: list[dict[str, Any]], now: datetime) -> tuple[list[str], list[str]]:
    """Submission ids stuck as running for over ``STUCK_HOURS``: those to requeue (fewer
    than ``MAX_ATTEMPTS`` attempts so far) and those to cap.

    A run is timed from the dispatch time in its latest marker line (a stray comment does not
    delay it); the issue's ``updated_at`` stands in when there is no marker with a time. The
    caller requeues each of the first (``pyq:queued``) with one ``ATTEMPT_MARKER`` comment,
    which is what counts the attempts; for the second it sets ``pyq:retrying`` and posts
    ``CAPPED_COMMENT`` and ``CAP_MARKER``, and ``plan`` dispatches them the next UTC day.
    ``issues_running`` carry ``number``, ``updated_at`` and ``comments`` (the bot's, with
    ``body`` and ``created_at``, oldest first).
    """
    limit = utc(now) - timedelta(hours=STUCK_HOURS)
    stuck = sorted(
        (i for i in issues_running if _dispatched_at(i) < limit),
        key=lambda i: _id_order(str(i["number"])),
    )
    requeue = [str(i["number"]) for i in stuck if attempts(i) < MAX_ATTEMPTS]
    cap = [str(i["number"]) for i in stuck if attempts(i) >= MAX_ATTEMPTS]
    return requeue, cap
