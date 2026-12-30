"""Command line for the workflows: ``python -m pyq_registry <command> [options]``.

Each command is a thin wrapper around the package's logic. Inputs come from files and the
environment, never from command-line strings built from issue text: the event is read from
``GITHUB_EVENT_PATH``, dispatch inputs from ``PYQ_*`` variables (the workflow sets them with
``env:``), and the GitHub client takes ``GITHUB_TOKEN``, ``GITHUB_REPOSITORY`` and
``GITHUB_API_URL``. Commands that change files never write to GitHub, so a workflow can push
the files first and only then apply (``intake``/``intake-apply``, ``commit``/``commit-apply``).
``--help`` lists the commands.

Exit codes: 0 done, 1 refused (a check failed), 2 usage (missing or bad inputs), 75 an
infrastructure failure (GitHub unreachable or rate limited; retry later).
"""

from __future__ import annotations

import argparse
import functools
import json
import os
import sys
from collections.abc import Callable, Mapping
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .schedule import label_names, plan_state, state_of_labels
from .state import utc

EXIT_REFUSED = 1
EXIT_USAGE = 2
EXIT_TEMPFAIL = 75
SWEEP_MIN_AGE = timedelta(minutes=10)  # younger issues may still have their own run queued
SWEEP_MAX = 20
SCHEDULED_WORKFLOWS = ("scheduler.yml", "site.yml", "noise.yml")  # GitHub's 60-day rule
REAPER_TEXT = "The run did not report back within 7 hours."
FINALIZE_TEXT = "The run on {os} (run `{run}`) did not complete ({why})."
REQUEUED_TEXT = "It is queued again. Nothing from the unfinished run is published."


class Usage(Exception):
    """Missing or bad inputs: exit code 2."""


def _say(text: object, *, err: bool = False) -> None:
    """One line of output; whitespace is collapsed so that no line can start a workflow
    command (``::...``) from text that came from elsewhere."""
    line = " ".join(str(text).split())
    print(line, file=sys.stderr if err else sys.stdout)


class Ctx:
    def __init__(self, args, env, gh, now, refs) -> None:
        self.args = args
        self.env: Mapping[str, str] = env
        self._gh = gh
        self.now: datetime = now
        self.refs = refs

    @property
    def gh(self):
        if self._gh is None:
            from .github import GitHub

            self._gh = GitHub(self.env.get("GITHUB_REPOSITORY") or None)
        return self._gh

    @property
    def repo(self) -> Path:
        return Path(self.args.repo)

    @functools.cached_property
    def cfg(self):
        from .config import load

        return load(self.args.config)

    @property
    def ref(self) -> str:
        return self.env.get("PYQ_REF") or self.env.get("GITHUB_REF_NAME") or "main"

    @property
    def bot(self) -> str:
        from .github import BOT_LOGIN_ENV, DEFAULT_BOT_LOGIN

        return self.env.get(BOT_LOGIN_ENV) or DEFAULT_BOT_LOGIN

    def event(self) -> dict[str, Any]:
        path = self.env.get("GITHUB_EVENT_PATH")
        if not path:
            raise Usage("GITHUB_EVENT_PATH is not set: the event must come from a file")
        try:
            event = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            raise Usage(f"cannot read the event file: {type(e).__name__}") from None
        if not isinstance(event, dict):
            raise Usage("the event file does not hold a JSON object")
        return event

    def bot_comments(self, issue: int) -> list[dict[str, Any]]:
        from .github import is_bot

        return [c for c in self.gh.list_comments(issue) if is_bot(c, self.bot)]


# ------------------------------------------------------------------ helpers


def _set_state(gh, number: int, labels: set[str], state: str) -> set[str]:
    """Make ``pyq:<state>`` the state label (``schedule.plan_state``; a run never lifts
    ``pyq:invalid``); returns the new label set."""
    add, remove = plan_state(labels, state, lift_invalid=False)
    if add:
        gh.add_labels(number, add)
    for old in remove:
        gh.remove_label(number, old)
    return (labels - set(remove)) | set(add)


