"""HTML for each page. Every string that came from a record or a submission goes through
``e`` (``html.escape``); the numbers are formatted here from checked values."""

from __future__ import annotations

import html
import math
import warnings
from collections.abc import Callable, Iterable
from typing import Any

from pyquivalent.summary import STATUS_TEXT, format_summary

from ..noise import times_apart
from ..runflow import OS_TEXT
from .model import (
    DASH,
    DEFAULT_THRESHOLD,
    Run,
    Sub,
    as_dict,
    cells,
    day,
    digits_of,
    one_decimal,
    side_packages,
    size_digits,
    slug,
    versions,
    versions_text,
)

THRESHOLDS = tuple(range(1, 16))
REPORT_LINES = 50  # in each list of a run page's report
TIMES = "median time per call ± IQR/2"


def e(x: object) -> str:
    return html.escape("" if x is None else str(x), quote=True)


def _safe(fn: Callable[[dict[str, Any]], str]) -> Callable[[dict[str, Any]], str]:
    """A malformed record loses the one section it breaks, with a warning, not the build."""

    def wrapper(size: dict[str, Any]) -> str:
        try:
            return fn(size)
        except Exception as ex:  # noqa: BLE001 - untrusted record content
            warnings.warn(
                f"skipped {getattr(fn, '__name__', 'size').strip('_')} section: {ex!r}",
                stacklevel=2,
            )
            return f"<p>{DASH}</p>"

    return wrapper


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


def _num_attr(d: float | None) -> str:
    if d is None:
        return ""
    return "-Infinity" if d == -math.inf else f"{d:.6g}"  # as JavaScript's parseFloat reads it


def mark(d: float | None) -> str:
    if d is None:
        return DASH
    return "✓" if d >= DEFAULT_THRESHOLD else "✗"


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


def _stale_text(notes: list[str]) -> str:
    return "".join(f' <span class="stale">newer version seen: {e(n)}</span>' for n in notes)


def _versions_cell(run: Run, sub: Sub, notes: dict[str, list[str]] | None) -> str:
    parts = []
    for x in ("a", "b"):
        vs = versions(run, x, side_packages(sub.side(x)))
        parts.append(f"{x.upper()}: {e(versions_text(vs))}")
        if notes:
            parts.append(_stale_text(notes.get(x, [])))
    return "<br>".join(p for p in parts if p)


def _outcome_words(outcomes: object) -> str:
    if not isinstance(outcomes, list) or not outcomes:
        return "none"
    return ", ".join(e(str(o).replace("_", " ")) for o in outcomes)


# ------------------------------------------------------------------ index and search


def index_page(runs: list[tuple[Sub, Run]], *, built: str, pairs: set[str]) -> str:
    rows = []
    for sub, run in runs:
        rows.append(
            f'<tr><td>{day(run.finished)}</td><td><a href="s/{e(sub.id)}/">{e(sub.title)}</a></td>'
            f"<td>{pair_link(sub, '', pairs)}</td><td>{_lines(run)}</td>"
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
        '<p>The <a href="noise/">weekly A-vs-A noise check</a> runs the same code on both '
        "sides, to show how noisy the times are.</p>"
        f'<p class="muted">Site built {e(built)}.</p>'
    )
    return layout("Registry", body, root="", scripts=("search.js",))


def pair_slug(sub: Sub) -> str:
    a, b = sub.pair
    return f"{slug(a)}--{slug(b)}"


def pair_link(sub: Sub, root: str, pairs: set[str]) -> str:
    """``A ↔ B``, linked to the pair page when it is built (``pairs``: the built slugs; a
    pair page exists only for pairs with a current run)."""
    text = f"{e(sub.label('a'))} ↔ {e(sub.label('b'))}"
    key = pair_slug(sub)
    if key not in pairs:
        return text
    return f'<a href="{root}pairs/{e(key)}/">{text}</a>'


# ------------------------------------------------------------------ pair page


