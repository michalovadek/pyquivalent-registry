"""Text of the bot's comments.

Text that comes from a user is escaped or put in a code block.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from pyquivalent.submission import Submission
from pyquivalent.submission import _pkg_name as pkg_name
from pyquivalent.summary import format_summary, format_systems

from .state import utc

MARKER = "<!-- pyq-status -->"
RESULTS_OPEN, RESULTS_CLOSE = "<!-- pyq-results -->", "<!-- /pyq-results -->"
RERUN_OPEN, RERUN_CLOSE = "<!-- pyq-rerun -->", "<!-- /pyq-rerun -->"
MAX_COMMENT = 60_000
REPORT_MAX = 15_000  # characters: a table and three full reports fit in one comment
OSES = ("linux", "windows", "macos")
OS_TEXT = {"linux": "Linux", "windows": "Windows", "macos": "macOS"}


def esc(text: object, limit: int = 300) -> str:
    """Make user text safe to echo: no mentions, no HTML or forged marker, one short line."""
    s = " ".join(str(text).split())
    if len(s) > limit:
        s = s[: limit - 1] + "…"
    return s.replace("@", "@\u200b").replace("<", "&lt;").replace("`", "'")


_PEP508_NAMED = re.compile(r"[A-Za-z0-9][\w.-]*\s*(\[[^\]]*\])?\s*@\s")
_EGG = re.compile(r"[#&]egg=([\w.-]+)")
_CODELOAD = re.compile(r"codeload\.github\.com/[\w.-]+/([\w.-]+)/")
_ARCHIVE_SUFFIX = re.compile(r"(\.git|\.tar\.gz|\.tgz|\.zip|\.whl)$")
_FILE_SUFFIX = re.compile(r"(\.tar\.gz|\.tgz|\.zip|\.whl)$")
_DIST_VERSION = re.compile(r"-(?=\d)")
_TARBALL_VERSION = re.compile(r"_\d[\w.-]*$")


def ref_name(ref: str, language: str) -> str:
    """Bare package name of a requested ref; URL refs give the repository or file name."""
    r = ref.strip()
    if "://" in r and not _PEP508_NAMED.match(r):
        egg = _EGG.search(r)
        if egg:
            return egg.group(1)
        codeload = _CODELOAD.search(r)
        if codeload:
            return _ARCHIVE_SUFFIX.sub("", codeload.group(1))
        path = r.split("://", 1)[1].split("#", 1)[0].split("?", 1)[0].rstrip("/")
        last = path.split("/")[-1].split("@", 1)[0]
        is_file = bool(_FILE_SUFFIX.search(last))
        last = _ARCHIVE_SUFFIX.sub("", last)
        if is_file:  # name-1.0-py3-none-any.whl, name-1.0.tar.gz, name_1.0.tar.gz
            last = _DIST_VERSION.split(_TARBALL_VERSION.sub("", last), 1)[0]
        return last
    return pkg_name(r, language)


def code_block(text: str, limit: int) -> str:
    """``text`` as a fenced code block of whole lines, at most ``limit`` characters of them.
    Backticks become apostrophes, so nothing in it can end the block, and a mention, link or
    HTML in a block stays plain text."""
    lines, used = [], 0
    for line in text.replace("`", "'").splitlines():
        used += len(line) + 1
        if used > limit:
            lines.append("… (cut here; the full record has the rest)")
            break
        lines.append(line)
    return "\n".join(["```text", *lines, "```"])


def _finish(parts: list[str]) -> str:
    text = "\n".join(parts).rstrip() + "\n"
    return text[:MAX_COMMENT]


def accepted(sub: Submission, *, rotation_days: int, queued: bool = True) -> str:
    """The whole status comment before the first run, whose results replace it."""
    if sub.is_pinned("a") and sub.is_pinned("b"):
        when = "Both sides are pinned, so this runs once. Comment `/rerun` to run it again."
    else:
        when = (
            f"At least one side tracks the latest release, so it is rechecked every "
            f"{rotation_days} days."
        )
    head = ["**Queued.** The results will appear here.", ""] if queued else []
    return _finish([MARKER, RESULTS_OPEN, *head, when, RESULTS_CLOSE])


def results(latest: Mapping[str, dict[str, Any]], link: str, *, waiting: Sequence[str] = (),
            held: Sequence[str] = ()) -> str:  # fmt: skip
    """The results of a submission: one table for the latest run on each operating system, then
    the full report of each, folded. ``latest`` gives each system's record; ``waiting`` names
    the systems that have not run, ``held`` those whose last run could not install or fetch and
    is tried again; ``link`` is the submission's page, if it has one. The records are untrusted:
    one that cannot be summarised is named, and hides no other."""
    good, reports, days, bad = {}, [], [], []
    for x in [x for x in OSES if x in latest]:
        try:
            format_systems({x: latest[x]})
            report = code_block(format_summary(latest[x]), REPORT_MAX)
            days.append(utc(latest[x]["run"]["finished"]))
        except Exception:
            bad.append(x)
            continue
        good[x] = latest[x]
        reports.append(
            f"<details><summary>Full report on {OS_TEXT[x]}</summary>\n\n{report}\n\n</details>"
        )
    parts = [code_block(format_systems(good), REPORT_MAX)] if good else []
    if bad:
        parts.append(f"The results on {' and '.join(bad)} could not be summarised.")
    if held:
        parts.append(
            f"The latest run on {' and '.join(held)} could not install a package or fetch its "
            "data. It is tried again on a later day."
        )
    if waiting:
        parts.append(f"Still to run: {', '.join(waiting)}.")
    last = [f"Last run {max(days).day} {max(days):%B %Y}"] if days else []
    last += [f"[Full record]({link})"] if link else []
    return "\n\n".join([*parts, *reports, " · ".join(last)]).rstrip()


def problems(items: list[str]) -> str:
    shown = [f"- {esc(p)}" for p in items[:20]]
    if len(items) > 20:
        shown.append(f"- … and {len(items) - 20} more")
    return _finish(
        [
            MARKER,
            "**Not accepted yet.** Here is what needs fixing:",
            "",
            *shown,
            "",
            "Edit the issue to fix this and I will check it again.",
        ]
    )


def rate_limited(limit: int) -> str:
    return _finish(
        [
            MARKER,
            f"**Slow down a little.** You have already opened {limit} submissions in the last "
            "24 hours, which is the limit. Please try again later; edit this issue then "
            "and I will check it.",
        ]
    )


def young_account(age_days: int, minimum: int) -> str:
    return _finish(
        [
            MARKER,
            "**Thanks for the submission.** To keep the registry safe from abuse, accounts must "
            f"be at least {minimum} days old, and yours is {age_days} days old. Please come back "
            "later; edit this issue then and I will check it.",
        ]
    )


def rerun_block(lines: list[str]) -> str:
    return "\n".join([RERUN_OPEN, *lines, RERUN_CLOSE])


_RERUN_RE = re.compile(re.escape(RERUN_OPEN) + r".*?" + re.escape(RERUN_CLOSE), re.DOTALL)
_RESULTS_RE = re.compile(re.escape(RESULTS_OPEN) + r"(.*?)" + re.escape(RESULTS_CLOSE), re.DOTALL)


def _put(body: str, rx: re.Pattern[str], block: str) -> str:
    """``body`` with the first match of ``rx`` replaced by ``block`` (or ``block`` appended);
    everything else stays verbatim."""
    if rx.search(body):
        return _finish([rx.sub(lambda _m: block, body, count=1)])
    return _finish([body.rstrip("\n"), "", block])


def with_rerun(body: str, block: str) -> str:
    """``body`` with its rerun block replaced (or appended)."""
    return _put(body, _RERUN_RE, block)


def without_rerun(body: str, request: str) -> str:
    """``body`` without its rerun block, if that is about request ``request``, which ran."""
    m = _RERUN_RE.search(body)
    if m is None or not re.search(rf"\*\*Rerun {re.escape(request)} (?:queued|recorded)\*\*", m[0]):
        return body
    return _finish([body[: m.start()].rstrip("\n"), body[m.end() :].strip("\n")])


def with_results(body: str, md: str) -> str:
    """``body`` with its results block replaced by ``md`` (or appended). ``md`` must already be
    escaped. A zero-width space breaks every HTML comment in it, so it cannot forge a marker,
    such as a dispatch, which the scheduler reads from all the bot's comments."""
    clean = md.replace("<!", "<\u200b!").strip("\n")
    return _put(body, _RESULTS_RE, "\n".join([RESULTS_OPEN, clean, RESULTS_CLOSE]))


def refusal_marker(login: str, day: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9-]", "", login).lower()
    return f"<!-- pyq-refusal:{safe}:{day} -->"


def refusal(marker: str, text: str) -> str:
    """A short standalone reply; it never touches the status comment."""
    return _finish([marker, text])