def _settle(ctx: Ctx, n: int, labels: set[str], bots: list[dict[str, Any]]) -> bool:
    """Close the running issue ``n`` once every run of its latest dispatch has a record: done,
    or queued again if it asks for an operating system that has never run (the scheduler had
    no free slot for it). False while a run is still out. ``labels`` and the bot's comments
    ``bots`` are read in that order: a dispatch made in between shows in the comments if it
    shows in the labels, so a new run in flight is never taken for done."""
    from . import runflow, state

    runs = state.load_history(ctx.repo, str(n)).get(str(n), [])
    if not runflow.all_done(bots, {r.idempotency_key for r in runs}):
        return False
    submission = state.load_submissions(ctx.repo).get(str(n))
    ran = {r.os for r in runs if r.trigger in state.BASE_TRIGGERS}
    waiting = sorted(set(submission.os) - ran) if submission is not None else []
    _set_state(ctx.gh, n, labels, "queued" if waiting else "done")
    _say(f"issue {n}: queued for {', '.join(waiting)}" if waiting else f"issue {n}: done")
    return True


def _lost(issue: dict[str, Any], labels: set[str], now: datetime) -> bool:
    """An open submission with no state label, older than ``SWEEP_MIN_AGE``: one no intake
    run processed."""
    return (
        issue.get("state", "open") == "open"
        and state_of_labels(labels) is None
        and utc(issue["created_at"]) <= now - SWEEP_MIN_AGE
    )


def _github_output(env: Mapping[str, str], key: str, value: str) -> None:
    path = env.get("GITHUB_OUTPUT")
    if path and "\n" not in value:
        with open(path, "a", encoding="utf-8", newline="\n") as f:
            f.write(f"{key}={value}\n")


def _save_results(path: Path, results: list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps([asdict(r) for r in results], indent=2), encoding="utf-8")


def _load_results(path: Path) -> list:
    from .intake import IntakeResult

    try:
        return [IntakeResult(**d) for d in json.loads(Path(path).read_text(encoding="utf-8"))]
    except (OSError, ValueError, TypeError) as e:
        raise Usage(f"cannot read the results file: {type(e).__name__}") from None


def _dispatch(ctx: Ctx, workflow: str, inputs: dict[str, str]) -> bool:
    from .github import GitHubError

    try:
        ctx.gh.dispatch_workflow(workflow, ctx.ref, inputs)
    except GitHubError as e:
        _say(f"::warning::could not dispatch {workflow}: {e}")
        return False
    return True


def _dispatch_run(ctx: Ctx, d, rid: str) -> bool:
    """Dispatch ``run.yml`` for ``schedule.Dispatch`` ``d`` as run ``rid``."""
    inputs = {"submission_id": d.submission_id, "run_id": rid, "trigger": d.trigger,
              "os": d.os, "request": d.request or "", "key": d.idempotency_key}  # fmt: skip
    return _dispatch(ctx, "run.yml", inputs)


# ------------------------------------------------------------------ intake and /rerun


def _intake(ctx: Ctx) -> int:
    from . import intake

    event = ctx.event()
    name = ctx.env.get("GITHUB_EVENT_NAME", "")
    if name == "workflow_dispatch":
        results = _sweep(ctx)
    elif name in ("issues", "issue_comment"):
        prepare = intake.prepare if name == "issues" else intake.prepare_rerun
        results = [prepare(event, ctx.gh, repo_root=ctx.repo, cfg=ctx.cfg, now=ctx.now)]
    else:
        raise Usage(f"intake handles issues, issue_comment and workflow_dispatch, not {name!r}")
    _save_results(Path(ctx.args.result), results)
    for r in results:
        _say(f"issue {r.issue}: {r.status}")
    return 0


