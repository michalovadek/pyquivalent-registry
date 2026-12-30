"""Build the static site from a registry checkout. Offline: reads files, writes files.

``state.load_history`` says which runs are live: tombstones and pending runs are left out.
Submission snapshots are read as plain JSON here because the page needs their text.
"""

from __future__ import annotations

import json
import shutil
import warnings
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from pyquivalent.summary import quartiles

from ..commit import env_path, record_path
from ..schema import ENV_HASH, VALUE_COUNTS, safe_id
from ..state import load_history
from . import pages
from .model import Run, Sub, as_dict, cells, count, day, finite, function_names, side_packages

MARKER = ".pyq-site"
STATIC = Path(__file__).parent / "static"
LATEST_RUNS = 50


@dataclass
class BuildReport:
    pages: int = 0
    warnings: list[str] = field(default_factory=list)


def _read(path: Path, report: BuildReport) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        report.warnings.append(f"skipped unreadable file {path.name}: {e!r}")
        return None


def _str(x: object) -> str:
    return x if isinstance(x, str) else ""


def _load(root: Path, report: BuildReport) -> dict[str, Sub]:
    history = load_history(root)  # its warnings are caught by ``build``

    snapshots: dict[str, dict[str, Any]] = {}
    for path in sorted((root / "submissions").glob("*.json")):
        snap = _read(path, report)
        if isinstance(snap, dict) and safe_id(path.stem):
            snapshots[path.stem] = snap

    subs: dict[str, Sub] = {}
    for sid in sorted(set(history) | set(snapshots)):
        if not safe_id(sid):
            report.warnings.append(f"skipped submission with unsafe id {sid[:40]!r}")
            continue
        runs: list[Run] = []
        for s in history.get(sid, []):
            if not s.published:
                continue
            if not safe_id(s.run_id):
                report.warnings.append(f"skipped run with unsafe id {s.run_id[:40]!r}")
                continue
            rec = _read(record_path(root, sid, s.run_id), report)
            if isinstance(rec, dict):
                runs.append(Run(sid, s.run_id, s.finished, rec, s.request))
        ref = runs[-1] if runs else None  # describes a submission without a snapshot
        meta: dict[str, Any] = snapshots.get(sid) or {}
        if not meta and ref is not None:
            norm_sub = (ref.record.get("submission") or {}).get("normalized")
            meta = norm_sub if isinstance(norm_sub, dict) else {}
        rec_sub = ref.record.get("submission") if ref is not None else None
        rec_sub = rec_sub if isinstance(rec_sub, dict) else {}
        a, b = meta.get("a"), meta.get("b")
        subs[sid] = Sub(
            id=sid,
            title=_str(meta.get("title")) or _str(rec_sub.get("title")) or f"Submission {sid}",
            description=_str(meta.get("description")),
            a=a if isinstance(a, dict) else (ref.side("a") if ref is not None else {}),
            b=b if isinstance(b, dict) else (ref.side("b") if ref is not None else {}),
            variation_of=_str(meta.get("variation_of")) or None,
            runs=runs,
        )
    return subs


def _put(out: Path, rel: str, text: str, report: BuildReport, *, page: bool = False) -> None:
    path = out / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    if page:
        report.pages += 1


def _json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=1, allow_nan=False) + "\n"


def _size_summary(size: dict[str, Any]) -> dict[str, Any]:
    shown = cells(size)
    values = as_dict(as_dict(size.get("agreement")).get("values"))
    digits = as_dict(as_dict(size.get("agreement")).get("headline")).get("digits")
    return {
        "size": count(size.get("size")),
        "differ_by_at_most": shown.difference,
        "digits": digits if digits == "-inf" else finite(digits),
        **{k: count(values.get(k)) for k in VALUE_COUNTS},
        "not_comparable": shown.marked,
        "per_call_ns": {x: quartiles(size.get("speed"), x) for x in ("a", "b")},
        "outcomes": [o for o in size.get("outcomes") or [] if isinstance(o, str)],
    }


