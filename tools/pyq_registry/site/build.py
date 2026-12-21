"""Build the static site from a registry checkout. Offline: reads files, writes files.

Reuses ``state.load_history`` (which runs are live: tombstones and pending runs are left out)
and ``commit`` for the record and manifest paths. Submission snapshots are read as plain JSON
here because the page needs their text; the snapshot's pinned state is not needed.

Only current runs (``model.Run.current``) feed the badges, the search index, "Last checked",
the pair pages, the package pages and the latest runs. The weekly noise runs (submission
``noise``) get their own page, ``noise/index.html``, and run pages, and stay
out of everything else. ``data/runs.json`` lists every run with its trigger.
"""

from __future__ import annotations

import json
import shutil
import warnings
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from ..commit import env_path, record_path
from ..resolve import NOISE_ID
from ..schema import ENV_HASH, safe_id
from ..state import load_history
from . import pages
from .model import (
    DEFAULT_THRESHOLD,
    Run,
    Sub,
    as_dict,
    ci95,
    count,
    day,
    digits_summary,
    finite,
    function_names,
    headline,
    norm,
    pinned_names,
    resolved,
    side_packages,
    size_digits,
    slug,
    text_of,
    version_key,
)

Key = tuple[tuple[int, ...], int]  # see model.version_key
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
        # without a snapshot, describe the submission by its latest current run if any
        ref = next((r for r in reversed(runs) if r.current), runs[-1] if runs else None)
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


def _newest(subs: dict[str, Sub]) -> dict[tuple[str, str], tuple[Key, str]]:
    """Newest version of each package any record in this repo shows, by (language, name)."""
    best: dict[tuple[str, str], tuple[Key, str]] = {}
    for sub in subs.values():
        for run in sub.runs:
            for x in ("a", "b"):
                lang = _str(run.side(x).get("language"))
                for name, v in resolved(run, x):
                    k = version_key(v)
                    if k is not None and v is not None:
                        cur = best.get((lang, norm(name)))
                        if cur is None or k > cur[0]:
                            best[(lang, norm(name))] = (k, v)
    return best


def _stale(subs: dict[str, Sub]) -> dict[tuple[str, str], dict[str, list[str]]]:
    """For each submission's latest run: requested packages for which another record in this
    repo shows a newer version. No network: only what the registry already holds."""
    newest = _newest(subs)
    out: dict[tuple[str, str], dict[str, list[str]]] = {}
    for sub in subs.values():
        run = sub.latest
        if run is None:
            continue
        notes: dict[str, list[str]] = {"a": [], "b": []}
        for x in ("a", "b"):
            lang = _str(run.side(x).get("language"))
            pinned = pinned_names(sub.side(x))
            wanted = {norm(n) for n in side_packages(sub.side(x))} - pinned
            for name, v in resolved(run, x):
                k, top = version_key(v), newest.get((lang, norm(name)))
                if norm(name) in wanted and k is not None and top is not None and top[0] > k:
                    notes[x].append(f"{name} {top[1]}")
        if notes["a"] or notes["b"]:
            out[(sub.id, run.run_id)] = notes
    return out


def _put(out: Path, rel: str, text: str, report: BuildReport, *, page: bool = False) -> None:
    path = out / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    if page:
        report.pages += 1


def _json(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=1, allow_nan=False) + "\n"


def _size_summary(size: dict[str, Any]) -> dict[str, Any]:
    h = headline(size) or {}
    sp = as_dict(size.get("speed"))
    ci = sp.get("ci95")
    return {
        "size": count(size.get("size")),
        "digits": size_digits(size),
        "cells": count(h.get("cells")),
        "with_digits": count(h.get("with_digits")),
        "not_comparable": count(h.get("not_comparable")),
        "reason": text_of(h, "reason"),
        "ratio": finite(sp.get("ratio")),
        "ci95": list(ci95(sp)) if isinstance(ci, list) and len(ci) == 2 else None,
        "reading": text_of(sp, "reading"),
        "ci_basis": text_of(sp.get("protocol"), "ci_basis"),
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
        "current": run.current,
        "request": run.request,
        "os": run.machine.get("os"),
        "cpu_model": run.cpu_model,
        "integrity": run.integrity,
        "integrity_note": run.integrity_note,
        "sizes": [_size_summary(s) for s in run.sizes],
        "url": f"r/{run.run_id}/",
    }