def pair_page(
    names: tuple[str, str],
    subs: list[Sub],
    stale: dict[tuple[str, str], dict[str, list[str]]],
) -> str:
    """One row per current run and size, newest first. ``stale[(sid, run_id)]`` has the
    newer-version notes (only for each submission's latest run)."""
    rows = []
    entries = sorted(
        ((r, s) for s in subs for r in s.current), key=lambda t: (t[0].finished, t[0].run_id),
        reverse=True,
    )  # fmt: skip
    for run, sub in entries:
        notes = stale.get((sub.id, run.run_id))
        sizes = run.sizes or [{}]
        for size in sizes:
            d, c = size_digits(size), cells(size)
            rows.append(
                f'<tr data-digits="{_num_attr(d)}"><td>{day(run.finished)}</td>'
                f'<td><a href="../../s/{e(sub.id)}/">{e(sub.title)}</a></td>'
                f"<td>{_versions_cell(run, sub, notes)}</td>"
                f"<td>{_or_dash(run.cpu_model)}</td><td>{_or_dash(run.integrity)}</td>"
                f"<td>{'! ' if c.marked else ''}{e(c.size)}</td><td>{e(c.difference)}</td>"
                f'<td class="mark">{mark(d)}</td><td>{e(c.a)}</td><td>{e(c.b)}</td>'
                f"<td>{e(c.compared)}</td>"
                f'<td><a href="../../r/{e(run.run_id)}/">record</a></td></tr>'
            )
    options = "".join(
        f'<option value="{t}"{" selected" if t == DEFAULT_THRESHOLD else ""}>{t}</option>'
        for t in THRESHOLDS
    )
    last = max((r.finished for s in subs for r in s.current), default=None)
    body = (
        f"<h1>{e(names[0])} ↔ {e(names[1])}</h1>"
        f"<p>Last checked {day(last) if last else DASH}.</p>"
        f'<p><label>Threshold <select id="threshold">{options}</select> digits.</label> '
        f'<span class="muted">The marks show ✓ when the values agree to at least this many digits, '
        f"✗ when they agree to fewer, and {DASH} when no numbers were compared. A difference of "
        "0.000001% is 8 digits.</span></p>"
        '<table id="runs"><thead><tr><th>date</th><th>comparison</th>'
        "<th>versions</th><th>CPU</th><th>integrity</th><th>size</th><th>differ by at most</th>"
        f"<th>at threshold</th><th>A, {TIMES}</th><th>B, {TIMES}</th><th>values compared</th>"
        "<th></th></tr></thead><tbody>" + "".join(rows) + "</tbody></table>"
    )
    return layout(f"{names[0]} ↔ {names[1]}", body, root="../../", scripts=("threshold.js",))


# ------------------------------------------------------------------ package page


def package_page(
    name: str,
    subs: list[Sub],
    seen: list[tuple[str, str, str]],
    newer: str | None,
    pairs: set[str],
) -> str:
    """``seen``: (version, first date, language) for each version of the package in the
    current runs. ``pairs``: the pair pages built (see ``pair_link``)."""
    items = "".join(
        f'<li><a href="../../s/{e(s.id)}/">{e(s.title)}</a> ({pair_link(s, "../../", pairs)})</li>'
        for s in subs
    )
    vrows = "".join(
        f"<tr><td>{e(v)}</td><td>{e(lang)}</td><td>{e(first)}</td></tr>" for v, first, lang in seen
    )
    note = f"<p>Newer version seen in these records: {e(newer)}.</p>" if newer else ""
    body = f"<h1>{e(name)}</h1>{note}<h2>Comparisons</h2><ul>{items}</ul><h2>Versions seen</h2>" + (
        "<table><thead><tr><th>version</th><th>language</th><th>first seen</th></tr></thead>"
        f"<tbody>{vrows}</tbody></table>"
        if vrows
        else "<p>No versions recorded yet.</p>"
    )
    return layout(name, body, root="../../")


# ------------------------------------------------------------------ submission page


