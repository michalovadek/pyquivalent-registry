"""What the site knows about runs and submissions, and the small pure helpers it needs.

Nothing here produces HTML. Record fields are untrusted text and numbers: the helpers return
plain values (or None) and the page code escapes whatever it prints.

Only *current* runs stand for a submission's result (``Sub.latest``, and everything built
from it: badges, search digits, "Last checked", the pair table, the latest runs and the
package pages): runs of the submission as submitted (``state.CURRENT_TRIGGERS``: new,
rotation, retry and a plain ``/rerun``; and ``local``, a record placed by hand from
``pyquivalent run``, which the registry never commits). The ``noise`` check is the weekly
A-vs-A run, never current.
"""

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from pyquivalent.submission import ref_pinned

from ..state import CURRENT_TRIGGERS as _REGISTRY_CURRENT

CURRENT_TRIGGERS = (*_REGISTRY_CURRENT, "local")
LANGUAGES = {"r": "R", "python": "Python"}
DEFAULT_THRESHOLD = 8
_SLUG_BAD = re.compile(r"[^A-Za-z0-9._-]+")
_FUNC_R = re.compile(r"\b[A-Za-z][\w.]*::([A-Za-z.][\w.]*)\s*\(")
_FUNC_PY = re.compile(r"\b[A-Za-z_]\w*\.([A-Za-z_]\w*)\s*\(")


@dataclass(frozen=True)
class Run:
    sid: str
    run_id: str
    finished: datetime
    record: dict[str, Any]
    request: str | None = None  # the /rerun request number (sidecar)

    @property
    def trigger(self) -> str | None:
        return text_of(self.record.get("run"), "trigger")

    @property
    def current(self) -> bool:
        """Whether this run may stand for the submission's current result."""
        return self.trigger in CURRENT_TRIGGERS

    @property
    def integrity_note(self) -> str | None:
        return text_of(self.record.get("run"), "integrity_note")

    @property
    def machine(self) -> dict[str, Any]:
        m = self.record.get("machine")
        return m if isinstance(m, dict) else {}

    @property
    def cpu_model(self) -> str | None:
        return text_of(self.machine, "cpu_model")

    @property
    def integrity(self) -> str | None:
        return text_of(self.record.get("run"), "integrity")

    @property
    def sizes(self) -> list[dict[str, Any]]:
        s = self.record.get("sizes")
        return [x for x in s if isinstance(x, dict)] if isinstance(s, list) else []

    def side(self, x: str) -> dict[str, Any]:
        s = (self.record.get("sides") or {}).get(x)
        return s if isinstance(s, dict) else {}


@dataclass
class Sub:
    id: str
    title: str
    description: str
    a: dict[str, Any]
    b: dict[str, Any]
    variation_of: str | None = None
    runs: list[Run] = field(default_factory=list)  # oldest first, published, not tombstoned

    @property
    def current(self) -> list[Run]:
        """The runs that may stand for the current result, oldest first."""
        return [r for r in self.runs if r.current]

    @property
    def latest(self) -> Run | None:
        """The newest current run: never a noise run."""
        cur = self.current
        return cur[-1] if cur else None

    def side(self, x: str) -> dict[str, Any]:
        return self.a if x == "a" else self.b

    def primary(self, x: str) -> str:
        return primary_name(self.side(x))

    def label(self, x: str) -> str:
        """The package under test with its helpers: ``fixest (+ broom)``."""
        return side_label(self.side(x))

    @property
    def pair(self) -> tuple[str, str]:
        a, b = self.primary("a"), self.primary("b")
        return (a, b) if (a.lower(), a) <= (b.lower(), b) else (b, a)

    def package_names(self) -> list[str]:
        """Requested and inferred packages of both sides, then those the current runs
        resolved."""
        seen: dict[str, None] = {}
        for x in ("a", "b"):
            s = self.side(x)
            for n in side_packages(s):
                seen.setdefault(n)
        for run in self.current:
            for x in ("a", "b"):
                wanted = {norm(n) for n in side_packages(self.side(x))}
                for name, _v in resolved(run, x):
                    if norm(name) in wanted:
                        seen.setdefault(name)
        return list(seen)


def as_dict(x: object) -> dict[str, Any]:
    return x if isinstance(x, dict) else {}


def text_of(d: object, key: str) -> str | None:
    """``d[key]`` if ``d`` is an object and that is a non-empty string, else None."""
    v = as_dict(d).get(key)
    return v if isinstance(v, str) and v else None


def slug(name: str) -> str:
    """A safe path component. When sanitising changes the name, a short hash of the full name
    is appended so that two different names never share a page."""
    name = str(name)
    s = _SLUG_BAD.sub("_", name).strip(".")[:80]
    if s == name:
        return s
    return f"{s or '_'}-{hashlib.sha256(name.encode()).hexdigest()[:8]}"


def norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def finite(x: object) -> float | None:
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return None
    try:
        return float(x) if math.isfinite(x) else None
    except OverflowError:  # an int too large for a float, from an untrusted record
        return None


def count(x: object) -> int | None:
    return x if isinstance(x, int) and not isinstance(x, bool) else None


def pkg_name(ref: str) -> str:
    """Bare name of a requested package: ``cran::fixest``, ``pyfixest>=0.3``, ``o/repo@sha``."""
    ref = ref.strip()
    if "::" in ref:
        ref = ref.split("::", 1)[1]
    ref = re.split(r"[@#(\s<>=!~;\[]", ref, maxsplit=1)[0]
    return ref.rsplit("/", 1)[-1] or ref


def side_packages(side: dict[str, Any]) -> list[str]:
    out: list[str] = []
    for key in ("packages", "inferred"):
        v = side.get(key)
        for ref in v if isinstance(v, list) else []:
            if isinstance(ref, str) and pkg_name(ref) and pkg_name(ref) not in out:
                out.append(pkg_name(ref))
    return out


def primary_name(side: dict[str, Any]) -> str:
    """The package under test: the side's ``subject``, else its first package (requested
    first, then inferred, in the submission's order) that a name can be made of (not a
    commit sha or an archive's file name), else its language. A Python side's frame
    library (pandas unless ``frame`` names another) is the data's format: it is the subject
    only when the side uses nothing else. Python names are written as PEP 503 normalises
    them, since PyFixest and pyfixest are one package."""
    subject = side.get("subject")
    name = subject.strip() if isinstance(subject, str) and subject.strip() else None
    if name is None:
        names = [n for p in side_packages(side) if (n := _package_like(p))]
        if side.get("language") == "python":
            frame = side.get("frame")
            frame = frame if isinstance(frame, str) and frame else "pandas"
            names = [n for n in names if norm(n) != frame] + [n for n in names if norm(n) == frame]
        name = names[0] if names else None
    if name is None:
        lang = side.get("language")
        return lang if isinstance(lang, str) and lang else "unknown"
    return norm(name) if side.get("language") == "python" else name


_SHA40 = re.compile(r"[0-9a-f]{40}")
_ARCHIVE = (".tar.gz", ".tgz", ".zip", ".tar.bz2", ".tar")


def _package_like(name: str) -> str | None:
    """A requested name as a package name: ``fixest.git`` is ``fixest``; a commit sha or an
    archive's file name (the last part of a URL) is no package name."""
    name = name.removesuffix(".git")
    if not name or _SHA40.fullmatch(name) or name.lower().endswith(_ARCHIVE):
        return None
    return name


def helper_names(side: dict[str, Any]) -> list[str]:
    """The side's other packages, which help the one under test (broom tidying a fixest
    model, say). A Python side's frame library is the data's own format, not a helper, and
    what a git or archive URL leaves of a name is no package name."""
    skip = {norm(primary_name(side))}
    if side.get("language") == "python":
        frame = side.get("frame")
        skip.add(frame if isinstance(frame, str) and frame else "pandas")
    out: list[str] = []
    for n in side_packages(side):
        name = _package_like(n)
        if name is not None and norm(name) not in skip and name not in out:
            out.append(name)
    return out


def side_label(side: dict[str, Any]) -> str:
    helpers = helper_names(side)
    return primary_name(side) + (f" (+ {', '.join(helpers)})" if helpers else "")


def resolved(run: Run, x: str) -> list[tuple[str, str | None]]:
    out = []
    for r in run.side(x).get("resolved") or []:
        if isinstance(r, dict) and isinstance(r.get("name"), str):
            v = r.get("version")
            out.append((r["name"], v if isinstance(v, str) else None))
    return out


def versions(run: Run, x: str, requested: list[str]) -> list[tuple[str, str | None]]:
    """Language version first, then the requested packages' resolved versions."""
    side = run.side(x)
    lang = LANGUAGES.get(str(side.get("language")), str(side.get("language") or "?"))
    lv = side.get("language_version")
    out: list[tuple[str, str | None]] = [(lang, lv if isinstance(lv, str) else None)]
    wanted = {norm(n) for n in requested}
    out += [(n, v) for n, v in resolved(run, x) if norm(n) in wanted]
    return out


def versions_text(vs: list[tuple[str, str | None]]) -> str:
    return ", ".join(f"{n} {v}" if v else n for n, v in vs)


_PRE = re.compile(r"\d(?:a|b|c|rc|dev|alpha|beta|pre)\d*(?:\b|$)", re.I)
_BASE = re.compile(r"\d+(?:[.\-]\d+)*")


