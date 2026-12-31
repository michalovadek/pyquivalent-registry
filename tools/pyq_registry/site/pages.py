"""HTML for each page. Every string that came from a record or a submission goes through
``e`` (``html.escape``)."""

from __future__ import annotations

import html
import warnings
from collections.abc import Iterable
from typing import Any

from pyquivalent.summary import STATUS_TEXT, format_summary, format_systems

from ..comments import OS_TEXT
from .model import (
    DASH,
    Run,
    Sub,
    as_dict,
    cells,
    day,
    side_packages,
    slug,
    versions_text,
)

REPORT_LINES = 50  # in each list of a run page's report
TIMES = "median time per call ± IQR"


def e(x: object) -> str:
    return html.escape("" if x is None else str(x), quote=True)


def _or_dash(x: object) -> str:
    return e(x) if x not in (None, "") else DASH


def layout(title: str, body: str, *, root: str, scripts: Iterable[str] = ()) -> str:
    js = "".join(f'<script src="{root}static/{s}" defer></script>' for s in scripts)
    return (
        '<!doctype html>\n<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        f"<title>{e(title)} · pyquivalent</title>"
        f'<link rel="stylesheet" href="{root}static/style.css">{js}</head><body>'
        f'<header><a href="{root}index.html">pyquivalent registry</a>'
        f' · <a href="{root}howto/index.html">use the data</a></header>'
        f"<main>{body}</main>"
        "<footer>The registry reports how much two outputs differ and gives no verdict."
        "</footer></body></html>\n"
    )


def _report(record: dict[str, Any], *, lines_max: int = 5) -> str:
    """The report ``pyquivalent run`` prints; a dash, with a warning, for a record it cannot
    read."""
    try:
        return f'<pre class="report">{e(format_summary(record, lines_max=lines_max))}</pre>'
    except Exception as ex:  # noqa: BLE001 - untrusted record content
        warnings.warn(f"skipped a report: {ex!r}", stacklevel=2)
        return f"<p>{DASH}</p>"


def _lines(run: Run) -> str:
    """One line per size: how much its values differ (see ``Cells.line``)."""
    return "<br>".join(e(cells(s).line) for s in run.sizes) or DASH


def _versions_cell(run: Run, sub: Sub) -> str:
    return "<br>".join(
        f"{x.upper()}: {e(versions_text(run, x, side_packages(sub.side(x))))}" for x in ("a", "b")
    )


# ------------------------------------------------------------------ index and search


def index_page(runs: list[tuple[Sub, Run]], *, built: str) -> str:
    rows = []
    for sub, run in runs:
        rows.append(
            f'<tr><td>{day(run.finished)}</td><td><a href="s/{e(sub.id)}/">{e(sub.title)}</a></td>'
            f"<td>{pair_link(sub, '')}</td><td>{_lines(run)}</td>"
            f'<td><a href="r/{e(run.run_id)}/">run</a></td></tr>'
        )
    table = (
        '<table id="latest"><thead><tr><th>date</th><th>comparison</th><th>pair</th>'
        "<th>values differ by at most</th><th></th></tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table>"
        if rows
        else "<p>No runs yet.</p>"
    )
    body = (
        "<h1>Do two implementations agree?</h1>"
        "<p>An automated record of how much the outputs of two implementations of the same "
        "computation differ, and how long each one takes.</p>"
        '<p><label>Search <input id="q" type="search" placeholder="package, function or title">'
        '</label></p><ul id="results"></ul>'
        "<noscript><p>Search needs JavaScript; the latest runs are listed below.</p></noscript>"
        f"<h2>Latest runs</h2>{table}"
        f'<p class="muted">Site built {e(built)}.</p>'
    )
    return layout("Registry", body, root="", scripts=("search.js",))


def pair_slug(sub: Sub) -> str:
    a, b = sub.pair
    return f"{slug(a)}--{slug(b)}"


def pair_link(sub: Sub, root: str) -> str:
    text = f"{e(sub.label('a'))} ↔ {e(sub.label('b'))}"
    return f'<a href="{root}pairs/{e(pair_slug(sub))}/">{text}</a>'


# ------------------------------------------------------------------ pair page


