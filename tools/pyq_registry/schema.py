"""Validation of an engine run record (``pyquivalent.record``, record version 2).

The registry commits what a runner uploaded, so nothing in a record is trusted: it is parsed
strictly (no ``NaN``/``Infinity`` tokens), checked for the keys and types the contract names,
and bounded in size. Extra keys are allowed because the contract grows additively. The
functions return a list of problems (empty when the record is acceptable) and never raise
on bad content.
"""

from __future__ import annotations

import json
import math
import re
from typing import Any

from pyquivalent.config import Limits
from pyquivalent.record import INTEGRITY_LEVELS, RECORD_VERSION, RUN_KEYS, TEXT_MAX, dumps
from pyquivalent.worker import MAX_WARNINGS, WARNING_CHARS

MAX_STRING = 65_536  # any string; code and cell values stay far below
MAX_KEY = 200
MAX_DEPTH = 40
MAX_SIZES = 50
MAX_ID = 100  # submission and run ids, which become path components
MAX_TITLE = 500
MAX_TEXT = TEXT_MAX + 100  # error text and log tails (the engine cuts them at TEXT_MAX)
EXTRACT_MAX_ROWS = Limits().extract_max_rows
EXTRACT_MAX_BYTES = Limits().extract_max_bytes  # of compact JSON, as the engine measures
MAX_PROBLEMS = 20
MAX_NS_VALUES = 4096  # extract_ns: one per process, or one per warm sample event
MAX_ROUNDS = 100_000  # per_call_ns: one per timed round
VALUE_COUNTS = ("compared", "on_a", "on_b", "identical")

SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")  # no dots: <run-id>.meta.json must not collide
ENV_HASH = re.compile(r"sha256:([0-9a-f]{64})")


class RejectedToken(ValueError):
    """A bare ``NaN``, ``Infinity`` or ``-Infinity`` in JSON text."""


def _reject(token: str) -> Any:
    raise RejectedToken(f"JSON token {token} is not allowed")


def parse_json(text: str) -> Any:
    """``json.loads`` that refuses ``NaN``, ``Infinity`` and ``-Infinity``. Raises ValueError
    (including ``RejectedToken``) on bad JSON; a deeply nested document is a ValueError too."""
    try:
        return json.loads(text, parse_constant=_reject)
    except RecursionError as e:
        raise ValueError("JSON nested too deeply") from e


def safe_id(value: object) -> bool:
    """Whether ``value`` can be a path component: a short name of letters, digits, ``_`` and
    ``-`` only. A dot is refused so that a run id can never read as ``<id>.meta`` (the
    sidecar of another run) and ``..`` can never appear."""
    return isinstance(value, str) and len(value) <= MAX_ID and SAFE_ID.fullmatch(value) is not None