def _sweep(ctx: Ctx) -> list:
    """Open submissions with no state label, older than ``SWEEP_MIN_AGE``: intake runs that
    GitHub dropped (a concurrency group keeps only one pending run) or whose apply step
    failed after the snapshot was pushed (then the snapshot exists and only the label and a
    missing status comment are redone: an existing status comment is merged into, never
    overwritten)."""
    from . import comments, intake
    from .resolve import load_snapshot

    cfg = ctx.cfg
    out = []
    for issue in ctx.gh.list_issues(labels=[intake.SUBMISSION_LABEL], state="open"):
        if not _lost(issue, label_names(issue), ctx.now):
            continue
        if len(out) >= SWEEP_MAX:
            break
        n = int(issue["number"])
        try:
            if (ctx.repo / "submissions" / f"{n}.json").exists():
                body = comments.accepted(load_snapshot(ctx.repo, str(n)),
                                         rotation_days=cfg.rotation_period_days)  # fmt: skip
                out.append(intake.IntakeResult("accepted", body, ["pyq:queued"], [], n, "merge"))
            else:
                out.append(intake.prepare({"action": "opened", "issue": issue}, ctx.gh,
                                          repo_root=ctx.repo, cfg=cfg, now=ctx.now))  # fmt: skip
        except Exception as e:  # one broken issue must not hold up the others
            _say(f"::warning::issue {n} could not be processed: {type(e).__name__}")
    return out


def _apply(ctx: Ctx) -> int:
    from . import intake
    from .github import GitHubError

    results = _load_results(Path(ctx.args.result))
    for r in results:
        intake.apply(r, ctx.gh)
    if any(r.status == "accepted" for r in results):
        for wf in SCHEDULED_WORKFLOWS:  # keep the cron workflows enabled (60-day rule)
            try:
                ctx.gh.enable_workflow(wf)
            except GitHubError as e:
                _say(f"::warning::could not enable {wf}: {e}")
        _dispatch(ctx, "scheduler.yml", {})
    return 0


# ------------------------------------------------------------------ reaper and scheduler


def _requeue(ctx: Ctx, n: int, labels: set[str], what: str, markers: list[str]) -> None:
    """Requeue issue ``n``: ``pyq:queued`` and one comment saying ``what`` happened, with the
    attempt marker (and finalize's terminal marker) in ``markers``."""
    _set_state(ctx.gh, n, labels, "queued")
    ctx.gh.create_comment(n, "\n".join([*markers, f"{what} {REQUEUED_TEXT}"]))
    _say(f"requeued {n}")


def _cap(
    ctx: Ctx,
    n: int,
    labels: set[str],
    bots: list[dict[str, Any]],
    what: str,
    run: tuple[str, str] | None = None,
) -> None:
    """Give up for today (``pyq:retrying``; the scheduler tries again the next UTC day), or
    for good after ``max_capped_days`` capped days in a row (the give-up marker stops the
    scheduler until someone queues the issue by hand). ``what`` says what happened to the
    last attempt; ``run`` is finalize's (key, run id), for its terminal marker."""
    from . import schedule

    cfg = ctx.cfg
    _set_state(ctx.gh, n, labels, "retrying")
    stop = schedule.give_up(bots, ctx.now.astimezone(UTC).date(), cfg.max_capped_days)
    tail = [schedule.CAP_MARKER]
    if stop:
        tail.append(schedule.GAVE_UP_MARKER)
    if run is not None:
        tail.append(schedule.final_marker(*run, "gave-up" if stop else "capped"))
    if stop:
        text = schedule.GAVE_UP_COMMENT.format(days=cfg.max_capped_days)
        ctx.gh.create_comment(n, "\n".join([f"{what} {text}", "", *tail]))
        _say(f"stopped retrying {n}")
    else:
        ctx.gh.create_comment(n, "\n".join([f"{what} {schedule.CAPPED_COMMENT}", "", *tail]))
        _say(f"gave up on {n} for today")


def _read_comments(ctx: Ctx, issue: dict[str, Any]) -> bool:
    """Give ``issue`` the bot's ``comments``; False (with a warning) if they cannot all be
    listed (``GitHubTruncated``: a spammed issue), so that one issue does not stop the reaper
    or the scheduler for every other issue."""
    from .github import GitHubTruncated

    try:
        issue["comments"] = ctx.bot_comments(int(issue["number"]))
    except GitHubTruncated:
        _say(f"::warning::issue {issue['number']} has too many comments to read; skipped")
        return False
    return True


