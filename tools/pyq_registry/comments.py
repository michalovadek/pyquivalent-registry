"""Text of the bot's status comment.

Everything that comes from a user is escaped, and raw code is never echoed: the comment names
the resolved packages, the data, the sizes and the operating systems, nothing more.
"""

from __future__ import annotations

import re

from pyquivalent.submission import Side, Submission
from pyquivalent.submission import _pkg_name as pkg_name

MARKER = "<!-- pyq-status -->"
RESULTS_OPEN, RESULTS_CLOSE = "<!-- pyq-results -->", "<!-- /pyq-results -->"
RERUN_OPEN, RERUN_CLOSE = "<!-- pyq-rerun -->", "<!-- /pyq-rerun -->"
MAX_COMMENT = 60_000
_SAFE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,59}")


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


def code(text: object, limit: int = 300) -> str:
    """User text as a code span: backticks removed, so links and references can't render."""
    return f"`{esc(text, limit)}`"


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


def package_names(side: Side) -> list[str]:
    """Bare package names of a side (requested and inferred), versions and refs stripped."""
    out: list[str] = []
    for ref in (*side.packages, *side.inferred):
        name = ref_name(ref, side.language)
        if _SAFE_NAME.fullmatch(name) and name not in out:
            out.append(name)
    return out


def _side_line(label: str, side: Side, pinned: bool) -> str:
    names = ", ".join(f"`{n}`" for n in package_names(side))
    if not names:
        return f"- **{label}** ({side.language}): no packages"
    how = "pinned" if pinned else "latest release"
    return f"- **{label}** ({side.language}): {names} — {how}"


def _finish(parts: list[str]) -> str:
    text = "\n".join(parts).rstrip() + "\n"
    return text[:MAX_COMMENT]


def _summary(sub: Submission, *, rotation_days: int, heading: str) -> list[str]:
    pa, pb = sub.is_pinned("a"), sub.is_pinned("b")
    d = sub.data
    source = d.source
    sizes = ", ".join(f"{s:,}" for s in d.sizes)
    if pa and pb:
        when = (
            "Both sides are pinned, so this runs once. "
            "Comment `/rerun` to run it with the latest releases."
        )
    else:
        when = (
            f"At least one side tracks the latest release, so it is rechecked every "
            f"{rotation_days} days."
        )
    return [
        heading,
        "",
        f"`{esc(sub.title, 120)}`",
        "",
        _side_line("Side A", sub.a, pa),
        _side_line("Side B", sub.b, pb),
        f"- **Data:** `{esc(source, 80)}`",
        f"- **Sizes (rows):** {sizes}",
        f"- **Operating systems:** {', '.join(sub.os)}",
        "",
        when,
    ]


def accepted(sub: Submission, *, rotation_days: int, heading: str | None = None) -> str:
    """The whole status comment: marker, then the results block (kept verbatim afterwards)."""
    head = heading or "**Accepted.** Queued to run."
    lines = _summary(sub, rotation_days=rotation_days, heading=head)
    return _finish([MARKER, RESULTS_OPEN, *lines, RESULTS_CLOSE])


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


def with_rerun_ran(body: str, request: str) -> str:
    """``body`` whose rerun block, if it is about request ``request`` (queued or recorded),
    says that the rerun ran; any other rerun block stays as it is."""
    m = _RERUN_RE.search(body)
    if not request.isdigit() or m is None:
        return body
    if not re.search(rf"\*\*Rerun {request} (?:queued|recorded)\*\*", m.group(0)):
        return body
    return with_rerun(body, rerun_block([f"**Rerun {request} ran**; its results are above."]))


def merge_status(existing: str, accepted: str) -> str:
    """``existing`` kept as it is if it has a results block; else with ``accepted``'s results
    block added at its end. Nothing in ``existing`` is ever replaced."""
    if RESULTS_OPEN in existing:
        return existing
    m = _RESULTS_RE.search(accepted)
    return _finish([existing.rstrip("\n"), "", m.group(0)]) if m else existing


_OS_SECTION = re.compile(r"<!-- pyq-os:([a-z]+) -->.*?<!-- /pyq-os:\1 -->", re.DOTALL)


def with_os_results(body: str, os: str, md: str) -> str:
    """``body`` whose results block holds one section per operating system: ``os``'s section
    is replaced by ``md`` (or added), the other systems' sections stay. A results block with
    no sections yet (the acceptance summary) is replaced. ``md`` must already be escaped. A
    zero-width space breaks every HTML comment in it, so it cannot forge a marker: not of a
    section, and not of a dispatch, which the scheduler reads from all the bot's comments."""
    if not re.fullmatch(r"[a-z]+", os):
        raise ValueError(f"not an operating system name: {os!r}")
    clean = md.replace("<!", "<\u200b!").strip("\n")
    m = _RESULTS_RE.search(body)
    sections = dict((s.group(1), s.group(0)) for s in _OS_SECTION.finditer(m.group(1) if m else ""))
    sections[os] = f"<!-- pyq-os:{os} -->\n{clean}\n<!-- /pyq-os:{os} -->"
    inner = "\n\n".join(sections[k] for k in sorted(sections))
    return _put(body, _RESULTS_RE, "\n".join([RESULTS_OPEN, inner, RESULTS_CLOSE]))


def refusal_marker(login: str, day: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9-]", "", login).lower()
    return f"<!-- pyq-refusal:{safe}:{day} -->"


def refusal(marker: str, text: str) -> str:
    """A short standalone reply; it never touches the status comment."""
    return _finish([marker, text])
