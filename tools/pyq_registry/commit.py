"""The commit command: validate a run record, place its files, never overwrite one.

``place`` reads only ``record.json`` and ``envs/*.json`` from a runner's artifact directory
(after size checks), validates them, and writes them into the registry layout (see
``state``): ``records/<id[:2]>/<id>/<run-id>.json`` or, for a run the failure policy holds
back, ``pending/<id>/<run-id>.json``, and ``envs/<hex[:2]>/<hex>.json`` for each environment
manifest (named by the hex digits of its hash: the ``sha256:`` prefix is dropped because a
colon is not a portable file name). Every new file is created with ``open(path, "xb")``, so
a file that exists is never replaced. If anything is wrong, nothing is written. The job runs
in a throwaway checkout and git settles races between jobs (a conflicting push fails).

A record whose idempotency key is already committed (a record or pending record under any
run id) is refused: a run that outlived the scheduler's in-flight window may have been
dispatched again under the same key, and only the first record of a key counts. The failure
policy compares the run with earlier runs of the same request (``schedule.publish_decision``).

The order of writes is manifests, then the rerun sidecar, then the record: a record never
points at a missing manifest.
"""

from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pyquivalent.envs.common import env_hash
from pyquivalent.summary import READING_TEXT, STATUS_TEXT
from pyquivalent.summary import _speed as speed_text  # engine has no public name yet

from .comments import code, esc
from .config import RegistryConfig
from .runflow import check_tree
from .schedule import publish_decision
from .schema import (
    ENV_HASH,
    RejectedToken,
    parse_json,
    safe_id,
    validate_env_manifest,
    validate_record,
)
from .state import RERUN_TRIGGERS, RunSummary, load_history, pending_path, run_summary, sidecar_path

MAX_RECORD_BYTES = 5 * 2**20
MAX_TOTAL_BYTES = 60 * 2**20
MAX_ENV_BYTES = 2**20


@dataclass
class PlaceResult:
    paths: list[Path] = field(default_factory=list)  # files written, in write order
    published: bool = False  # True when the record went to ``records/``
    problems: list[str] = field(default_factory=list)
    comment: str = ""  # the results summary, built before anything was written


def record_path(repo_root: Path, submission_id: str, run_id: str) -> Path:
    return Path(repo_root) / "records" / submission_id[:2] / submission_id / f"{run_id}.json"


def env_path(repo_root: Path, hex_part: str) -> Path:
    return Path(repo_root) / "envs" / hex_part[:2] / f"{hex_part}.json"


def _free(path: Path) -> bool:
    """Whether nothing exists at ``path`` (a dangling symlink counts as something)."""
    return not os.path.lexists(path)


def _read_regular(path: Path, label: str, limit: int, problems: list[str]) -> bytes | None:
    """The bytes of a regular file of at most ``limit`` bytes, else None with a problem."""
    try:
        st = path.lstat()
    except FileNotFoundError:
        problems.append(f"{label} is missing")
        return None
    except OSError as e:
        problems.append(f"{label} cannot be read: {e.__class__.__name__}")
        return None
    if path.is_symlink() or not path.is_file():
        problems.append(f"{label} is a symbolic link or not a regular file")
        return None
    if st.st_size > limit:
        problems.append(f"{label} is {st.st_size} bytes (limit {limit})")
        return None
    try:
        return path.read_bytes()
    except OSError as e:
        problems.append(f"{label} cannot be read: {e.__class__.__name__}")
        return None


def _parse(data: bytes, label: str, problems: list[str]) -> Any:
    try:
        return parse_json(data.decode("utf-8"))
    except RejectedToken as e:
        problems.append(f"{label}: {e}")
    except ValueError:  # includes UnicodeDecodeError
        problems.append(f"{label} is not valid JSON")
    return None