def pair_page(names: tuple[str, str], subs: list[Sub]) -> str:
    """One row per run and size, newest first."""
    rows = []
    entries = sorted(
        ((r, s) for s in subs for r in s.runs), key=lambda t: (t[0].finished, t[0].run_id),
        reverse=True,
    )  # fmt: skip
    for run, sub in entries:
        for size in run.sizes or [{}]:
            c = cells(size)
            rows.append(
                f"<tr><td>{day(run.finished)}</td>"
                f'<td><a href="../../s/{e(sub.id)}/">{e(sub.title)}</a></td>'
                f"<td>{_versions_cell(run, sub)}</td><td>{_or_dash(run.cpu_model)}</td>"
                f"<td>{'! ' if c.marked else ''}{e(c.size)}</td><td>{e(c.difference)}</td>"
                f"<td>{e(c.a)}</td><td>{e(c.b)}</td><td>{e(c.compared)}</td>"
                f'<td><a href="../../r/{e(run.run_id)}/">record</a></td></tr>'
            )
    body = (
        f"<h1>{e(names[0])} ↔ {e(names[1])}</h1><p>Last checked {day(entries[0][0].finished)}.</p>"
        "<table><thead><tr><th>date</th><th>comparison</th><th>versions</th><th>CPU</th>"
        f"<th>size</th><th>differ by at most</th><th>A, {TIMES}</th><th>B, {TIMES}</th>"
        "<th>values compared</th><th></th></tr></thead><tbody>" + "".join(rows) + "</tbody></table>"
    )
    return layout(f"{names[0]} ↔ {names[1]}", body, root="../../")


# ------------------------------------------------------------------ submission page


def _run_rows(sub: Sub) -> str:
    rows = []
    for run in reversed(sub.runs):
        shown = [cells(s) for s in run.sizes]
        times = "<br>".join(e(f"{c.size}: A {c.a}, B {c.b}") for c in shown) or DASH
        rows.append(
            f"<tr><td>{day(run.finished)}</td><td>{_or_dash(run.trigger)}</td>"
            f"<td>{_versions_cell(run, sub)}</td>"
            f"<td>{_or_dash(run.machine.get('os'))}</td><td>{_or_dash(run.cpu_model)}</td>"
            f"<td>{_lines(run)}</td><td>{times}</td>"
            f'<td><a href="../../r/{e(run.run_id)}/">record</a></td></tr>'
        )
    return (
        "<table><thead><tr><th>date</th><th>trigger</th><th>versions</th><th>OS</th><th>CPU</th>"
        f"<th>differ by at most</th><th>{TIMES}</th><th></th></tr>"
        f"</thead><tbody>{''.join(rows)}</tbody></table>"
    )


def _latest_reports(sub: Sub) -> str:
    """One table for the newest run on each operating system, then each run's full report. A
    record that cannot be read hides no other."""
    latest = {str(r.machine.get("os") or DASH): r.record for r in sub.runs}  # oldest first
    good, reports = {}, []
    for os, record in sorted(latest.items()):
        try:
            format_systems({os: record})
            good[os] = record
        except Exception as ex:  # noqa: BLE001 - untrusted record content
            warnings.warn(f"left {os} out of a table: {ex!r}", stacklevel=2)
        name = e(OS_TEXT.get(os, os))
        reports.append(
            f"<details><summary>Full report on {name}</summary>{_report(record)}</details>"
        )
    table = f'<pre class="report">{e(format_systems(good))}</pre>' if good else ""
    return f"<h2>Latest results</h2>{table}{''.join(reports)}"


def submission_page(sub: Sub, variations: list[Sub], parent: Sub | None) -> str:
    var = ""
    if parent is not None:
        var += f'<p>A variation of <a href="../{e(parent.id)}/">{e(parent.title)}</a>.</p>'
    elif sub.variation_of:
        var += f"<p>A variation of submission {e(sub.variation_of)}.</p>"
    if variations:
        var += (
            "<p>Variations: "
            + ", ".join(f'<a href="../{e(v.id)}/">{e(v.title)}</a>' for v in variations)
            + "</p>"
        )
    code = "".join(
        f"<h3>Side {x.upper()}: {e(sub.label(x))}</h3><pre>{e(sub.side(x).get('code'))}</pre>"
        for x in ("a", "b")
    )
    body = (
        f"<h1>{e(sub.title)}</h1><p>{e(sub.description)}</p>"
        f"<p>Pair: {pair_link(sub, '../../')}. Last checked {day(sub.runs[-1].finished)}.</p>"
        f"{var}{_latest_reports(sub)}<h2>Runs</h2>{_run_rows(sub)}<h2>Code</h2>{code}"
    )
    return layout(sub.title, body, root="../../")


# ------------------------------------------------------------------ run page


def _kv(pairs: Iterable[tuple[str, object]]) -> str:
    return "<dl>" + "".join(f"<dt>{e(k)}</dt><dd>{_or_dash(v)}</dd>" for k, v in pairs) + "</dl>"


def _language_version(s: dict[str, Any]) -> object:
    """The language version that ran, and the R version that was wanted if it did not run."""
    lv = s.get("language_version")
    if s.get("resolved_r_fallback") is True and isinstance(s.get("resolved_r"), str):
        return f"{lv or DASH} (R {s['resolved_r']} was wanted, but is not available here)"
    return lv