def _reap(ctx: Ctx) -> int:
    from . import schedule

    gh = ctx.gh
    # an issue a maintainer stopped (pyq:invalid added) is not requeued, whatever else it has
    running = [
        i
        for i in gh.list_issues(labels=["pyq:running"], state="all")
        if state_of_labels(label_names(i)) == "running" and _read_comments(ctx, i)
    ]
    by_id = {str(i["number"]): i for i in running}
    requeue, cap = schedule.reap(running, ctx.now)
    for sid in requeue:
        _requeue(ctx, int(sid), label_names(by_id[sid]), REAPER_TEXT, [schedule.ATTEMPT_MARKER])
    for sid in cap:
        _cap(ctx, int(sid), label_names(by_id[sid]), by_id[sid]["comments"], REAPER_TEXT)
    return 0


def _finalize(ctx: Ctx) -> int:
    """The run workflow's last job, when a job failed or was cancelled. It acts only on its
    own run, on a ``pyq:running`` issue:

    - its key already has a record or pending record of this submission (a failure after
      the push, or a commit refused because another run of the key was committed first):
      close the issue if every run of the latest dispatch has one (``_settle``), else do
      nothing;
    - its run is not the latest dispatch on its OS (a late finalize): do nothing;
    - otherwise requeue at once instead of waiting for the reaper, or cap. The comment says
      which job did not complete (``needs.<job>.result``, passed in as ``PYQ_RESULT_*``) and
      carries the run's terminal marker, so ``in_flight`` stops counting the run at once
      and the scheduler can dispatch it again in its next cycle.

    A maintainer cancelling a run by hand looks the same as a failure here (nothing in the
    event says who cancelled), so it is requeued; to stop a submission, add ``pyq:invalid``
    first (and lock the issue): an invalid issue is never requeued or marked done here."""
    from . import runflow, schedule, state
    from .resolve import NOISE_ID

    d, problems = runflow.dispatch_from_env(ctx.env)
    if d is None:
        raise Usage("; ".join(problems))
    if d.submission_id == NOISE_ID or not d.submission_id.isdigit():
        _say(f"finalize: {d.submission_id} has no issue")
        return 0
    n, gh = int(d.submission_id), ctx.gh
    labels = label_names(gh.get_issue(n))  # labels first, then comments
    if state_of_labels(labels) != "running":
        _say(f"finalize: issue {n} is not running; nothing to do")
        return 0
    bots = ctx.bot_comments(n)
    runs = state.load_history(ctx.repo, d.submission_id).get(d.submission_id, [])
    keys = {r.idempotency_key for r in runs}
    if d.key in keys:  # this key was committed: the failure came after the push
        if not _settle(ctx, n, labels, bots):
            _say(f"finalize: run {d.run_id} was committed; other runs are still out")
        return 0
    latest = schedule.latest_dispatches({"number": n, "comments": bots}).get(d.os)
    if latest is None or latest.key != d.key or latest.run != d.run_id:
        _say(f"finalize: run {d.run_id} is not the latest dispatch on {d.os}; nothing to do")
        return 0
    what = FINALIZE_TEXT.format(os=d.os, run=d.run_id, why=runflow.unfinished(ctx.env))
    if schedule.attempts({"number": n, "comments": bots}) < schedule.MAX_ATTEMPTS:
        final = schedule.final_marker(d.key, d.run_id, "requeued")
        _requeue(ctx, n, labels, what, [schedule.FINALIZE_ATTEMPT_MARKER, final])
    else:
        _cap(ctx, n, labels, bots, what, (d.key, d.run_id))
    return 0


def _post_marker(ctx: Ctx, n: int, line: str, cache: dict[int, list[dict[str, Any]]]) -> None:
    """Append ``line`` to issue ``n``'s marker comment by editing it (no notification), or
    post the comment if the issue has none yet. ``cache`` holds the bot's comments by issue
    and is kept current, so several dispatches of one issue in a cycle all land.

    A second marker comment (a create retried after a 5xx that had in fact succeeded) is
    merged into the first one and then deleted; if the delete fails it stays, harmless,
    since readers drop repeated lines and order them by dispatch time."""
    from . import schedule
    from .github import GitHubError

    if n not in cache:
        cache[n] = ctx.bot_comments(n)
    found = schedule.marker_comments(cache[n])
    if not found:
        cache[n].append(ctx.gh.create_comment(n, schedule.with_marker(None, line)))
        return
    first, extra = found[0], found[1:]
    body = schedule.with_marker("\n".join(str(c.get("body", "")) for c in found), line)
    ctx.gh.update_comment(first["id"], body)
    first["body"] = body
    for c in extra:
        try:
            ctx.gh.delete_comment(c["id"])
        except GitHubError as e:
            _say(f"::warning::could not delete a duplicate marker comment on {n}: {e}")
            continue
        cache[n].remove(c)