def _run_rows(sub: Sub, runs: list[Run], stale: dict[tuple[str, str], dict[str, list[str]]]) -> str:
    rows = []
    for run in reversed(runs):
        notes = stale.get((sub.id, run.run_id))
        shown = [cells(s) for s in run.sizes]
        times = "<br>".join(e(f"{c.size}: A {c.a}, B {c.b}") for c in shown) or DASH
        rows.append(
            f"<tr><td>{day(run.finished)}</td><td>{_or_dash(run.trigger)}</td>"
            f"<td>{_versions_cell(run, sub, notes)}</td>"
            f"<td>{_or_dash(run.machine.get('os'))}</td><td>{_or_dash(run.cpu_model)}</td>"
            f"<td>{_or_dash(run.integrity)}</td><td>{_lines(run)}</td><td>{times}</td>"
            f'<td><a href="../../r/{e(run.run_id)}/">record</a></td></tr>'
        )
    if not rows:
        return ""
    return (
        "<table><thead><tr><th>date</th><th>trigger</th><th>versions</th><th>OS</th><th>CPU</th>"
        f"<th>integrity</th><th>differ by at most</th><th>{TIMES}</th><th></th></tr>"
        f"</thead><tbody>{''.join(rows)}</tbody></table>"
    )


def _latest_reports(sub: Sub) -> str:
    """The report of the newest current run on each operating system."""
    latest = {str(r.machine.get("os") or DASH): r for r in sub.current}  # oldest first
    return "".join(
        f"<h2>Result on {e(OS_TEXT.get(os, os))}</h2>{_report(latest[os].record)}"
        for os in sorted(latest)
    )


def submission_page(
    sub: Sub,
    variations: list[Sub],
    parent: Sub | None,
    stale: dict[tuple[str, str], dict[str, list[str]]],
    pairs: set[str],
) -> str:
    """``pairs``: the pair pages built; a submission with no current run may have no pair
    page, and then its pair is named without a link."""
    current = _run_rows(sub, sub.current, stale)
    last = sub.latest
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
        f"<p>Pair: {pair_link(sub, '../../', pairs)}. "
        f"Last checked {day(last.finished) if last else DASH}.</p>"
        f"{var}{_latest_reports(sub)}<h2>Runs</h2>"
        + (current or "<p>No runs of the submission as submitted yet.</p>")
        + f"<h2>Code</h2>{code}"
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


@_safe
def _alignment_block(size: dict[str, Any]) -> str:
    al = size.get("alignment")
    if not isinstance(al, dict):
        return f"<p>{DASH}</p>"
    rows = "".join(
        f"<tr><td>{e(t.get('name'))}</td><td>{e(t.get('aligned_rows'))}</td>"
        f"<td>{e(t.get('rows_only_a'))}</td><td>{e(t.get('rows_only_b'))}</td>"
        f"<td>{_outcome_words(t.get('outcomes'))}</td></tr>"
        for t in al.get("tables") or []
        if isinstance(t, dict)
    )
    return (
        "<table><thead><tr><th>table</th><th>rows matched</th><th>only in A</th>"
        f"<th>only in B</th><th>outcomes</th></tr></thead><tbody>{rows}</tbody></table>"
    )


@_safe
def _agreement_table(size: dict[str, Any]) -> str:
    agr = size.get("agreement")
    if not isinstance(agr, dict):
        return f"<p>{DASH}</p>"
    rows = []
    for t in agr.get("tables") or []:
        if not isinstance(t, dict):
            continue
        for c in t.get("columns") or []:
            if not isinstance(c, dict):
                continue
            w, p50 = digits_of(c.get("worst")), digits_of(c.get("p50"))
            kind = f"{e(c.get('kind'))}{' (p-value)' if c.get('derived') is True else ''}"
            rows.append(
                f"<tr><td>{e(t.get('table'))}</td><td>{e(c.get('column'))}</td>"
                f"<td>{kind}</td><td>{e(c.get('n'))}</td>"
                f"<td>{DASH if w is None else one_decimal(w)}</td>"
                f"<td>{DASH if p50 is None else one_decimal(p50)}</td>"
                f"<td>{e(c.get('mismatches'))}</td><td>{e(c.get('not_comparable'))}</td></tr>"
            )
    if not rows:
        return f"<p>{DASH}</p>"
    return (
        "<table><thead><tr><th>table</th><th>column</th><th>kind</th><th>values</th>"
        "<th>fewest digits</th><th>median digits</th><th>text that differs</th>"
        f"<th>missing on one side</th></tr></thead><tbody>{''.join(rows)}</tbody></table>"
    )


