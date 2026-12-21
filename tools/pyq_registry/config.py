"""Registry limits, read from ``config.toml`` at the repository root."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, fields
from pathlib import Path


def repo_root() -> Path:
    """The repository's root: the workflow's checkout (``GITHUB_WORKSPACE``) when there is
    one, because the workflows may run an installed copy of this package (``uv run
    --no-editable``); otherwise the source tree this module is in."""
    workspace = os.environ.get("GITHUB_WORKSPACE")
    return Path(workspace) if workspace else Path(__file__).resolve().parents[2]


def default_path() -> Path:
    """``config.toml`` at the repository root."""
    return repo_root() / "config.toml"


@dataclass(frozen=True)
class RegistryConfig:
    per_side_minutes: int = 15
    per_job_minutes: int = 60
    max_rows: int = 1_000_000
    max_rows_macos: int = 100_000
    max_output_mb: int = 50
    # The runner's whole raw artifact: the data, both sides' outputs for every pair and size,
    # and the logs. Checked before the upload and again before the compare job reads it.
    max_raw_artifact_mb: int = 2000
    submissions_per_day: int = 5  # per user
    reruns_per_day: int = 10  # per user
    min_account_age_days: int = 30
    max_concurrent_jobs: int = 14
    daily_runner_minutes: int = 600
    rotation_period_days: int = 30
    rotation_daily_budget: int = 30
    max_running_per_author: int = 3  # runner jobs in flight for one submitter's issues
    max_capped_days: int = 7  # capped days in a row before the registry stops retrying
    # Whether the sides are isolated from the runner user and from each other. Set it to true
    # only once two engine changes are made and verified on a real runner: the install stage
    # runs as the side users, and the orchestrator never writes or reads through a path a
    # side can change. Until then no record claims isolated users: ``stamp`` records every
    # run as ``shared-user``.
    sides_isolated: bool = False


def _ok(kind: str, v: object) -> bool:
    if kind == "bool":
        return isinstance(v, bool)
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def load(path: Path | None = None) -> RegistryConfig:
    """Load the limits; keys not in the file keep their defaults, unknown keys are an error."""
    path = default_path() if path is None else Path(path)
    raw = tomllib.loads(path.read_text(encoding="utf-8"))
    kinds = {f.name: str(f.type) for f in fields(RegistryConfig)}
    unknown = sorted(set(raw) - set(kinds))
    if unknown:
        raise ValueError(f"{path.name}: unknown setting(s): {', '.join(unknown)}")
    bad = [k for k, v in raw.items() if not _ok(kinds[k], v)]
    if bad:
        raise ValueError(
            f"{path.name}: {', '.join(bad)} must be true or false (switches) or a whole number "
            "of at least 0 (limits)"
        )
    return RegistryConfig(**raw)
