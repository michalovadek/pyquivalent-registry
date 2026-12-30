"""What the run workflow's jobs do between the engine and the registry files.

``run.yml`` has three jobs: ``runner`` runs the submitted code with no permissions,
``compare`` runs only our code on its artifact, and ``commit`` writes the record. This module
holds the small pieces of logic those jobs need. The engine names a run by its own clock and
records the trigger ``local``; ``stamp`` gives the record the registry's identity (issue
number, run id, trigger, idempotency key) in the compare job, after checking what the runner
job could have changed: that it ran on the dispatched OS, with the integrity that OS's
sandbox gives, on exactly the submission the trusted resolve step wrote. While
``config.sides_isolated`` is false every run is recorded as ``shared-user``.
``verify_for_commit`` repeats those checks in the commit job against its trusted inputs.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .comments import esc
from .config import RegistryConfig
from .schedule import latest_dispatches, run_time
from .schema import safe_id
from .state import utc

TRIGGERS = ("new", "rerun", "retry", "rotation", "noise")
OSES = ("linux", "windows", "macos")
OS_TEXT = {"linux": "Linux", "windows": "Windows", "macos": "macOS"}
# Linux runs every process of a side as a systemd unit of its own user (the engine's
# --sandbox systemd); macOS and Windows runners have one user for everything, and their
# records say so.
INTEGRITY_BY_OS = {"linux": "isolated-users", "windows": "shared-user", "macos": "shared-user"}
_SHARED_NOTE = (
    "single shared user: both sides, their installs and the orchestrator run as one OS user, "
    "with no network block"
)
INTEGRITY_NOTES = {
    "linux": (
        "the sides ran in systemd units of their own users; the registry records such runs "
        "as shared-user (config.toml: sides_isolated)"
    ),
    "windows": _SHARED_NOTE,
    "macos": _SHARED_NOTE,
}
# run.yml's job timeouts besides the runner job's (config per_job_minutes); a test checks
# them against the workflow.
COMPARE_MINUTES = 30
COMMIT_MINUTES = 15
# Queueing for a runner, the commit job waiting behind another OS's commit of the same
# submission (one at a time), and finalize.
IN_FLIGHT_MARGIN_MINUTES = 45
JOBS = ("runner", "compare", "commit")
CLOCK_SKEW = timedelta(minutes=10)
MAX_PROBLEMS = 20
_KEY = re.compile(r"[0-9a-f]{64}")
_HASH = re.compile(r"sha256:[0-9a-f]{64}")


@dataclass(frozen=True)
class Dispatched:
    submission_id: str
    run_id: str
    trigger: str
    os: str
    key: str
    request: str | None


def dispatch_from_env(env: Mapping[str, str]) -> tuple[Dispatched | None, list[str]]:
    """The dispatch inputs from ``PYQ_SUBMISSION_ID``, ``PYQ_RUN_ID``, ``PYQ_TRIGGER``,
    ``PYQ_OS``, ``PYQ_KEY`` and ``PYQ_REQUEST``, or the problems with them."""
    sid, rid = env.get("PYQ_SUBMISSION_ID", ""), env.get("PYQ_RUN_ID", "")
    trigger, os_name = env.get("PYQ_TRIGGER", ""), env.get("PYQ_OS", "")
    key, request = env.get("PYQ_KEY", ""), env.get("PYQ_REQUEST", "")
    problems = []
    if not safe_id(sid):
        problems.append("PYQ_SUBMISSION_ID is not a plain name")
    if not safe_id(rid):
        problems.append("PYQ_RUN_ID is not a plain name")
    if trigger not in TRIGGERS:
        problems.append(f"PYQ_TRIGGER must be one of {', '.join(TRIGGERS)}")
    if os_name not in OSES:
        problems.append(f"PYQ_OS must be one of {', '.join(OSES)}")
    if not _KEY.fullmatch(key):
        problems.append("PYQ_KEY is not an idempotency key (64 hex digits)")
    if request and not request.isdigit():
        problems.append("PYQ_REQUEST is not a rerun request number")
    if problems:
        return None, problems
    return Dispatched(sid, rid, trigger, os_name, key, request or None), []


def expected_integrity(os_name: str, sides_isolated: bool) -> str:
    """The integrity a stamped record of a run on ``os_name`` carries."""
    return INTEGRITY_BY_OS[os_name] if sides_isolated else "shared-user"


def integrity_note(os_name: str, sides_isolated: bool) -> str | None:
    """The ``run.integrity_note`` a stamped record of a run on ``os_name`` carries."""
    if os_name == "linux" and sides_isolated:
        return None
    return INTEGRITY_NOTES[os_name]


def in_flight_window(cfg: RegistryConfig) -> timedelta:
    """How long after its dispatch a run counts as in flight when it has neither a record
    nor a terminal marker: the runner, compare and commit job timeouts plus a margin."""
    minutes = cfg.per_job_minutes + COMPARE_MINUTES + COMMIT_MINUTES + IN_FLIGHT_MARGIN_MINUTES
    return timedelta(minutes=minutes)


def unfinished(env: Mapping[str, str]) -> str:
    """Which jobs of the run did not complete, from ``PYQ_RESULT_RUNNER``,
    ``PYQ_RESULT_COMPARE`` and ``PYQ_RESULT_COMMIT`` (``needs.<job>.result``), such as
    ``runner failure`` or ``commit cancelled``."""
    out = []
    for job in JOBS:
        got = env.get(f"PYQ_RESULT_{job.upper()}", "")
        if got in ("failure", "cancelled"):
            out.append(f"{job} {got}")
    return ", ".join(out) or "job results unknown"


def _parts(record: Any) -> tuple[dict, dict, dict] | str:
    """The record's submission, run and machine objects, or the problem."""
    if not isinstance(record, dict):
        return "record.json is not a JSON object"
    sub, run, machine = record.get("submission"), record.get("run"), record.get("machine")
    if isinstance(sub, dict) and isinstance(run, dict) and isinstance(machine, dict):
        return sub, run, machine
    return "record.json lacks its submission, run or machine"


