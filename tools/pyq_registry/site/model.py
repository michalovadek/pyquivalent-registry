"""What the site knows about runs and submissions, and the small pure helpers it needs.

Nothing here produces HTML. Record fields are untrusted text and numbers: the helpers return
plain values (or None) and the page code escapes whatever it prints.
"""

from __future__ import annotations

import hashlib
import math
import re
import warnings
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from pyquivalent import summary

LANGUAGES = {"r": "R", "python": "Python"}
DASH = "—"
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
        """The requested and inferred packages of both sides."""
        return list(dict.fromkeys([*side_packages(self.a), *side_packages(self.b)]))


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


def versions_text(run: Run, x: str, requested: list[str]) -> str:
    """The language version, then the resolved versions of the packages in ``requested``."""
    side = run.side(x)
    lang = LANGUAGES.get(str(side.get("language")), str(side.get("language") or "?"))
    lv = side.get("language_version")
    wanted = {norm(n) for n in requested}
    found = [(lang, lv if isinstance(lv, str) else None)]
    found += [(n, v) for n, v in resolved(run, x) if norm(n) in wanted]
    return ", ".join(f"{n} {v}" if v else n for n, v in found)


@dataclass(frozen=True)
class Cells:
    """One size as the report's table shows it, in the engine's words."""

    size: str = DASH
    difference: str = DASH
    a: str = DASH  # median time per call ± the interquartile range
    b: str = DASH
    compared: str = DASH
    marked: bool = False  # something could not be compared, a side failed or inputs differed

    @property
    def line(self) -> str:
        """The size on one line: how much its values differ and, if it is marked, how many
        were compared."""
        text = f"{self.size}: {self.difference}"
        if self.marked and self.compared not in (DASH, "-"):
            text += f", {self.compared} values compared"
        return text


def cells(size: dict[str, Any]) -> Cells:
    """``size``'s cells. The record is untrusted: one the engine cannot read gives dashes,
    with a warning."""
    n = count(size.get("size"))
    label = f"{n:,} rows" if n is not None else DASH
    try:
        a, b = summary.times(size.get("speed")) if size.get("speed") else (DASH, DASH)
        return Cells(label, summary.difference(size), a, b, summary.compared(size),
                     summary.marked(size))  # fmt: skip
    except Exception as ex:  # noqa: BLE001 - untrusted record content
        warnings.warn(f"skipped the values of a size: {ex!r}", stacklevel=2)
        return Cells(label)


def function_names(code: str) -> list[str]:
    names = {m.group(1) for m in _FUNC_R.finditer(code)}
    names |= {m.group(1) for m in _FUNC_PY.finditer(code)}
    return sorted(names)[:30]


def day(t: datetime) -> str:
    return t.strftime("%Y-%m-%d")
