"""The weekly health check: an A-vs-A run measures the noise of the speed measurement.

``noise/avsa.toml`` runs the same code on both sides (numpy ``lstsq`` on ``cross_section/v1``
at 100,000 rows), on Linux, through the normal run workflow with trigger ``noise`` and
submission id ``noise``. Identical sides should give speed intervals that contain 1; if at
least ``THRESHOLD`` of the last ``WINDOW`` noise runs have an interval that excludes 1, or if
in the last ``RETRY_DAYS`` days the reaper requeued more than ``RETRY_LIMIT`` runs (they did
not report back within 7 hours), or finalize requeued more than ``RETRY_LIMIT`` runs (a job
of theirs failed or was cancelled), the registry opens one issue labelled ``pyq:health``
(never a second while one is open). The two requeue counts are kept apart.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from .commit import record_path
from .github import is_bot
from .resolve import NOISE_ID
from .schedule import ATTEMPT_MARKER, FINALIZE_ATTEMPT_MARKER
from .state import RunSummary, utc

WINDOW = 4
THRESHOLD = 2
RETRY_DAYS = 7
RETRY_LIMIT = 20
HEALTH_LABEL = "pyq:health"
HEALTH_TITLE = "Registry health check"


def _finite(v: object) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def excludes_one(record: Any) -> bool:
    """Whether any size's speed interval lies wholly above or below 1."""
    for size in (record.get("sizes") or []) if isinstance(record, dict) else []:
        speed = size.get("speed") if isinstance(size, dict) else None
        ci = speed.get("ci95") if isinstance(speed, dict) else None
        if isinstance(ci, list) and len(ci) == 2 and all(_finite(v) for v in ci):
            lo, hi = sorted(ci)
            if hi < 1 or lo > 1:
                return True
    return False


def noise_findings(repo: Path, runs: list[RunSummary]) -> list[str]:
    """The problem with the last ``WINDOW`` published noise runs, if any."""
    last = sorted((r for r in runs if r.published), key=lambda r: (r.finished, r.run_id))
    last = last[-WINDOW:]
    off = []
    for r in last:
        try:
            rec = json.loads(record_path(repo, NOISE_ID, r.run_id).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if excludes_one(rec):
            off.append(r.run_id)
    if len(off) >= THRESHOLD:
        return [
            f"{len(off)} of the last {len(last)} A-vs-A noise runs have a speed interval that "
            f"excludes 1 (runs {', '.join(f'`{x}`' for x in off)}): the speed measurement "
            "may be noisier than its intervals say."
        ]
    return []


REQUEUERS = {"reaper": ATTEMPT_MARKER, "finalize": FINALIZE_ATTEMPT_MARKER}
_WHY = {
    "reaper": "by the reaper, because they did not report back within 7 hours",
    "finalize": "by finalize, because a job of theirs failed or was cancelled",
}


def retry_counts(repo_comments: list[dict[str, Any]], now: datetime, bot: str) -> dict[str, int]:
    """Requeue comments in the last ``RETRY_DAYS`` days, by who requeued (reaper, finalize)."""
    since = utc(now) - timedelta(days=RETRY_DAYS)
    recent = [
        str(c.get("body", ""))
        for c in repo_comments
        if is_bot(c, bot) and c.get("created_at") and utc(c["created_at"]) >= since
    ]
    return {who: sum(marker in b for b in recent) for who, marker in REQUEUERS.items()}


def retry_findings(counts: dict[str, int] | None) -> list[str]:
    if counts is None:
        return [f"There were too many comments in the last {RETRY_DAYS} days to count the "
                "requeued runs."]  # fmt: skip
    return [
        f"{n} runs were requeued {_WHY[who]}, in the last {RETRY_DAYS} days (the limit is "
        f"{RETRY_LIMIT})."
        for who, n in counts.items()
        if n > RETRY_LIMIT
    ]


def health_body(findings: list[str]) -> str:
    return "\n".join(
        [
            "The weekly health check found:",
            "",
            *(f"- {f}" for f in findings),
            "",
            "Close this issue once it is dealt with; the check opens a new one if it recurs.",
        ]
    )