def _rows_table(columns: object, rows: object) -> str:
    if not isinstance(columns, list) or not isinstance(rows, list):
        return ""
    head = "".join(f"<th>{e(c)}</th>" for c in columns)
    body = "".join(
        "<tr>" + "".join(f"<td>{e(v)}</td>" for v in r) + "</tr>"
        for r in rows
        if isinstance(r, list)
    )
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


@_safe
def _extracts(size: dict[str, Any]) -> str:
    ex = size.get("extracts")
    if not isinstance(ex, dict):
        return f"<p>{DASH}</p>"
    out = []
    for x in ("a", "b"):
        tables = ex.get(x)
        for name, t in tables.items() if isinstance(tables, dict) else []:
            if not isinstance(t, dict):
                continue
            trunc = " (truncated)" if t.get("truncated") else ""
            out.append(
                f"<h5>Side {x.upper()}, table {e(name)}: {e(t.get('nrows'))} rows{trunc}</h5>"
                + _rows_table(t.get("columns"), t.get("rows"))
            )
    worst = ex.get("worst_rows")
    for w in worst if isinstance(worst, list) else []:
        if not isinstance(w, dict):
            continue
        rows = "".join(
            f"<tr><td>{e(', '.join(map(str, r.get('key') or [])))}</td><td>{e(r.get('a'))}</td>"
            f"<td>{e(r.get('b'))}</td>"
            f"<td>{DASH if (d := digits_of(r.get('digits'))) is None else one_decimal(d)}</td></tr>"
            for r in w.get("rows") or []
            if isinstance(r, dict)
        )
        out.append(
            f"<h5>Most differing values: {e(w.get('table'))}.{e(w.get('column'))}</h5>"
            "<table><thead><tr><th>key</th><th>A</th><th>B</th><th>digits</th></tr></thead>"
            f"<tbody>{rows}</tbody></table>"
        )
    return "".join(out) or f"<p>{DASH}</p>"


@_safe
def _input_check(size: dict[str, Any]) -> str:
    ic = size.get("input_check")
    if not isinstance(ic, dict):
        return f"<p>Input check: {DASH}</p>"
    matched = ic.get("matched")
    state = (
        "both sides received the same data"
        if matched is True
        else ("the sides received different data" if matched is False else DASH)
    )
    diffs = "".join(
        f"<li>side {e(str(d.get('side')).upper())}: {e(d.get('column') or '(rows)')}, "
        f"{e(d.get('field') or '/'.join(map(str, d.get('fields') or [])))}</li>"
        for d in ic.get("differences") or []
        if isinstance(d, dict)
    )
    return f"<p>Input check: {e(state)}.</p>" + (f"<ul>{diffs}</ul>" if diffs else "")


def _size_block(size: dict[str, Any]) -> str:
    sides = as_dict(size.get("sides"))
    status = ", ".join(
        f"{x.upper()}: {e(STATUS_TEXT.get(str(st), st))}"
        for x in ("a", "b")
        if isinstance(sides.get(x), dict) and (st := sides[x].get("status")) is not None
    )
    c = cells(size)
    return (
        f'<section class="size"><h3>{e(c.size)}</h3>'
        f"<p>Statuses: {status or DASH}. Outcomes: {_outcome_words(size.get('outcomes'))}.</p>"
        f"{_input_check(size)}"
        f"{_warnings_block(size)}"
        f"<h4>Digits of agreement</h4>{_agreement_table(size)}"
        f"<h4>Matching</h4>{_alignment_block(size)}"
        f"<h4>Output samples</h4>{_extracts(size)}</section>"
    )