def _badge(names: tuple[str, str], subs: list[Sub]) -> dict[str, Any]:
    """Counts over every size of the latest current run of each submission in the pair."""
    ok = total = nc = have = 0
    latest = None
    n_subs = 0
    for sub in subs:
        run = sub.latest
        if run is None:
            continue
        n_subs += 1
        latest = run.finished if latest is None else max(latest, run.finished)
        for size in run.sizes:
            total += 1
            d = size_digits(size)
            have += d is not None
            ok += d is not None and d >= DEFAULT_THRESHOLD
        nc += digits_summary(run.sizes)[2]
    without = total - have
    parts = [f"{ok}/{total} sizes ≥ {DEFAULT_THRESHOLD} digits"]
    if without:
        parts.append(f"{without} without digits")
    if nc:
        parts.append(f"{nc} not comparable")
    parts.append(f"across {n_subs} submission{'' if n_subs == 1 else 's'}")
    parts.append(day(latest) if latest else "no runs")
    return {
        "schemaVersion": 1,
        "label": f"{names[0]} ↔ {names[1]}",
        "message": " · ".join(parts),
        "color": "informational",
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
    loaded = _load(root, report)
    noise = loaded.pop(NOISE_ID, None)
    noise_runs = noise.runs if noise is not None else []
    subs = {k: v for k, v in loaded.items() if v.runs}
    stale = _stale(subs)
    live = list(subs.values())

    _put(out, MARKER, "pyq_registry site build\n", report)
    for f in STATIC.iterdir():
        if f.is_file():
            (out / "static").mkdir(exist_ok=True)
            shutil.copyfile(f, out / "static" / f.name)
    _put(out, ".nojekyll", "", report)

    # runs and the flat download: every run, each with its trigger
    every = [(s, r) for s in live for r in s.runs]
    if noise is not None:
        every += [(noise, r) for r in noise_runs]
    entries = sorted(every, key=lambda t: (t[1].finished, t[1].run_id), reverse=True)
    _put(out, "data/runs.json", _json([_run_summary(s, r) for s, r in entries]), report)
    for sub, run in entries:
        manifests: dict[str, dict[str, Any] | None] = {}
        envs = run.record.get("envs")
        for h in (envs or {}).values() if isinstance(envs, dict) else []:
            m = ENV_HASH.fullmatch(h) if isinstance(h, str) else None
            if m:
                path = env_path(root, m.group(1))
                manifests[h] = _read(path, report) if path.exists() else None
        home = ("../../noise/", "A-vs-A noise check") if sub is noise else None
        _put(
            out,
            f"r/{run.run_id}/index.html",
            pages.run_page(run, sub, manifests, home=home),
            report,
            page=True,
        )
    _put(out, "noise/index.html", pages.noise_page(list(reversed(noise_runs))), report, page=True)

    # pairs and badges: submissions with a current run (only these pairs get a page)
    pairs: dict[str, tuple[tuple[str, str], list[Sub]]] = {}
    for sub in live:
        if sub.current:
            pairs.setdefault(pages.pair_slug(sub), (sub.pair, []))[1].append(sub)
    built = set(pairs)

    # submissions
    for sub in subs.values():
        parent = subs.get(sub.variation_of) if sub.variation_of else None
        variations = [v for v in subs.values() if v.variation_of == sub.id]
        _put(
            out, f"s/{sub.id}/index.html",
            pages.submission_page(sub, variations, parent, stale, built), report, page=True,
        )  # fmt: skip

    for key, (names, members) in sorted(pairs.items()):  # the pair pages and badges
        _put(
            out,
            f"pairs/{key}/index.html",
            pages.pair_page(names, members, stale),
            report,
            page=True,
        )
        _put(out, f"badges/{key}.json", _json(_badge(names, members)), report)

    # packages: the versions current runs resolved
    by_pkg: dict[str, tuple[str, list[Sub]]] = {}
    for sub in subs.values():
        for name in sub.package_names():
            by_pkg.setdefault(norm(name), (name, []))[1].append(sub)
    for _key, (name, members) in sorted(by_pkg.items()):
        first: dict[str, tuple[datetime, str]] = {}
        for sub in members:
            for run in sub.current:
                for x in ("a", "b"):
                    for n, v in resolved(run, x):
                        if norm(n) == norm(name) and v:
                            cur = first.get(v)
                            if cur is None or run.finished < cur[0]:
                                first[v] = (run.finished, _str(run.side(x).get("language")))
        seen = [
            (v, day(t), lang)
            for v, (t, lang) in sorted(first.items(), key=lambda kv: kv[1][0], reverse=True)
        ]
        newest = max(first, key=lambda v: version_key(v) or (), default=None)
        _put(
            out, f"packages/{slug(name)}/index.html",
            pages.package_page(name, members, seen, newest if len(first) > 1 else None, built),
            report, page=True,
        )  # fmt: skip

    # search index: digits and date of each submission's latest current run
    index = []
    for sub in subs.values():
        run = sub.latest
        low, without, nc = digits_summary(run.sizes if run else [])
        funcs = sorted(
            {f for x in ("a", "b") for f in function_names(_str(sub.side(x).get("code")))}
        )
        index.append(
            {
                "title": sub.title,
                "packages": sub.package_names(),
                "functions": funcs,
                "url": f"s/{sub.id}/",
                "latest_digits": low,
                "sizes_without_digits": without,
                "not_comparable": nc,
                "latest_date": day(run.finished) if run else None,
            }
        )
    _put(out, "search-index.json", _json(index), report)

    latest = [(s, r) for s, r in entries if s is not noise and r.current]
    _put(
        out,
        "index.html",
        pages.index_page(latest[:LATEST_RUNS], built=day(now), pairs=built),
        report,
        page=True,
    )
    _put(out, "howto/index.html", pages.howto_page(site_url), report, page=True)