def _run_summary(sub: Sub, run: Run) -> dict[str, Any]:
    r = as_dict(run.record.get("run"))
    return {
        "submission_id": sub.id,
        "run_id": run.run_id,
        "title": sub.title,
        "pair": list(sub.pair),
        "packages": {x: side_packages(sub.side(x)) for x in ("a", "b")},
        "finished": run.finished.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "trigger": r.get("trigger") if isinstance(r.get("trigger"), str) else None,
        "request": run.request,
        "os": run.machine.get("os"),
        "cpu_model": run.cpu_model,
        "integrity": run.integrity,
        "integrity_note": run.integrity_note,
        "sizes": [_size_summary(s) for s in run.sizes],
        "url": f"r/{run.run_id}/",
    }


def _prepare_out(out: Path) -> None:
    """``out`` must be empty, absent, or hold a previous build (the marker file); a previous
    build is removed first so the result is exactly the current site."""
    if out.exists():
        if not out.is_dir():
            raise ValueError(f"{out} is not a directory")
        entries = list(out.iterdir())
        if entries and not (out / MARKER).is_file():
            raise ValueError(f"{out} is not empty and holds no previous site build ({MARKER})")
        for p in entries:
            if p.is_dir() and not p.is_symlink():
                shutil.rmtree(p)
            else:
                p.unlink()
    out.mkdir(parents=True, exist_ok=True)


def build(repo_root: Path, out: Path, *, site_url: str, now: datetime) -> BuildReport:
    """Write the site for the registry at ``repo_root`` into ``out``.

    Only submissions with a published, live run get pages; ``out`` is rebuilt from scratch."""
    root, out = Path(repo_root), Path(out)
    report = BuildReport()
    _prepare_out(out)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        _build(root, out, site_url, now, report)
    report.warnings += [str(w.message) for w in caught]
    return report


def _build(root: Path, out: Path, site_url: str, now: datetime, report: BuildReport) -> None:
    subs = {k: v for k, v in _load(root, report).items() if v.runs}
    _put(out, MARKER, "pyq_registry site build\n", report)
    shutil.copytree(STATIC, out / "static")
    _put(out, ".nojekyll", "", report)

    # runs and the flat download
    every = [(s, r) for s in subs.values() for r in s.runs]
    entries = sorted(every, key=lambda t: (t[1].finished, t[1].run_id), reverse=True)
    _put(out, "data/runs.json", _json([_run_summary(s, r) for s, r in entries]), report)
    for sub, run in entries:
        manifests: dict[str, dict[str, Any] | None] = {}
        for h in as_dict(run.record.get("envs")).values():
            m = ENV_HASH.fullmatch(h) if isinstance(h, str) else None
            if m:
                path = env_path(root, m.group(1))
                manifests[h] = _read(path, report) if path.exists() else None
        page = pages.run_page(run, sub, manifests)
        _put(out, f"r/{run.run_id}/index.html", page, report, page=True)
        # the report on that page refers to this file
        _put(out, f"r/{run.run_id}/record.json", _json(run.record), report)

    pairs: dict[str, tuple[tuple[str, str], list[Sub]]] = {}
    index = []
    for sub in subs.values():
        pairs.setdefault(pages.pair_slug(sub), (sub.pair, []))[1].append(sub)
        parent = subs.get(sub.variation_of) if sub.variation_of else None
        variations = [v for v in subs.values() if v.variation_of == sub.id]
        page = pages.submission_page(sub, variations, parent)
        _put(out, f"s/{sub.id}/index.html", page, report, page=True)
        run = sub.runs[-1]
        index.append(
            {
                "title": sub.title,
                "packages": sub.package_names(),
                "functions": sorted(
                    {f for x in ("a", "b") for f in function_names(_str(sub.side(x).get("code")))}
                ),
                "url": f"s/{sub.id}/",
                "latest": [cells(s).line for s in run.sizes],
                "latest_date": day(run.finished),
            }
        )
    for key, (names, members) in pairs.items():
        _put(out, f"pairs/{key}/index.html", pages.pair_page(names, members), report, page=True)
    _put(out, "search-index.json", _json(index), report)
    _put(out, "index.html", pages.index_page(entries[:LATEST_RUNS], built=day(now)), report,
         page=True)  # fmt: skip
    _put(out, "howto/index.html", pages.howto_page(site_url), report, page=True)