WARNINGS_SHOWN = 20  # per side, as the record keeps them


@_safe
def _warnings_block(size: dict[str, Any]) -> str:
    """Each side's warnings, raised during its calls (``sizes[].sides.<x>.warnings``)."""
    sides = as_dict(size.get("sides"))
    items, capped = [], []
    for x in ("a", "b"):
        side = as_dict(sides.get(x))
        ws = side.get("warnings")
        texts = [w for w in ws if isinstance(w, str) and w] if isinstance(ws, list) else []
        items += [f"<li>{x.upper()}: {e(w[:500])}</li>" for w in texts[:WARNINGS_SHOWN]]
        if texts and side.get("warnings_capped") is True:
            capped.append(x.upper())
    if not items:
        return ""
    note = "".join(
        f'<p class="muted">{x} raised more distinct warnings than are kept.</p>' for x in capped
    )
    return (
        "<h4>Warnings</h4><p>Raised during the calls, each listed once:</p>"
        f"<ul>{''.join(items)}</ul>{note}"
    )


def run_page(
    run: Run,
    sub: Sub,
    manifests: dict[str, dict[str, Any] | None],
    *,
    home: tuple[str, str] | None = None,
) -> str:
    """The full record. ``home`` is the (link, title) of the page the run belongs to, by
    default its submission page."""
    rec = run.record
    r: dict[str, Any] = as_dict(rec.get("run"))
    m = run.machine
    envs: dict[str, Any] = as_dict(rec.get("envs"))
    sides = "".join(_side_block(run, sub, x, manifests.get(str(envs.get(x)))) for x in ("a", "b"))
    href, title = home or (f"../../s/{e(sub.id)}/", sub.title)
    body = (
        f'<h1><a href="{href}">{e(title)}</a></h1>'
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
        + f"<h2>Sides</h2>{sides}<h2>Sizes</h2>"
        + ("".join(_size_block(s) for s in run.sizes) or f"<p>{DASH}</p>")
    )
    return layout(f"Run {run.run_id}", body, root="../../")


# ------------------------------------------------------------------ noise page


def noise_page(runs: list[Run]) -> str:
    """The weekly A-vs-A runs, newest first: the same code on both sides, so the two times
    should be close."""
    rows = []
    for run in runs:
        for size in run.sizes or [{}]:
            c = cells(size)
            apart = times_apart(size.get("speed"))
            overlap = DASH if apart is None else ("no" if apart else "yes")
            rows.append(
                f"<tr><td>{day(run.finished)}</td><td>{_or_dash(run.cpu_model)}</td>"
                f"<td>{e(c.size)}</td><td>{e(c.a)}</td><td>{e(c.b)}</td><td>{overlap}</td>"
                f'<td><a href="../r/{e(run.run_id)}/">record</a></td></tr>'
            )
    table = (
        f"<table><thead><tr><th>date</th><th>CPU</th><th>size</th><th>A, {TIMES}</th>"
        f"<th>B, {TIMES}</th><th>overlap</th><th></th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table>"
        if rows
        else "<p>No noise runs yet.</p>"
    )
    body = (
        "<h1>A-vs-A noise check</h1><p>Every week the registry runs the same code on both "
        "sides (numpy <code>lstsq</code>, on Linux). The two times differ only by noise, so "
        "the ranges given by ± should overlap. These runs are not comparisons and appear on no "
        "pair, package or search page.</p>" + table
    )
    return layout("A-vs-A noise check", body, root="../")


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
        "<p>Each entry also has its <code>trigger</code>, and <code>current</code> says "
        "whether it may stand for the submission's current result. Runs of the submission "
        "as submitted (<code>new</code>, <code>rotation</code>, <code>retry</code>, "
        "<code>rerun</code>) are current. A <code>noise</code> run is the weekly A-vs-A check; "
        "filter it out before you summarise a pair.</p>"
        f"<h2>Python</h2><pre>{e(py)}</pre><h2>R</h2><pre>{e(r_code)}</pre>"
    )
    return layout("Use the data", body, root="../")