def version_key(v: str | None) -> tuple[tuple[int, ...], int] | None:
    """Comparable key: the numeric release, then 0 for a pre-release (``1.0rc1``) and 1 for the
    release itself, so a pre-release sorts below the release it precedes."""
    base = _BASE.match((v or "").lstrip("vV"))
    if base is None:
        return None
    nums = tuple(int(n) for n in re.findall(r"\d+", base.group(0)))
    return nums, 0 if _PRE.search(v or "") else 1


def pinned_names(side: dict[str, Any]) -> set[str]:
    """Normalised names of requested packages pinned to one version (never called stale)."""
    lang = str(side.get("language") or "")
    refs = side.get("packages")
    return {
        norm(pkg_name(r))
        for r in (refs if isinstance(refs, list) else [])
        if isinstance(r, str) and ref_pinned(r, lang)
    }


def digits_summary(sizes: list[dict[str, Any]]) -> tuple[float | None, int, int]:
    """Lowest headline digits, the number of sizes without digits, and the not-comparable
    cells in the headlines."""
    ds = [d for s in sizes if (d := size_digits(s)) is not None]
    nc = sum(count((headline(s) or {}).get("not_comparable")) or 0 for s in sizes)
    return (min(ds) if ds else None), len(sizes) - len(ds), nc


def summary_notes(without: int, total: int, nc: int) -> str:
    out = ""
    if without:
        out += f" ({without} of {total} sizes without digits)"
    if nc:
        out += f" ({nc} not comparable)"
    return out


def headline(size: dict[str, Any]) -> dict[str, Any] | None:
    agr = size.get("agreement")
    h = agr.get("headline") if isinstance(agr, dict) else None
    return h if isinstance(h, dict) else None


def size_digits(size: dict[str, Any]) -> float | None:
    h = headline(size)
    return finite(h.get("digits")) if h else None


def one_decimal(x: float) -> str:
    """``x`` to one decimal; a hair below 0 reads "0.0", not "-0.0"."""
    return f"{round(x, 1) + 0.0:.1f}"


def headline_text(h: dict[str, Any] | None) -> str:
    """``N digits on k of m cells; j not comparable``, or an em dash (with the reason)."""
    if not isinstance(h, dict):
        return "—"
    d = finite(h.get("digits"))
    if d is None:
        reason = h.get("reason")
        return f"— ({str(reason).replace('_', ' ')})" if reason else "—"
    text = f"{one_decimal(d)} digits"
    k, m, nc = count(h.get("with_digits")), count(h.get("cells")), count(h.get("not_comparable"))
    if k is not None and m is not None:
        text += f" on {k} of {m} cells"
    if nc:
        text += f"; {nc} not comparable"
    return text


def coverage(size: dict[str, Any]) -> tuple[int, int] | None:
    """Rows compared (aligned) and rows seen on either side, over all tables."""
    al = size.get("alignment")
    tables = al.get("tables") if isinstance(al, dict) else None
    if not isinstance(tables, list) or not tables:
        return None
    k = m = 0
    for t in tables:
        if not isinstance(t, dict):
            continue
        both = count(t.get("aligned_rows")) or 0
        k += both
        m += both + (count(t.get("rows_only_a")) or 0) + (count(t.get("rows_only_b")) or 0)
    return k, m


def coverage_text(size: dict[str, Any]) -> str:
    c = coverage(size)
    return "—" if c is None else f"{c[0]} of {c[1]} rows compared"


READING_TEXT = {
    "a_faster": "A faster",
    "b_faster": "B faster",
    "indistinguishable": "indistinguishable",
}


def ci95(speed: dict[str, Any]) -> tuple[float | None, float | None]:
    """The speed interval's two ends, each None unless a finite number."""
    ci = speed.get("ci95")
    return (finite(ci[0]), finite(ci[1])) if isinstance(ci, list) and len(ci) == 2 else (None, None)


def speed_text(speed: object) -> str:
    """``B/A r [lo, hi] reading``; no reading word when the record has none."""
    if not isinstance(speed, dict):
        return "—"
    r = finite(speed.get("ratio"))
    if r is None:
        return "—"
    text = f"B/A {r:.3f}"
    lo, hi = ci95(speed)
    if lo is None or hi is None:
        return text + " [no interval]"
    text += f" [{lo:.3f}, {hi:.3f}]"
    reading = speed.get("reading")
    if isinstance(reading, str) and reading:
        text += " " + READING_TEXT.get(reading, reading.replace("_", " "))
    return text


def single_process(speed: object) -> bool:
    proto = speed.get("protocol") if isinstance(speed, dict) else None
    return isinstance(proto, dict) and proto.get("ci_basis") == "rounds"


def function_names(code: str) -> list[str]:
    names = {m.group(1) for m in _FUNC_R.finditer(code)}
    names |= {m.group(1) for m in _FUNC_PY.finditer(code)}
    return sorted(names)[:30]


def day(t: datetime) -> str:
    return t.strftime("%Y-%m-%d")