def _create(path: Path, data: bytes) -> bool:
    """Create ``path`` with ``data``; False if it exists already (never overwritten)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(path, "xb") as f:
            f.write(data)
    except FileExistsError:
        return False
    return True


def _holds_hash(path: Path, hex_part: str) -> bool:
    """Whether the manifest already at ``path`` hashes to ``hex_part``. Honest runs on other
    machines differ in volatile fields (executable paths, cache key) under one hash, so an
    existing file with the right hash counts as present and the first one is kept."""
    try:
        manifest = parse_json(path.read_text(encoding="utf-8"))
        return isinstance(manifest, dict) and env_hash(manifest) == f"sha256:{hex_part}"
    except (OSError, ValueError):
        return False


def _same_sidecar(path: Path, request: int | str | None) -> bool:
    """Whether the sidecar at ``path`` names ``request`` (whitespace and number-or-text aside)."""
    try:
        got = json.loads(path.read_text(encoding="utf-8")).get("request")
    except (OSError, ValueError, AttributeError):
        return False
    return got is not None and str(got) == str(request)


def read_record(path: Path, problems: list[str]) -> tuple[bytes | None, Any]:
    """A ``record.json``'s bytes and parsed content: not a link, at most
    ``MAX_RECORD_BYTES``, strict JSON. None for what could not be read, with a problem."""
    raw = _read_regular(path, "record.json", MAX_RECORD_BYTES, problems)
    return raw, (_parse(raw, "record.json", problems) if raw is not None else None)


def _check_artifact(
    art: Path, problems: list[str]
) -> tuple[bytes | None, dict[str, bytes], dict[str, Any]]:
    """The record's bytes, the env manifests' bytes (by hex) and the parsed record."""
    try:
        _total, found = check_tree(art, MAX_TOTAL_BYTES)
    except OSError as e:
        found = [f"the artifact cannot be read: {e.__class__.__name__}"]
    if found:
        problems += [f"artifact: {p}" for p in found]
        return None, {}, {}
    raw, parsed = read_record(art / "record.json", problems)
    envs: dict[str, bytes] = {}
    env_dir = art / "envs"
    if os.path.lexists(env_dir):
        if env_dir.is_symlink() or not env_dir.is_dir():
            problems.append("envs is a symbolic link or not a directory")
        else:
            for p in sorted(env_dir.iterdir()):
                stem = p.name[:-5]
                if not (p.name.endswith(".json") and ENV_HASH.fullmatch("sha256:" + stem)):
                    problems.append(f"envs/{p.name[:80]}: not an environment manifest name")
                    continue
                body = _read_regular(p, f"envs/{p.name}", MAX_ENV_BYTES, problems)
                if body is not None:
                    envs[stem] = body
    return raw, envs, parsed if isinstance(parsed, dict) else {}


def place(
    artifact_dir: Path,
    repo_root: Path,
    *,
    submission_id: str,
    run_id: str,
    cfg: RegistryConfig,
    request: int | str | None = None,
) -> PlaceResult:
    """Validate the artifact and write its files into ``repo_root``.

    The caller has already checked the record against its dispatch
    (``runflow.verify_for_commit``). ``request`` is the rerun request number, needed for
    ``rerun`` runs (it goes into the ``<run-id>.meta.json`` sidecar the scheduler reads).
    Returns the files written; on any problem nothing is written and ``problems`` says why.
    """
    art, repo = Path(artifact_dir), Path(repo_root)
    problems: list[str] = []
    if not safe_id(submission_id):
        problems.append("submission id is not a short plain name")
    if not safe_id(run_id):
        problems.append("run id is not a short plain name")
    if problems:
        return PlaceResult(problems=problems)

    raw, envs, record = _check_artifact(art, problems)
    if raw is None or problems:
        return PlaceResult(problems=problems or ["record.json could not be read"])
    os_name = (
        (record.get("machine") or {}).get("os") if isinstance(record.get("machine"), dict) else None
    )
    max_rows = cfg.max_rows_macos if os_name == "macos" else cfg.max_rows
    problems += validate_record(record, max_rows=max_rows)
    if problems:
        return PlaceResult(problems=problems)

    trigger = record["run"]["trigger"]
    needs_sidecar = trigger in RERUN_TRIGGERS
    if needs_sidecar and request is None:
        problems.append(f"a {trigger} run needs its request number")

    referenced = {
        h.split(":", 1)[1] for h in record["envs"].values() if isinstance(h, str)
    }  # validated as sha256:<64 hex>
    for hex_part in sorted(referenced - envs.keys()):
        problems.append(f"environment manifest {hex_part[:12]} is missing")
    for hex_part in sorted(envs.keys() - referenced):
        problems.append(f"environment manifest {hex_part[:12]} is not referenced by the record")
    for hex_part in sorted(referenced & envs.keys()):
        manifest = _parse(envs[hex_part], f"environment manifest {hex_part[:12]}", problems)
        if manifest is None:
            continue
        found = validate_env_manifest(manifest)
        problems += [f"{p} ({hex_part[:12]})" for p in found]
        if not found and env_hash(manifest) != f"sha256:{hex_part}":
            problems.append(f"environment manifest {hex_part[:12]} does not match its hash")
    if problems:
        return PlaceResult(problems=problems)

    comment = status_comment(record)  # before anything is written: it cannot fail the commit
    # The idempotency key includes the submission id, so a twin can only be under this one.
    prior = load_history(repo, submission_id).get(submission_id, [])
    key = record["run"].get("idempotency_key")
    twin = next((r for r in prior if r.idempotency_key == key), None)
    if twin is not None:
        problems.append(
            f"idempotency key {esc(key, 80)} is already committed (run {esc(twin.run_id, 100)})"
        )
    # The failure policy decides between records/ and pending/.
    asked = str(request) if needs_sidecar and request is not None else None
    summary: RunSummary = run_summary(record, published=True, request=asked)
    published = publish_decision(prior, summary) == "publish"
    target = record_path(repo, submission_id, run_id)
    other = pending_path(repo, submission_id, run_id)
    if not published:
        target, other = other, target
    if not _free(target) or not _free(other):
        problems.append(f"run {run_id} is already committed")
    if not _free(repo / "tombstones" / f"{run_id}.json"):
        problems.append(f"run {run_id} was withdrawn (tombstoned)")
    meta = sidecar_path(target)
    meta_bytes = b""
    if needs_sidecar:
        meta_bytes = json.dumps({"request": request}).encode("utf-8")
        if not _free(meta) and not _same_sidecar(meta, request):
            problems.append(f"a different sidecar already exists for run {run_id}")
    to_write: list[tuple[Path, bytes]] = []
    for hex_part in sorted(referenced):
        path = env_path(repo, hex_part)
        if _free(path):
            to_write.append((path, envs[hex_part]))
        elif not _holds_hash(path, hex_part):
            problems.append(f"the committed environment manifest {hex_part[:12]} is corrupt")
    if problems:
        return PlaceResult(problems=problems)

    written: list[Path] = []
    for path, data in to_write:
        if _create(path, data):
            written.append(path)
        elif not _holds_hash(path, path.stem):  # created by someone else in the meantime
            problems.append(f"the committed environment manifest {path.stem[:12]} is corrupt")
            return PlaceResult(paths=written, problems=problems)
    if needs_sidecar:
        if _create(meta, meta_bytes):
            written.append(meta)
        elif not _same_sidecar(meta, request):
            problems.append(f"a different sidecar already exists for run {run_id}")
            return PlaceResult(paths=written, problems=problems)
    if not _create(target, raw):
        problems.append(f"run {run_id} is already committed")
        return PlaceResult(paths=written, problems=problems)
    written.append(target)
    return PlaceResult(paths=written, published=published, problems=[], comment=comment)


# ---------------------------------------------------------------- the status comment


_BIG = 10**12


def _num(v: object, fmt: str) -> str | None:
    """``v`` formatted by ``fmt`` if it is a finite, sane number, else None."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    if isinstance(v, float) and not math.isfinite(v):
        return None
    return fmt.format(v) if abs(v) < _BIG else None