def _schedule(ctx: Ctx) -> int:
    from . import runflow, schedule, state
    from .github import GitHubTruncated, is_bot
    from .intake import SUBMISSION_LABEL

    gh, cfg = ctx.gh, ctx.cfg
    issues = gh.list_issues(labels=[SUBMISSION_LABEL], state="all")
    labels = {int(i["number"]): label_names(i) for i in issues}
    authors = {int(i["number"]): schedule.author(i) for i in issues}
    # Running and retrying issues need the bot's comments; one whose comments cannot all be
    # listed is left out of the plan (it is not dispatched), not fatal for everyone.
    plannable = []
    cache: dict[int, list[dict[str, Any]]] = {}
    for issue in issues:
        n = int(issue["number"])
        if state_of_labels(labels[n]) in ("running", "retrying"):
            if not _read_comments(ctx, issue):
                continue
            cache[n] = issue["comments"]
        else:
            issue["comments"] = []
        plannable.append(issue)
    # Runs in flight, whatever the labels say (a finalize may have requeued an issue while
    # another OS of it still runs): recent dispatch markers whose key has no record yet and
    # whose run has no terminal marker.
    history = state.load_history(ctx.repo)
    committed = {r.idempotency_key for runs in history.values() for r in runs}
    window = runflow.in_flight_window(cfg)
    recent = [c for c in gh.list_repo_comments(since=ctx.now - window) if is_bot(c, ctx.bot)]
    flying = schedule.in_flight(recent, now=ctx.now, window=window, committed=committed)
    by_author: dict[str, int] = {}
    for f in flying:
        who = authors.get(f.issue, "")
        by_author[who] = by_author.get(who, 0) + 1
    plan = schedule.plan(
        ctx.now,
        submissions=state.load_submissions(ctx.repo),
        history=history,
        issues=plannable,
        cfg=cfg,
        running=len(flying),
        in_flight_rotations=sum(1 for f in flying if f.trigger == "rotation"),
        running_by_author=by_author,
        in_flight_keys={f.key for f in flying},
        minutes_today=schedule.minutes_used(
            gh.list_workflow_runs("run.yml", ctx.now), ctx.now, cfg
        ),
    )
    failed = 0
    for d in plan:
        rid = schedule.run_id(ctx.now, d.os, d.idempotency_key)
        # The marker and the label come first, so a dispatched run always has its marker.
        # If the dispatch then fails, the reaper finds the marker and treats it as stuck.
        n = int(d.submission_id)
        try:
            _post_marker(ctx, n, schedule.dispatch_marker(d, rid), cache)
        except GitHubTruncated:
            _say(f"::warning::issue {n} has too many comments to read; not dispatched")
            continue
        if state_of_labels(labels.get(n, set())) != "running":
            labels[n] = _set_state(gh, n, labels.get(n, set()), "running")
        if not _dispatch_run(ctx, d, rid):
            failed += 1
            continue
        _say(f"dispatched {d.submission_id} ({d.trigger}, {d.os}) as {rid}")
    lost = [i for i in issues if _lost(i, labels[int(i["number"])], ctx.now)]
    if lost:
        _say(f"{len(lost)} submission(s) were never processed: dispatching intake")
        _dispatch(ctx, "intake.yml", {})
    return EXIT_REFUSED if failed else 0


# ------------------------------------------------------------------ the run workflow