def stamp(record: Any, d: Dispatched, content_hash: str, *, sides_isolated: bool) -> list[str]:
    """Give ``record`` the dispatch's identity, in place; the problems instead if the record
    is not what this dispatch should have produced (then nothing is changed). The recorded
    integrity must be the one the OS's sandbox gives; unless ``sides_isolated``, it is then
    lowered to ``shared-user``. The platform's ``run.integrity_note`` is added (see
    ``integrity_note``)."""
    if not _HASH.fullmatch(content_hash):
        return ["the resolved content hash is not a sha256: hash"]
    parts = _parts(record)
    if isinstance(parts, str):
        return [parts]
    sub, run, machine = parts
    problems = []
    if machine.get("os") != d.os:
        problems.append(f"the record ran on {esc(machine.get('os'), 40)}, not on {d.os}")
    want = INTEGRITY_BY_OS[d.os]
    if run.get("integrity") != want:
        problems.append(
            f"the record's integrity is {esc(run.get('integrity'), 40)}; a {d.os} run is {want}"
        )
    if sub.get("content_hash") != content_hash:
        problems.append("the record's submission is not the one the resolve step wrote")
    if problems:
        return problems
    sub["id"] = d.submission_id
    run["id"] = d.run_id
    run["trigger"] = d.trigger
    run["idempotency_key"] = d.key
    if not sides_isolated:
        run["integrity"] = "shared-user"
    note = integrity_note(d.os, sides_isolated)
    if note:
        run["integrity_note"] = note
    return []


def _time(v: object) -> datetime | None:
    try:
        return utc(v) if isinstance(v, str) else None
    except ValueError:
        return None


