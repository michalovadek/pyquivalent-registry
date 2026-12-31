"""Parse a GitHub issue-form body into a pyquivalent submission.

GitHub renders each form answer as ``### <label>``, a blank line and the value. The labels are
read from the form template itself (``comparison.yml``) so the parser cannot drift from the form.
"""

from __future__ import annotations

import ast
import functools
import re
import symtable
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from pyquivalent.submission import VERSION, Submission, SubmissionError, parse_submission

from . import config

TEMPLATE_PATH = Path(".github") / "ISSUE_TEMPLATE" / "comparison.yml"  # in the repository
MAX_BODY_CHARS = 65_536  # GitHub's own cap on an issue body
NO_RESPONSE = "_No response_"

# Form fields that must be filled in, with the wording used when they are not.
_REQUIRED = {
    "a_code": "Side A code is empty",
    "b_code": "Side B code is empty",
    "data": "Data is empty",
}
_FENCE_OPEN = re.compile(r"^ {0,3}(`{3,}|~{3,})[^`]*$")
# Greedy, with the trailing blanks stripped in code: a lazy ``(.*?)\s*$`` backtracks over
# every blank of the line, which is quadratic in its length (a long line of spaces in the
# issue body took seconds).
_CHECK = re.compile(r"^\s*[-*]\s+\[([ xX])\]\s+(.*)$")


@dataclass
class ParsedIssue:
    fields: dict[str, str] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)


@functools.cache
def _form(path: Path) -> Any:
    """The parsed form template (read once per process: it is the same for every issue)."""
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def field_labels(template: Path | None = None) -> dict[str, str]:
    """Map form field id -> label for every field that is rendered into the issue body."""
    doc = _form(Path(template or config.repo_root() / TEMPLATE_PATH))
    out: dict[str, str] = {}
    for item in doc.get("body", []):
        if item.get("type") == "markdown" or "id" not in item:
            continue
        out[item["id"]] = item["attributes"]["label"]
    return out


def field_options(template: Path | None = None) -> dict[str, list[str]]:
    """Map dropdown field id -> its allowed values, lower-cased."""
    doc = _form(Path(template or config.repo_root() / TEMPLATE_PATH))
    return {
        item["id"]: [str(o).lower() for o in item["attributes"]["options"]]
        for item in doc.get("body", [])
        if item.get("type") == "dropdown"
    }


def _split(
    lines: list[str], headers: dict[str, str], *, track_fences: bool
) -> tuple[dict[str, list[str]], list[str]]:
    """Split on lines equal to a known ``### label``; with ``track_fences``, not inside fences.

    Returns the sections and problems: an unknown ``### `` header outside a fence ends the current
    section and is reported, and so is a known header that appears twice (the first one wins).
    """
    sections: dict[str, list[str]] = {}
    problems: list[str] = []
    current: list[str] | None = None
    fence: str | None = None
    for line in lines:
        if track_fences:
            s = line.strip()
            if fence is None:
                m = _FENCE_OPEN.match(line)
                if m:
                    fence = m.group(1)
            elif s and set(s) == {fence[0]} and len(s) >= len(fence):
                fence = None
                if current is not None:
                    current.append(line)
                continue
        if fence is None and line.startswith("### "):
            fid = headers.get(line.rstrip())
            if fid is None:
                problems.append(f"unexpected section '{line[4:].strip()}'")
                current = None
            elif fid in sections:
                problems.append(f"section '{line[4:].strip()}' appears more than once")
                current = None
            else:
                current = sections[fid] = []
        elif current is not None:
            current.append(line)
    return sections, problems


def _clean(lines: list[str]) -> str:
    """Trim blank edges, map ``_No response_`` to empty, strip one surrounding code fence."""
    return _unfence(lines)[0]