def _rows(n: object) -> str:
    return f"{_num(n, '{:,}') or '?'} rows"


def _headline(agreement: Any) -> str:
    head = agreement.get("headline") if isinstance(agreement, dict) else None
    if not isinstance(head, dict):
        return "not compared"
    if head.get("digits") is None:
        return "no cell with digits"
    where = [code(head.get("column"), 60)]
    key = head.get("key")
    if isinstance(key, list) and key:
        where.append("at " + code(", ".join(str(k) for k in key[:10]), 60))
    text = f"{_num(head.get('digits'), '{:.1f}') or '?'} digits ({'; '.join(where)})"
    missing = head.get("not_comparable")
    if isinstance(missing, int) and not isinstance(missing, bool) and missing:
        text += f"; {_num(missing, '{:,}') or '?'} not comparable"
    return text


def _speed(speed: Any) -> str:
    """The engine's wording for a speed result, after the record's numbers and reading are
    checked: anything not finite or not a known reading is shown as ``?`` or in a code span."""
    if not isinstance(speed, dict):
        return "not measured"
    clean = dict(speed)
    ci = speed.get("ci95")
    if ci is not None:
        ok = isinstance(ci, list) and len(ci) == 2 and all(_num(v, "{}") for v in ci)
        clean["ci95"] = ci if ok else None
        if not ok:
            return "?"
    if speed.get("ratio") is not None and _num(speed["ratio"], "{}") is None:
        return "?"
    reading = speed.get("reading")
    if reading is not None and reading not in READING_TEXT:
        clean["reading"] = code(reading, 40)
    proto = speed.get("protocol")
    clean["protocol"] = {"ci_basis": proto.get("ci_basis")} if isinstance(proto, dict) else None
    return speed_text(clean)