def verify_for_commit(
    record: Any,
    d: Dispatched,
    *,
    content_hash: str,
    snapshot_hash: str | None,
    sides_isolated: bool,
    now: datetime,
) -> list[str]:
    """The commit job's own checks of a stamped record, against its trusted inputs: the
    dispatch (ids, trigger, key, OS), the integrity a stamped record of that OS carries, the
    resolve step's ``content_hash``, the hash of the snapshot in the commit job's checkout
    with the record's git pins replayed (``snapshot_hash``; None if it could not be read),
    and a run that finished between its dispatch and ``now``."""
    parts = _parts(record)
    if isinstance(parts, str):
        return [parts]
    sub, run, machine = parts
    problems = []
    for what, got, want in (
        ("submission id", sub.get("id"), d.submission_id),
        ("run id", run.get("id"), d.run_id),
        ("trigger", run.get("trigger"), d.trigger),
        ("idempotency key", run.get("idempotency_key"), d.key),
        ("operating system", machine.get("os"), d.os),
        ("integrity", run.get("integrity"), expected_integrity(d.os, sides_isolated)),
    ):
        if got != want:
            problems.append(f"the record's {what} is {esc(got, 70)}, not {want}")
    if not _HASH.fullmatch(content_hash) or sub.get("content_hash") != content_hash:
        problems.append("the record's submission is not the one the resolve step wrote")
    if snapshot_hash is None:
        problems.append(f"submission {d.submission_id} has no readable snapshot here")
    elif sub.get("content_hash") != snapshot_hash:
        problems.append("the record's submission is not this repository's snapshot of it")
    start = run_time(d.run_id)
    finished = _time(run.get("finished"))
    if start is None or finished is None:
        problems.append("the run's dispatch or finish time cannot be read")
    elif not (start - CLOCK_SKEW <= finished <= now.astimezone(UTC) + CLOCK_SKEW):
        problems.append(
            f"the run finished at {esc(run.get('finished'), 40)}, outside its dispatch "
            f"({start:%Y-%m-%dT%H:%M:%SZ}) and now"
        )
    return problems


def _is_link(path: str) -> bool:
    return os.path.islink(path) or os.path.isjunction(path)


def check_tree(root: Path, limit: int) -> tuple[int, list[str]]:
    """Total bytes of the regular files under ``root`` and the problems: a link or special
    file anywhere (an upload would follow it), or a total over ``limit``. Links are never
    followed."""
    root = Path(root)
    if _is_link(str(root)) or not root.is_dir():
        return 0, [f"{esc(root.name, 80)} is not a directory"]
    total, problems = 0, []
    stack = [root]
    while stack and len(problems) < MAX_PROBLEMS:
        with os.scandir(stack.pop()) as entries:
            for e in entries:
                rel = esc(Path(e.path).relative_to(root).as_posix(), 120)
                if _is_link(e.path):
                    problems.append(f"{rel} is a link")
                elif e.is_dir(follow_symlinks=False):
                    stack.append(Path(e.path))
                elif e.is_file(follow_symlinks=False):
                    total += e.stat(follow_symlinks=False).st_size
                else:
                    problems.append(f"{rel} is not a regular file")
    if total > limit:
        problems.append(f"{total:,} bytes in all, over the limit of {limit:,}")
    return total, problems


RECORD_LINK = "\n\nFull record: "


def results_md(os_name: str, published: bool, comment: str, site_url: str) -> str:
    """The status comment section of one finished run. ``comment`` is
    ``PlaceResult.comment``, safe as it is; its ``{site_url}`` placeholder is filled in
    here. The report in it names the run and its trigger."""
    lines = [f"**{OS_TEXT[os_name]}**", ""]
    if not published:
        lines += [
            "Held back: this run could not install or fetch its sources. It is tried again "
            "on a later day and published only if the same happens then.",
            "",
        ]
        comment = comment.rpartition(RECORD_LINK)[0] or comment  # it has no page to link to
    # only the last placeholder is ours: the report before it may hold the same text
    url = site_url.rstrip("/")
    lines.append(url.join(comment.rsplit("{site_url}", 1)).strip("\n"))
    return "\n".join(lines)


def all_done(bot_comments: list[dict[str, Any]], committed_keys: set[str]) -> bool:
    """Whether every run of the issue's latest dispatch group has a record (published or
    held back). With no dispatch marker at all there is nothing to wait for."""
    group = latest_dispatches({"comments": bot_comments})
    return all(p.key in committed_keys for p in group.values())


def site_url(env: Mapping[str, str]) -> str:
    """``PYQ_SITE_URL``, else the repository's GitHub Pages address."""
    given = env.get("PYQ_SITE_URL", "").strip()
    if given:
        return given.rstrip("/")
    owner, _, repo = env.get("GITHUB_REPOSITORY", "").partition("/")
    if not owner or not repo:
        return ""
    if repo.lower() == f"{owner.lower()}.github.io":
        return f"https://{repo.lower()}"
    return f"https://{owner.lower()}.github.io/{repo}"