def _unfence(lines: list[str]) -> tuple[str, str | None]:
    """``_clean``'s text, and what the fence it took off names (None: there was no fence)."""
    while lines and not lines[0].strip():
        lines = lines[1:]
    while lines and not lines[-1].strip():
        lines = lines[:-1]
    text = "\n".join(lines)
    if text.strip() == NO_RESPONSE:
        return "", None
    if len(lines) >= 2:
        m = _FENCE_OPEN.match(lines[0])
        last = lines[-1].strip()
        if m and last and set(last) == {m.group(1)[0]} and len(last) >= len(m.group(1)):
            return "\n".join(lines[1:-1]), lines[0].strip().lstrip("`~").strip().lower()
    return text, None


_LANGUAGES = {"r": "r", "python": "python", "py": "python"}
_PYTHON_LINE = re.compile(r"^(?:async def|class|def|from|import)\s", re.MULTILINE)
_R_CODE = re.compile(r"\bfunction\s*\(|\\\(|<-|^library\(", re.MULTILINE)


def _code(lines: list[str]) -> tuple[str, str | None]:
    """A side's code without its fence, and the language the fence names. The form fences
    what is pasted as ``text``; the author's own fence may be inside that one."""
    text, tag = _unfence(lines)
    if tag == "text":
        inner, typed = _unfence(text.split("\n"))
        if typed is not None:
            text, tag = inner, typed
    return text, _LANGUAGES.get(tag or "")


def language_of(code: str) -> str | None:
    """``"r"`` or ``"python"``, or None when the code shows neither or could be both. An R side
    always has a function in it, and a Python side a ``def`` or an ``import``."""
    python, r = _PYTHON_LINE.search(code), _R_CODE.search(code)
    if python and r:  # such as R code in a Python string
        try:
            ast.parse(code)
        except (SyntaxError, ValueError):
            return None
    return "python" if python else "r" if r else None


def parse_issue_body(body: str, *, template: Path | None = None) -> ParsedIssue:
    """Extract the form fields from an issue body; report what is missing in plain language."""
    labels = field_labels(template)
    headers = {f"### {label}": fid for fid, label in labels.items()}
    parsed = ParsedIssue()
    if len(body) > MAX_BODY_CHARS:
        parsed.problems.append(
            f"The issue is too long ({len(body):,} characters; the limit is {MAX_BODY_CHARS:,})"
        )
        return parsed
    lines = body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    sections, found = _split(lines, headers, track_fences=True)
    plain, plain_found = _split(lines, headers, track_fences=False)
    if len(sections) < len(plain):
        # An unclosed fence swallowed later sections: fall back to plain header matching.
        sections, found = plain, plain_found
    if not sections:
        parsed.problems.append(
            "This issue was not created with the submission form, so it cannot be read. "
            "Please open a new issue using the form"
        )
        return parsed
    parsed.problems.extend(found)
    parsed.fields = {fid: _clean(sections.get(fid, [])) for fid in labels}
    for side in ("a", "b"):
        code, language = _code(sections.get(f"{side}_code", []))
        parsed.fields[f"{side}_code"] = code
        parsed.fields[f"{side}_language"] = language or language_of(code) or ""
        if code and not parsed.fields[f"{side}_language"]:
            parsed.problems.append(
                f"I cannot tell whether the Side {side.upper()} code is R or Python. Please put it "
                "in a fenced block that names the language, r or python"
            )
    options = field_options(template)
    for fid, allowed in options.items():
        value = parsed.fields.get(fid, "")
        if fid in _REQUIRED and value and value.lower() not in allowed:
            parsed.problems.append(
                f"{labels[fid]} must be one of {', '.join(allowed)}; got {value!r}"
            )
    for fid, message in _REQUIRED.items():
        if fid in labels and not parsed.fields[fid]:
            parsed.problems.append(message)
    return parsed


def checked(value: str) -> list[str]:
    """Labels of the ticked boxes (``- [x] label``) in a checkboxes answer."""
    out = []
    for line in value.splitlines():
        m = _CHECK.match(line)
        if m and m.group(1) in "xX":
            out.append(m.group(2).rstrip())
    return out


def _sizes(value: str) -> list[int]:
    out = []
    for label in checked(value):
        digits = label.replace(",", "").replace("_", "").strip()
        if digits.isdigit():
            out.append(int(digits))
    return out


