"""The weekly health check: an A-vs-A run shows how noisy the times are.

``noise/avsa.toml`` runs the same code on both sides (numpy ``lstsq`` on ``cross_section/v1``
at 100,000 rows), on Linux, through the normal run workflow with trigger ``noise`` and
submission id ``noise``. A report gives each side's median time per call ± half its
interquartile range, and for identical sides these two ranges should overlap. If they do not
in at least ``THRESHOLD`` of the last ``WINDOW`` noise runs, or if
in the last ``RETRY_DAYS`` days the reaper requeued more than ``RETRY_LIMIT`` runs (they did
not report back within 7 hours), or finalize requeued more than ``RETRY_LIMIT`` runs (a job
of theirs failed or was cancelled), the registry opens one issue labelled ``pyq:health``
(never a second while one is open). The two requeue counts are kept apart.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from pyquivalent.summary import quartiles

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


def times_apart(speed: Any) -> bool | None:
    """Whether the two sides' median times per call ± half their interquartile ranges do not
    overlap; None if a side was not timed."""
    a, b = quartiles(speed, "a"), quartiles(speed, "b")
    if a is None or b is None:
        return None
    return abs(a[1] - b[1]) > (a[2] - a[0] + b[2] - b[0]) / 2


def _apart_at_any_size(record: Any) -> bool:
    sizes = record.get("sizes") if isinstance(record, dict) else None
    return any(
        times_apart(size.get("speed")) is True
        for size in (sizes if isinstance(sizes, list) else [])
        if isinstance(size, dict)
    )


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
        if _apart_at_any_size(rec):
            off.append(r.run_id)
    if len(off) >= THRESHOLD:
        return [
            f"In {len(off)} of the last {len(last)} A-vs-A noise runs, the two sides' times per "
            f"call ± IQR/2 do not overlap (runs {', '.join(f'`{x}`' for x in off)}), although "
            "both sides ran the same code."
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
