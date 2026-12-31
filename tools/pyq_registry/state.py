"""What the registry already knows: submissions and run history, read from files.

Layout (all paths relative to the repo root):

- ``submissions/<id>.json`` and ``submissions/<id>.reruns/<n>.json`` (written by intake);
- ``records/<id[:2]>/<id>/<run-id>.json``: published runs;
- ``pending/<id>/<run-id>.json``: runs held back by the failure policy (not published);
- ``tombstones/<run-id>.json``: withdrawn runs. A tombstoned run is ignored everywhere.
- ``<record or pending path minus .json>.meta.json``: optional sidecar ``{"request": "<n>"}``,
  written by the commit job next to the record of a ``rerun`` run. The engine record has no
  field for the rerun request number, so this is where it lives. The scheduler treats a
  request as served once a *published* record with trigger ``rerun`` and that ``request``
  exists; a held-back (pending) one does not serve it (``schedule.served``).

``BASE_TRIGGERS`` are the scheduler's own dispatches of a submission; ``rerun`` runs it for a
``/rerun`` request. Rotation counts from the latest run of either (``CURRENT_TRIGGERS``).
"""

from __future__ import annotations

import json
import warnings
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pyquivalent.submission import Submission, parse_submission

FAILURES = ("install_failed", "fetch_failed")
BASE_TRIGGERS = ("new", "rotation", "retry")
RERUN_TRIGGERS = ("rerun",)
CURRENT_TRIGGERS = (*BASE_TRIGGERS, *RERUN_TRIGGERS)
SNAPSHOT_EXTRAS = ("id", "author", "created_at", "issue", "content_hash")


@dataclass(frozen=True)
class RunSummary:
    submission_id: str
    run_id: str
    finished: datetime  # UTC
    trigger: str
    os: str
    idempotency_key: str
    outcome_class: str
    published: bool = True
    request: str | None = None  # rerun request number, from the sidecar
    path: Path | None = None  # its record's file


@dataclass(frozen=True)
class Rerun:
    request: str  # the rerun number, as text
    content_hash: str


@dataclass(frozen=True)
class SubmissionInfo:
    id: str
    content_hash: str
    os: tuple[str, ...]
    fully_pinned: bool  # both sides pinned: such a submission is never rotated
    reruns: tuple[Rerun, ...] = ()


def utc(value: str | datetime) -> datetime:
    t = datetime.fromisoformat(value) if isinstance(value, str) else value
    return t.replace(tzinfo=UTC) if t.tzinfo is None else t.astimezone(UTC)


def dump_json(obj: dict[str, Any]) -> str:
    """The text the registry writes its own JSON files with."""
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, allow_nan=False, indent=2) + "\n"


def read_snapshot(path: Path) -> tuple[dict[str, Any], Submission]:
    """A snapshot file and the submission in it (its registry fields set aside)."""
    snap = json.loads(Path(path).read_text(encoding="utf-8"))
    return snap, parse_submission({k: v for k, v in snap.items() if k not in SNAPSHOT_EXTRAS})


def sidecar_path(path: Path) -> Path:
    """The ``.meta.json`` sidecar next to a record or pending record."""
    return path.with_name(path.stem + ".meta.json")


def outcome_class(record: dict[str, Any]) -> str:
    """``install_failed`` if any size could not install, else ``fetch_failed`` if any could
    not fetch its source, else ``ok``."""
    seen: set[str] = set()
    for size in record.get("sizes") or []:
        seen.update(size.get("outcomes") or [])
    if "could_not_install" in seen:
        return "install_failed"
    if "could_not_fetch_source" in seen:
        return "fetch_failed"
    return "ok"


def pending_path(repo_root: Path, submission_id: str, run_id: str) -> Path:
    return repo_root / "pending" / submission_id / f"{run_id}.json"