def _side_block(run: Run, sub: Sub, x: str, manifest: dict[str, Any] | None) -> str:
    s = run.side(x)
    res = ", ".join(
        f"{r.get('name')} {r.get('version') or DASH}"
        for r in (s.get("resolved") or [])
        if isinstance(r, dict)
    )
    install = s.get("install")
    status = install.get("status") if isinstance(install, dict) else None
    env = ""
    pk = manifest.get("packages") if isinstance(manifest, dict) else None
    if isinstance(pk, list) and pk:
        shown = pk[:500]
        lis = "".join(
            f"<li>{e(p.get('name'))} {e(p.get('version'))}</li>"
            for p in shown
            if isinstance(p, dict)
        )
        env = (
            f"<details><summary>environment manifest: {len(pk)} packages</summary>"
            f"<ul>{lis}</ul></details>"
        )
    else:
        env = "<p>Environment manifest: not available.</p>"
    return (
        f"<section><h3>Side {x.upper()}</h3>"
        + _kv(
            [
                ("language", s.get("language")),
                ("language version", _language_version(s)),
                ("implementation", s.get("implementation")),
                ("packages", res or None),
                ("environment", s.get("environment")),
                ("environment hash", s.get("env_hash")),
                ("threads", s.get("threads")),
                ("seed", s.get("seed")),
                ("install", STATUS_TEXT.get(str(status), status)),
            ]
        )
        + env
        + f"<pre>{e(s.get('code'))}</pre></section>"
    )


def run_page(run: Run, sub: Sub, manifests: dict[str, dict[str, Any] | None]) -> str:
    """One run: its report, where and how it ran, and both sides' environments and code."""
    rec = run.record
    r: dict[str, Any] = as_dict(rec.get("run"))
    m = run.machine
    envs: dict[str, Any] = as_dict(rec.get("envs"))
    sides = "".join(_side_block(run, sub, x, manifests.get(str(envs.get(x)))) for x in ("a", "b"))
    body = (
        f'<h1><a href="../../s/{e(sub.id)}/">{e(sub.title)}</a></h1>'
        f"<p>Run {e(run.run_id)}, finished {e(run.finished.strftime('%Y-%m-%d %H:%M UTC'))}. "
        'Everything it measured is in <a href="record.json">record.json</a>.</p>'
        + _report(rec, lines_max=REPORT_LINES)
        + _kv(
            [
                ("trigger", r.get("trigger")),
                ("rerun request", run.request),
                ("integrity", run.integrity),
                ("integrity note", run.integrity_note),
                ("OS", m.get("os")),
                ("OS version", m.get("os_version")),
                ("CPU", run.cpu_model),
                ("cores", m.get("cores")),
                ("memory (bytes)", m.get("memory_bytes")),
                ("pyquivalent version", rec.get("pyquivalent_version")),
                ("compared at", r.get("compared_at")),
            ]
        )
        + f"<h2>Sides</h2>{sides}"
    )
    return layout(f"Run {run.run_id}", body, root="../../")


# ------------------------------------------------------------------ how-to page


def howto_page(site_url: str) -> str:
    url = f"{site_url.rstrip('/')}/data/runs.json" if site_url else "{site_url}/data/runs.json"
    py = (
        "import json, urllib.request\n\n"
        f'url = "{url}"\n'
        "with urllib.request.urlopen(url) as f:\n"
        "    runs = json.load(f)\n"
        'for r in runs[:5]:\n    print(r["finished"], r["title"], r["sizes"])\n'
    )
    r_code = (
        f'runs <- jsonlite::fromJSON("{url}", simplifyVector = FALSE)\n'
        'for (r in head(runs, 5)) cat(r$finished, r$title, "\\n")\n'
    )
    body = (
        "<h1>Use the data</h1><p>Every run is listed, flat, in "
        f"<code>data/runs.json</code>. Each entry has the submission, the packages, the "
        "finish time, the machine, the integrity level, and per size the largest relative "
        "difference as a percentage and in digits of agreement, how many values were compared, "
        "the quartiles of each side's time per call in nanoseconds and the outcomes. Digits are "
        'a number, or <code>"-inf"</code> for an infinite difference.</p>'
        "<p>The full record of a run is at <code>r/&lt;run_id&gt;/record.json</code>. "
        '<a href="https://github.com/michalovadek/pyquivalent/blob/main/docs/records.md">Reading '
        "a record</a> describes it.</p>"
        f"<h2>Python</h2><pre>{e(py)}</pre><h2>R</h2><pre>{e(r_code)}</pre>"
    )
    return layout("Use the data", body, root="../")
