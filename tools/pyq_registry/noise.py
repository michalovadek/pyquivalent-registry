"""The weekly health check, which also starts the A-vs-A noise run.

``noise/avsa.toml`` runs the same code on both sides (numpy ``lstsq`` on ``cross_section/v1``
at 100,000 rows), on Linux, through the normal run workflow with trigger ``noise`` and
submission id ``noise``. The site lists these runs, to show how noisy the times are; nothing
is reported about them.

If in the last ``RETRY_DAYS`` days the reaper requeued more than ``RETRY_LIMIT`` runs (they did
not report back within 7 hours), or finalize requeued more than ``RETRY_LIMIT`` runs (a job
of theirs failed or was cancelled), the registry opens one issue labelled ``pyq:health``
(never a second while one is open). The two counts are kept apart.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from .github import is_bot
from .schedule import ATTEMPT_MARKER, FINALIZE_ATTEMPT_MARKER
from .state import utc

RETRY_DAYS = 7
RETRY_LIMIT = 20
HEALTH_LABEL = "pyq:health"
HEALTH_TITLE = "Registry health check"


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