_FORM_ONLY = "set this in the form, not in Advanced"
_SIDE_ALLOWED = ("packages", "threads", "frame", "stochastic", "seed", "subject")
_SIDE_FORM = ("language", "code")
_DATA_ALLOWED = ("params", "seed", "sizes", "generator")
_TOP_ALLOWED = ("description", "variation_of", "a", "b", "data", "compare")


_SCHEME = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*)://")
_LOCAL_PREFIXES = ("local::", "deps::")
_LABEL = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?", re.ASCII)


def _package_problem(ref: object) -> str | None:
    """Why a requested package reference is not accepted, or None when it is fine."""
    if not isinstance(ref, str):
        return "must be text"
    r = ref.strip()
    low = r.lower()
    if not r:
        return "is empty"
    if (
        any(ord(c) < 0x20 or ord(c) == 0x7F or c in "\"'`$;|&" for c in ref)
        or re.search(r"[<>]=?[ ]*(?:[^0-9 =]|$)", r)  # only <, <=, >, >= before a version
    ):
        return "contains characters that aren't allowed"
    if r in (".", "..") or ("/" in r and not re.search(r"::|@|://", r)):
        return "looks like a local path, which isn't accepted"
    if re.search(r"(?:^|\s)-", r):
        return "can't contain command-line options (a leading '-')"
    if "file:" in low or low.startswith(_LOCAL_PREFIXES):
        return "refers to a local file or directory, which isn't accepted"
    if low.startswith(("./", "../", "/", "~", "\\")) or re.match(r"[A-Za-z]:[\\/]", r):
        return "refers to a local path, which isn't accepted"
    for prefix in ("url::", "git::"):
        if low.startswith(prefix) and not low[len(prefix) :].startswith("https://"):
            return f"`{prefix}` references must be followed by https://"
    for m in _SCHEME.finditer(r):
        if m.group(1).lower() not in ("https", "git+https"):
            return "can only use https:// or git+https:// URLs"
    if re.search(r"\s@\s|^\S+@\s", r) and "://" not in r:
        return "a direct reference needs an https:// or git+https:// URL"
    return None


def _csv_problem(value: object) -> str | None:
    """Why a data csv location is not accepted, or None when it is a plain public https URL."""
    msg = "`[data].csv` must be a public https:// URL with a domain name"
    if not isinstance(value, str) or not value.lower().startswith("https://"):
        return "`[data].csv` must be an https:// URL; local paths aren't accepted"
    if any(ord(c) <= 0x20 or ord(c) == 0x7F or c == "\\" for c in value):
        return f"{msg}; spaces and control characters aren't allowed"
    authority = re.split(r"[/?#]", value[len("https://") :], maxsplit=1)[0]
    if "@" in authority:
        return f"{msg}; user names and passwords aren't allowed"
    if authority.startswith("["):
        return f"{msg}; IP addresses aren't allowed"
    if ":" in authority:
        return f"{msg}; ports aren't allowed"
    labels = authority.split(".")
    if len(labels) < 2 or not all(_LABEL.fullmatch(x) for x in labels):
        return f"{msg}; got host {authority!r}"
    tld = labels[-1].lower()
    if tld.isdigit() or tld.startswith("0x") or tld == "localhost":
        return f"{msg}; IP addresses and localhost aren't allowed"
    return None