def _encodable(text: str) -> bool:
    """Whether ``text`` can be written as UTF-8. JSON can hold half of a surrogate pair."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _walk(obj: Any, path: str, problems: list[str], depth: int = 0) -> None:
    """Cap string and key lengths and nesting, and refuse non-finite floats (``1e999``)."""
    if len(problems) >= MAX_PROBLEMS:
        return
    if depth > MAX_DEPTH:
        problems.append(f"{path}: nested deeper than {MAX_DEPTH} levels")
    elif isinstance(obj, str):
        if len(obj) > MAX_STRING:
            problems.append(f"{path}: string of {len(obj)} characters (limit {MAX_STRING})")
        elif not _encodable(obj):
            problems.append(f"{path}: text that is not valid Unicode")
    elif isinstance(obj, float):
        if not math.isfinite(obj):
            problems.append(f"{path}: non-finite number")
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if not isinstance(k, str) or len(k) > MAX_KEY or not _encodable(k):
                problems.append(f"{path}: key is not a text of at most {MAX_KEY} characters")
                continue
            _walk(v, f"{path}.{k}", problems, depth + 1)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            _walk(v, f"{path}[{i}]", problems, depth + 1)
    elif obj is not None and not isinstance(obj, (bool, int)):
        problems.append(f"{path}: unexpected {type(obj).__name__}")


def _is_int(v: object) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_number(v: object) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _text(problems: list[str], obj: dict, key: str, path: str, *, limit: int) -> None:
    v = obj.get(key)
    if not isinstance(v, str):
        problems.append(f"{path}.{key}: must be a string")
    elif len(v) > limit:
        problems.append(f"{path}.{key}: longer than {limit} characters")


def _obj(problems: list[str], parent: dict, key: str, path: str) -> dict | None:
    v = parent.get(key)
    if not isinstance(v, dict):
        problems.append(f"{path}.{key}: must be an object")
        return None
    return v


def _check_ns_list(problems: list[str], path: str, v: Any) -> None:
    """A list of nanosecond counts (or none): whole numbers in [0, 2**63).
    These come from the harness's stdout, which a side's own code can write to."""
    if v is None:
        return
    ok = isinstance(v, list) and len(v) <= MAX_NS_VALUES
    if not ok or not all(_is_int(t) and 0 <= t < 2**63 for t in v):
        problems.append(
            f"{path}: must be a list of at most {MAX_NS_VALUES} whole numbers from 0 to 2**63"
        )


def _check_warnings(problems: list[str], path: str, side: dict) -> None:
    """A side's warnings (or none): at most MAX_WARNINGS non-empty
    strings of at most WARNING_CHARS, and a boolean ``warnings_capped``. They come from
    the harness's stdout, which a side's own code can write to."""
    v = side.get("warnings")
    if v is not None and not (
        isinstance(v, list)
        and len(v) <= MAX_WARNINGS
        and all(isinstance(w, str) and 0 < len(w) <= WARNING_CHARS for w in v)
    ):
        problems.append(
            f"{path}.warnings: must be a list of at most {MAX_WARNINGS} texts of at most "
            f"{WARNING_CHARS} characters"
        )
    capped = side.get("warnings_capped")
    if capped is not None and not isinstance(capped, bool):
        problems.append(f"{path}.warnings_capped: must be true or false")


def _check_times(problems: list[str], path: str, v: Any) -> None:
    """The times per call: a list of numbers from 0 to 2**63, one per timed round."""
    ok = isinstance(v, list) and len(v) <= MAX_ROUNDS
    if not ok or not all(_is_number(t) and 0 <= t < 2**63 for t in v):
        problems.append(f"{path}: must be a list of at most {MAX_ROUNDS} numbers from 0 to 2**63")


def _check_agreement(problems: list[str], path: str, agreement: dict) -> None:
    """What the badges, the search index and ``runs.json`` read: the headline's digits and
    the numbers of values."""
    head = agreement.get("headline")
    if head is not None:
        digits = head.get("digits") if isinstance(head, dict) else None
        if digits != "-inf" and not _is_number(digits):
            problems.append(f'{path}.headline: must be null or have digits, a number or "-inf"')
    values = agreement.get("values")
    if not isinstance(values, dict) or not all(
        _is_int(values.get(k)) and 0 <= values[k] < 2**63 for k in VALUE_COUNTS
    ):
        problems.append(f"{path}.values: must have the counts {', '.join(VALUE_COUNTS)}")
    if not isinstance(agreement.get("not_comparable"), list):
        problems.append(f"{path}.not_comparable: must be a list")


def _check_size(problems: list[str], size: Any, i: int, max_rows: int | None) -> None:
    path = f"sizes[{i}]"
    if not isinstance(size, dict):
        problems.append(f"{path}: must be an object")
        return
    n = size.get("size")
    if not _is_int(n) or n < 0:
        problems.append(f"{path}.size: must be a whole number")
    elif max_rows is not None and n > max_rows:
        problems.append(f"{path}.size: {n} rows is over the limit of {max_rows}")
    outcomes = size.get("outcomes")
    if not isinstance(outcomes, list) or not all(isinstance(o, str) for o in outcomes):
        problems.append(f"{path}.outcomes: must be a list of strings")
    for key in ("agreement", "speed", "data", "alignment", "input_check"):
        v = size.get(key)
        if v is not None and not isinstance(v, dict):
            problems.append(f"{path}.{key}: must be an object or null")
    sides = size.get("sides")
    if not isinstance(sides, dict):
        problems.append(f"{path}.sides: must be an object")
    else:
        for x in ("a", "b"):
            side = sides.get(x)
            if not isinstance(side, dict):
                problems.append(f"{path}.sides.{x}: must be an object")
                continue
            for key in ("log_tail", "error"):
                v = side.get(key)
                if isinstance(v, str) and len(v) > MAX_TEXT:
                    problems.append(f"{path}.sides.{x}.{key}: longer than {MAX_TEXT} characters")
            _check_ns_list(problems, f"{path}.sides.{x}.extract_ns", side.get("extract_ns"))
            _check_warnings(problems, f"{path}.sides.{x}", side)
    speed = size.get("speed")
    if isinstance(speed, dict):
        for x in ("a", "b"):
            sx = speed.get(x)
            if isinstance(sx, dict):
                _check_ns_list(problems, f"{path}.speed.{x}.extract_ns", sx.get("extract_ns"))
                _check_times(problems, f"{path}.speed.{x}.per_call_ns", sx.get("per_call_ns"))
            elif sx is not None:
                problems.append(f"{path}.speed.{x}: must be an object or null")
    if isinstance(size.get("agreement"), dict):
        _check_agreement(problems, f"{path}.agreement", size["agreement"])
    extracts = size.get("extracts")
    if isinstance(extracts, dict):
        for x, tables in extracts.items():
            if not isinstance(tables, dict):
                continue
            try:
                nbytes = len(dumps(tables).encode("utf-8"))
            except ValueError:  # a non-finite number, which _walk reports
                nbytes = 0
            if nbytes > EXTRACT_MAX_BYTES:
                problems.append(f"{path}.extracts.{x}: over {EXTRACT_MAX_BYTES} bytes")
            for name, table in tables.items():
                rows = table.get("rows") if isinstance(table, dict) else None
                if isinstance(rows, list) and len(rows) > EXTRACT_MAX_ROWS:
                    problems.append(
                        f"{path}.extracts.{x}.{name}: {len(rows)} rows (limit {EXTRACT_MAX_ROWS})"
                    )


def validate_record(obj: object, *, max_rows: int | None = None) -> list[str]:
    """Problems with a parsed run record, empty when it is acceptable.

    ``max_rows`` caps ``sizes[].size`` when given. Extra keys are fine. The text of the
    record has to be parsed with ``parse_json`` so that bare ``NaN`` tokens are refused;
    non-finite floats that slip in some other way are refused here as well.
    """
    if not isinstance(obj, dict):
        return ["record: must be a JSON object"]
    problems: list[str] = []
    _walk(obj, "record", problems)
    if obj.get("record_version") != RECORD_VERSION or isinstance(obj.get("record_version"), bool):
        problems.append(
            f"record_version: must be {RECORD_VERSION}, got {obj.get('record_version')!r}"
        )
    _text(problems, obj, "pyquivalent_version", "record", limit=MAX_ID)

    sub = _obj(problems, obj, "submission", "record")
    if sub is not None:
        if not safe_id(sub.get("id")):
            problems.append("submission.id: must be a short plain name")
        _text(problems, sub, "content_hash", "submission", limit=MAX_ID)
        _text(problems, sub, "title", "submission", limit=MAX_TITLE)
        if not isinstance(sub.get("normalized"), dict):
            problems.append("submission.normalized: must be an object")

    run = _obj(problems, obj, "run", "record")
    if run is not None:
        for key in RUN_KEYS:
            if key not in run:
                problems.append(f"run.{key}: missing")
        if "id" in run and not safe_id(run["id"]):
            problems.append("run.id: must be a short plain name")
        for key in ("started", "finished", "trigger", "idempotency_key", "compare_version",
                    "compared_at"):  # fmt: skip
            if key in run:
                _text(problems, run, key, "run", limit=MAX_ID)
        if run.get("integrity") not in INTEGRITY_LEVELS:
            problems.append(
                f"run.integrity: must be one of {', '.join(INTEGRITY_LEVELS)}, "
                f"got {run.get('integrity')!r}"
            )

    machine = _obj(problems, obj, "machine", "record")
    if machine is not None:
        _text(problems, machine, "os", "machine", limit=MAX_ID)

    sides = _obj(problems, obj, "sides", "record")
    if sides is not None:
        for x in ("a", "b"):
            side = sides.get(x)
            if not isinstance(side, dict):
                problems.append(f"sides.{x}: must be an object")
            elif not isinstance(side.get("resolved") or [], list):
                problems.append(f"sides.{x}.resolved: must be a list or null")

    envs = _obj(problems, obj, "envs", "record")
    if envs is not None:
        for x in ("a", "b"):
            h = envs.get(x)
            if x not in envs or not (h is None or (isinstance(h, str) and ENV_HASH.fullmatch(h))):
                problems.append(f"envs.{x}: must be null or a sha256: hash")

    sizes = obj.get("sizes")
    if not isinstance(sizes, list):
        problems.append("sizes: must be a list")
    elif len(sizes) > MAX_SIZES:
        problems.append(f"sizes: {len(sizes)} entries (limit {MAX_SIZES})")
    else:
        for i, size in enumerate(sizes):
            _check_size(problems, size, i, max_rows)
    return problems[:MAX_PROBLEMS]


def validate_env_manifest(obj: object) -> list[str]:
    """Problems with a parsed environment manifest: an object within the string caps."""
    if not isinstance(obj, dict):
        return ["env manifest: must be a JSON object"]
    problems: list[str] = []
    _walk(obj, "env", problems)
    return problems