def run_summary(record: dict[str, Any], *, published: bool, request: str | None) -> RunSummary:
    run = record["run"]
    return RunSummary(
        submission_id=str(record["submission"]["id"]),
        run_id=str(run["id"]),
        finished=utc(run["finished"]),
        trigger=str(run["trigger"]),
        os=str(record["machine"]["os"]),
        idempotency_key=str(run["idempotency_key"]),
        outcome_class=outcome_class(record),
        published=published,
        request=request,
    )


def _request(path: Path) -> str | None:
    meta = sidecar_path(path)
    if not meta.exists():
        return None
    try:
        req = json.loads(meta.read_text(encoding="utf-8")).get("request")
    except (OSError, ValueError, AttributeError) as e:
        warnings.warn(f"ignored unreadable sidecar {meta}: {e!r}", stacklevel=3)
        return None
    return None if req is None else str(req)


def load_history(repo_root: Path, submission_id: str | None = None) -> dict[str, list[RunSummary]]:
    """Runs per submission id, oldest first; only ``submission_id``'s when given (a plain
    name: it becomes part of a path). Tombstoned runs are left out; files that cannot be read
    as a record are skipped (the commit job validates before it writes)."""
    root = Path(repo_root)
    dead = {p.stem for p in (root / "tombstones").glob("*.json")}
    out: dict[str, list[RunSummary]] = {}
    sid = submission_id
    patterns = (
        (f"records/{sid[:2]}/{sid}/*.json", f"pending/{sid}/*.json")
        if sid
        else ("records/*/*/*.json", "pending/*/*.json")
    )
    for pattern, published in zip(patterns, (True, False), strict=True):
        for path in sorted(root.glob(pattern)):
            if path.name.endswith(".meta.json") or path.stem in dead:
                continue
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
                s = run_summary(record, published=published, request=_request(path))
                s = replace(s, path=path)
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
                warnings.warn(f"skipped unreadable record {path}: {e!r}", stacklevel=2)
                continue
            if s.run_id in dead or (sid and s.submission_id != sid):
                continue
            out.setdefault(s.submission_id, []).append(s)
    for runs in out.values():
        runs.sort(key=lambda r: (r.finished, r.run_id))
    return out


def latest_records(runs: list[RunSummary]) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """What to show of a submission's runs (``load_history``): each operating system's record,
    and the systems whose newest run was held back. Such a run is shown only where no other
    run has been published: its failure may pass."""
    shown: dict[str, RunSummary] = {}
    newest: dict[str, RunSummary] = {}
    for r in runs:  # oldest first
        newest[r.os] = r
        if r.published or not (r.os in shown and shown[r.os].published):
            shown[r.os] = r
    records = {
        os: json.loads(r.path.read_text(encoding="utf-8")) for os, r in shown.items() if r.path
    }
    return records, [os for os, r in newest.items() if not r.published]


def load_submissions(repo_root: Path) -> dict[str, SubmissionInfo]:
    """Every snapshot with its pinned state and its rerun requests."""
    root = Path(repo_root)
    out: dict[str, SubmissionInfo] = {}
    for path in sorted((root / "submissions").glob("*.json")):
        try:
            snap, sub = read_snapshot(path)
            sid = str(snap.get("id", path.stem))
            reruns = []
            for rp in (root / "submissions" / f"{path.stem}.reruns").glob("*.json"):
                if rp.stem.isdigit():
                    req = json.loads(rp.read_text(encoding="utf-8"))
                    reruns.append(Rerun(str(int(rp.stem)), str(req["content_hash"])))
        except Exception as e:  # an unreadable snapshot is skipped, not fatal for the whole run
            warnings.warn(f"skipped unreadable submission {path}: {e!r}", stacklevel=2)
            continue
        reruns.sort(key=lambda r: int(r.request))
        out[sid] = SubmissionInfo(
            id=sid,
            content_hash=str(snap.get("content_hash") or sub.content_hash()),
            os=tuple(sub.os),
            fully_pinned=sub.is_pinned("a") and sub.is_pinned("b"),
            reruns=tuple(reruns),
        )
    return out