def check_advanced(extra: dict[str, Any]) -> list[str]:
    """Problems with the advanced TOML: only a safe subset of settings is accepted publicly."""
    problems: list[str] = []
    for key in extra:
        if key in ("title", "os"):
            problems.append(f"`{key}`: {_FORM_ONLY}")
        elif key not in _TOP_ALLOWED:
            problems.append(f"`{key}` is not a recognised Advanced setting")
    for name in ("a", "b"):
        if name not in extra:
            continue
        side = extra[name]
        if not isinstance(side, dict):
            problems.append(f"`[{name}]` must be a table")
            continue
        for key, value in side.items():
            path = f"[{name}].{key}"
            if key in _SIDE_FORM:
                problems.append(f"`{path}`: {_FORM_ONLY}")
            elif key == "environment":
                problems.append(f"`{path}` can't be set in a public submission")
            elif key in ("python", "r"):
                if not (isinstance(value, str) and VERSION.fullmatch(value)):
                    problems.append(
                        f"`{path}` must be a version number such as 3.12 or 4.4.1; "
                        "interpreter paths aren't accepted"
                    )
            elif key == "packages":
                if not isinstance(value, list):
                    problems.append(f"`{path}` must be a list of text values")
                for ref in value if isinstance(value, list) else []:
                    why = _package_problem(ref)
                    if why:
                        problems.append(f"`{path}`: package reference {ref!r} {why}")
            elif key not in _SIDE_ALLOWED:
                problems.append(f"`{path}` is not a recognised Advanced setting")
    if "data" in extra:
        data = extra["data"]
        if not isinstance(data, dict):
            problems.append("`[data]` must be a table")
        else:
            for key, value in data.items():
                if key == "csv":
                    why = _csv_problem(value)
                    if why:
                        problems.append(why)
                elif key not in _DATA_ALLOWED:
                    problems.append(f"`[data].{key}` is not a recognised Advanced setting")
    return problems


def _merge(base: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    """Overlay the advanced TOML on the form values; tables merge one level deep."""
    out = dict(base)
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            merged = dict(out[key])
            if key == "data" and any(k in value for k in ("generator", "csv")):
                for k in ("generator", "csv"):
                    merged.pop(k, None)  # an explicit source replaces the dropdown choice
            merged.update(value)
            out[key] = merged
        else:
            out[key] = value
    return out


def to_submission(parsed: ParsedIssue, *, title: str) -> tuple[Submission | None, list[str]]:
    """Build a validated submission from the parsed form; problems are plain language."""
    if parsed.problems:
        return None, list(parsed.problems)
    f = parsed.fields
    data: dict[str, Any] = {"generator": f["data"]}
    sizes = _sizes(f.get("sizes", ""))
    if sizes:
        data["sizes"] = sizes
    raw: dict[str, Any] = {
        "title": title,
        "os": checked(f.get("os", "")) or ["linux"],
        "a": {"language": f["a_language"], "code": f["a_code"]},
        "b": {"language": f["b_language"], "code": f["b_code"]},
        "data": data,
    }
    if f.get("advanced"):
        try:
            extra = tomllib.loads(f["advanced"])
        except tomllib.TOMLDecodeError as e:
            return None, [f"The Advanced settings box is not valid TOML: {e}"]
        bad = check_advanced(extra)
        if bad:
            return None, bad
        csv = extra.get("data", {}).get("csv")
        if csv is not None:  # the scheme is case-insensitive; store it in lower case
            extra["data"]["csv"] = "https://" + csv[len("https://") :]
        raw = _merge(raw, extra)
    code_problems = [
        problem
        for side, label in (("a", "Side A"), ("b", "Side B"))
        if raw[side].get("language") == "python"
        and (problem := python_code_problem(raw[side]["code"], label))
    ]
    try:
        sub = parse_submission(raw)
    except SubmissionError as e:
        return None, code_problems + e.problems
    return (None, code_problems) if code_problems else (sub, [])


def python_code_problem(code: str, label: str) -> str | None:
    """What is wrong with a Python side's code before it runs, in plain language: it must
    parse, and it must bind the name ``run`` at module level (by ``def``, assignment, import
    or any other binding), which the engine calls. Without this a user learns of either
    only after a whole run."""
    try:
        table = symtable.symtable(code, "<code>", "exec")
    except SyntaxError as e:
        return f"{label} code is not valid Python (line {e.lineno}: {e.msg})"
    try:
        run = table.lookup("run")
    except KeyError:
        run = None
    if run is not None and (run.is_assigned() or run.is_imported()):
        return None
    return f"{label} code must define a function run(data)"