def _resolve(ctx: Ctx) -> int:
    from pyquivalent.submission import SubmissionError

    from . import resolve

    sid = ctx.env.get("PYQ_SUBMISSION_ID", "")
    request = ctx.env.get("PYQ_REQUEST", "") or None
    try:
        sub = resolve.load_dispatched(ctx.repo, sid, request)
    except (ValueError, OSError, KeyError, TypeError, SubmissionError) as e:
        raise Usage(f"cannot load submission {sid[:40]!r}: {type(e).__name__}") from None
    refs = ctx.refs or resolve.GitHubRefs(
        api=ctx.env.get("GITHUB_API_URL") or resolve.DEFAULT_API,
        token=ctx.env.get("GITHUB_TOKEN") or None,
    )
    try:
        new, entries = resolve.resolve_submission(sub, refs)
    except resolve.ResolveError as e:
        _say(f"::error::resolving git references failed: {e}")
        return EXIT_TEMPFAIL
    meta = {"submission_id": sid, "request": request, "resolved_at": ctx.now.isoformat()}
    resolve.write_outputs(Path(ctx.args.out), new, entries, meta)
    _github_output(ctx.env, "content_hash", new.content_hash())
    _say(f"resolved {len(entries)} git reference(s); content hash {new.content_hash()}")
    return 0


def _size_check(ctx: Ctx) -> int:
    from . import commit, runflow

    a = ctx.args
    limit = ctx.cfg.max_raw_artifact_mb * 2**20 if a.kind == "raw" else commit.MAX_TOTAL_BYTES
    if a.dir:
        total, problems = runflow.check_tree(Path(a.dir), limit)
    else:
        run = ctx.env.get("GITHUB_RUN_ID", "")
        if not run.isdigit():
            raise Usage("GITHUB_RUN_ID is not set")
        found = [x for x in ctx.gh.list_run_artifacts(run) if x.get("name") == a.artifact]
        if len(found) != 1 or found[0].get("expired"):
            total, problems = 0, [f"artifact {a.artifact} not found (or expired)"]
        else:
            total = int(found[0].get("size_in_bytes") or 0)
            problems = [] if total <= limit else [f"{total:,} bytes, over {limit:,}"]
    for p in problems:
        _say(f"::error::size check: {p}")
    if not problems:
        _say(f"size check: {total:,} bytes (limit {limit:,})")
    return EXIT_REFUSED if problems else 0


def _stamp(ctx: Ctx) -> int:
    from pyquivalent.record import dumps

    from . import commit, runflow

    d, problems = runflow.dispatch_from_env(ctx.env)
    if d is None:
        raise Usage("; ".join(problems))
    path = Path(ctx.args.out) / "record.json"
    _, record = commit.read_record(path, problems)
    if not problems:
        problems = runflow.stamp(
            record, d, ctx.env.get("PYQ_CONTENT_HASH", ""), sides_isolated=ctx.cfg.sides_isolated
        )
    if problems:
        for p in problems:
            _say(f"::error::stamp: {p}")
        return EXIT_REFUSED
    path.write_text(dumps(record) + "\n", encoding="utf-8", newline="\n")
    _say(f"stamped run {d.run_id} of submission {d.submission_id} ({d.trigger}, {d.os})")
    return 0


def _recheck(ctx: Ctx, d) -> list[str]:
    """``stamp``'s checks again, in the commit job, against its own trusted inputs."""
    from pyquivalent.submission import SubmissionError

    from . import commit, resolve, runflow

    problems: list[str] = []
    _, record = commit.read_record(Path(ctx.args.artifact) / "record.json", problems)
    if problems:
        return problems
    try:
        snap = resolve.load_dispatched(ctx.repo, d.submission_id, d.request)
        normalized = (record.get("submission") or {}).get("normalized")
        snapshot_hash = resolve.pinned_like(snap, normalized).content_hash()
    except resolve.PinMismatch as e:
        return [str(e)]
    except (OSError, ValueError, KeyError, TypeError, AttributeError, SubmissionError):
        snapshot_hash = None
    return runflow.verify_for_commit(
        record,
        d,
        content_hash=ctx.env.get("PYQ_CONTENT_HASH", ""),
        snapshot_hash=snapshot_hash,
        sides_isolated=ctx.cfg.sides_isolated,
        now=ctx.now,
    )