def _outcomes(outcomes: Any) -> str:
    names = (
        [
            o.replace("_", " ")
            for o in outcomes
            if isinstance(o, str) and len(o) <= 60 and o.replace("_", "").isalnum() and o.islower()
        ]
        if isinstance(outcomes, list)
        else []
    )
    return ", ".join(f"`{n}`" for n in names) if names else "none"


def _size_line(size: Any) -> str:
    if not isinstance(size, dict):
        return "- (size not shown)"
    sides = size.get("sides") if isinstance(size.get("sides"), dict) else {}
    notes = []
    for x in ("a", "b"):
        side = sides.get(x)
        status = side.get("status") if isinstance(side, dict) else None
        if status not in (None, "ok"):
            known = status if isinstance(status, str) and status in STATUS_TEXT else None
            notes.append(f"side {x.upper()}: {STATUS_TEXT[known] if known else 'unknown status'}")
    parts = [
        f"**{_rows(size.get('size'))}:** {_headline(size.get('agreement'))}",
        f"speed {_speed(size.get('speed'))}",
        *notes,
        f"outcomes: {_outcomes(size.get('outcomes'))}",
    ]
    return "- " + "; ".join(parts)


def status_comment(record: dict[str, Any]) -> str:
    """The results summary for the submission's issue, as Markdown for the results block.

    Per size: the headline digits and their column, the speed ratio with its interval and
    reading (``[single process]`` when the interval comes from one process), and the
    outcomes. It reports degrees and facts and gives no verdict. Text from the record is
    escaped and shown in code spans, numbers that are not finite or are huge show as ``?``,
    and a size that cannot be summarised shows as such: this does not raise. The link keeps
    a ``{site_url}`` placeholder for the caller to fill in.
    """
    try:
        sid = esc(record["submission"]["id"], 60)
        sizes = record.get("sizes") or []
        lines = ["**Results**", ""]
        for size in sizes[:50]:
            try:
                lines.append(_size_line(size))
            except Exception:  # a hostile shape must not stop the commit
                lines.append("- (size could not be summarised)")
        lines += ["", f"Full record: {{site_url}}/s/{sid}/"]
    except Exception:
        return "**Results**\n\nThe results could not be summarised.\n"
    return "\n".join(lines) + "\n"