def _commit(ctx: Ctx) -> int:
    from . import commit, runflow
    from .commit import PlaceResult

    d, problems = runflow.dispatch_from_env(ctx.env)
    if d is None:
        raise Usage("; ".join(problems))
    sid, rid, os_name = d.submission_id, d.run_id, d.os
    problems = _recheck(ctx, d)
    if problems:
        res = PlaceResult(problems=problems)
    else:
        res = commit.place(Path(ctx.args.artifact), ctx.repo, submission_id=sid, run_id=rid,
                           cfg=ctx.cfg, request=d.request)  # fmt: skip
    doc = {
        "submission_id": sid,
        "run_id": rid,
        "os": os_name,
        "trigger": d.trigger,
        "request": d.request,
        "published": res.published,
        "comment": res.comment,
        "paths": [p.relative_to(ctx.repo).as_posix() for p in res.paths],
        "problems": res.problems,
    }
    out = Path(ctx.args.result)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(doc, indent=2), encoding="utf-8")
    if res.problems:
        for p in res.problems:
            _say(f"::error::commit: {p}")
        return EXIT_REFUSED
    where = "published" if res.published else "held back (pending)"
    _say(f"committed run {rid}: {where}, {len(res.paths)} file(s)")
    return 0


def _commit_apply(ctx: Ctx) -> int:
    from . import comments, runflow
    from .resolve import NOISE_ID

    try:
        doc = json.loads(Path(ctx.args.result).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise Usage(f"cannot read the commit result: {type(e).__name__}") from None
    if doc.get("problems"):
        raise Usage("the commit result has problems: nothing to apply")
    sid, os_name = str(doc["submission_id"]), str(doc["os"])
    if sid != NOISE_ID:
        if not sid.isdigit() or os_name not in runflow.OSES:
            raise Usage("the commit result names no issue")
        n, gh = int(sid), ctx.gh
        labels = label_names(gh.get_issue(n))  # labels before comments: see _settle
        bots = ctx.bot_comments(n)
        md = runflow.results_md(
            os_name, bool(doc["published"]), str(doc["comment"]), runflow.site_url(ctx.env)
        )
        status = next((c for c in bots if comments.MARKER in str(c.get("body", ""))), None)
        if status is not None:
            body = comments.with_os_results(status["body"], os_name, md)
            if doc.get("trigger") == "rerun" and doc.get("published"):
                body = comments.with_rerun_ran(body, str(doc.get("request") or ""))
            gh.update_comment(status["id"], body)
        else:
            gh.create_comment(n, comments.with_os_results(comments.MARKER + "\n", os_name, md))
        if state_of_labels(labels) == "running":
            _settle(ctx, n, labels, bots)
        # The run's slot is free: what waits for one need not wait for the scheduler's cron,
        # which GitHub often starts hours late.
        _dispatch(ctx, "scheduler.yml", {})
    _dispatch(ctx, "site.yml", {})
    return 0


# ------------------------------------------------------------------ site and noise


def _site(ctx: Ctx) -> int:
    from . import runflow
    from .site import build

    url = ctx.args.site_url if ctx.args.site_url is not None else runflow.site_url(ctx.env)
    report = build(ctx.repo, Path(ctx.args.out), site_url=url, now=ctx.now)
    for w in report.warnings:
        _say(f"warning: {w}", err=True)
    _say(f"built {report.pages} pages into {ctx.args.out}")
    return 0


def _noise_report(ctx: Ctx) -> int:
    from pyquivalent.submission import load_submission

    from . import noise, schedule, state
    from .github import GitHubTruncated
    from .resolve import NOISE_FILE, NOISE_ID

    gh = ctx.gh
    runs = state.load_history(ctx.repo, NOISE_ID).get(NOISE_ID, [])
    findings = noise.noise_findings(ctx.repo, runs)
    try:
        since = ctx.now - timedelta(days=noise.RETRY_DAYS)
        counts = noise.retry_counts(gh.list_repo_comments(since=since), ctx.now, ctx.bot)
    except GitHubTruncated:
        counts = None
    findings += noise.retry_findings(counts)
    if findings:
        if gh.list_issues(labels=[noise.HEALTH_LABEL], state="open"):
            _say("health check: findings, and a health issue is already open")
        else:
            gh.create_issue(noise.HEALTH_TITLE, noise.health_body(findings), [noise.HEALTH_LABEL])
            _say("health check: opened an issue")
    else:
        _say("health check: nothing to report")
    if ctx.args.dispatch:
        sub = load_submission(ctx.repo / NOISE_FILE)
        date = ctx.now.astimezone(UTC).date().isoformat()
        key = schedule.idempotency_key(sub.content_hash(), "noise", date, "linux", None, NOISE_ID)
        if any(r.idempotency_key == key for r in runs):
            _say("noise run: already recorded today")
        else:
            rid = schedule.run_id(ctx.now, "linux", key)
            d = schedule.Dispatch(NOISE_ID, "noise", "linux", None, key, date)
            if not _dispatch_run(ctx, d, rid):
                return EXIT_TEMPFAIL
            _say(f"noise run dispatched as {rid}")
    return 0


# ------------------------------------------------------------------ parser


COMMANDS: dict[str, Callable[[Ctx], int]] = {
    "intake": _intake,
    "intake-apply": _apply,
    "reap": _reap,
    "schedule": _schedule,
    "resolve": _resolve,
    "size-check": _size_check,
    "stamp": _stamp,
    "commit": _commit,
    "commit-apply": _commit_apply,
    "finalize": _finalize,
    "site": _site,
    "noise-report": _noise_report,
}


def _parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--repo", default=".", help="the registry repository root")
    common.add_argument("--config", type=Path, default=None, help="limits (default config.toml)")
    parser = argparse.ArgumentParser(prog="pyq_registry", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    helps = {
        "intake": "validate an issue or a /rerun comment (or sweep missed issues); write files",
        "intake-apply": "write the labels and comments of intake results",
        "reap": "requeue runs stuck as running",
        "schedule": "dispatch due runs",
        "resolve": "pin git references and write the submission to run",
        "size-check": "refuse links and oversized artifacts",
        "stamp": "give a record the dispatch's identity",
        "commit": "place a record into the registry files",
        "commit-apply": "update the status comment and labels after a commit",
        "finalize": "requeue, cap or close a run whose workflow failed or was cancelled",
        "site": "build the static site",
        "noise-report": "weekly health check (and dispatch the A-vs-A run)",
    }
    p = {name: sub.add_parser(name, parents=[common], help=h) for name, h in helps.items()}
    for name in ("intake", "intake-apply", "commit", "commit-apply"):
        p[name].add_argument("--result", type=Path, required=True, help="results file")
    p["resolve"].add_argument("--out", type=Path, required=True)
    p["stamp"].add_argument("--out", type=Path, required=True)
    p["commit"].add_argument("--artifact", type=Path, required=True)
    p["size-check"].add_argument("--kind", choices=("raw", "result"), required=True)
    where = p["size-check"].add_mutually_exclusive_group(required=True)
    where.add_argument("--dir", type=Path)
    where.add_argument("--artifact")
    p["site"].add_argument("--out", type=Path, default=Path("site"))
    p["site"].add_argument("--site-url", default=None)
    p["noise-report"].add_argument("--dispatch", action="store_true")
    return parser


def main(
    argv: list[str] | None = None,
    *,
    gh=None,
    now: datetime | None = None,
    environ: Mapping[str, str] | None = None,
    refs=None,
) -> int:
    """Run one command. Tests inject the GitHub client, the clock, the environment and the
    git-ref lookup."""
    from .github import GitHubError
    from .resolve import ResolveError

    args = _parser().parse_args(argv)
    env = os.environ if environ is None else environ
    ctx = Ctx(args, env, gh, now or datetime.now(UTC), refs)
    try:
        return COMMANDS[args.command](ctx)
    except Usage as e:
        _say(f"pyq_registry {args.command}: {e}", err=True)
        return EXIT_USAGE
    except (GitHubError, ResolveError) as e:
        _say(f"::error::pyq_registry {args.command}: {e}")
        return EXIT_TEMPFAIL


if __name__ == "__main__":
    raise SystemExit(main())
