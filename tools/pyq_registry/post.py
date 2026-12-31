"""The first post of an accepted submission: what is compared, then the form as submitted.

The bot rewrites the post once, at intake. Every part of it is the author's own text, moved but
never changed, and the whole form stays below it character for character. ``rewritten`` checks
both, and gives nothing when the post is not exactly the accepted submission: the post then
stays the form.
"""

from __future__ import annotations

import re

from pyquivalent.submission import Submission
from pyquivalent.summary import LANGUAGE_TEXT

from .comments import esc
from .issue import parse_issue_body, to_submission

FORM_OPEN, FORM_CLOSE = "<!-- pyq-form -->\n", "\n<!-- /pyq-form -->"
MAX_POST = 65_536  # GitHub's limit, in characters


def _block(language: str, text: str) -> str:
    """A fenced block that nothing in ``text`` can close."""
    longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}{language}\n{text}\n{fence}"


def _listed(items: list[str]) -> str:
    return " and ".join([", ".join(items[:-1]), items[-1]] if len(items) > 1 else items)


def original(post: str) -> str:
    """The form in a rewritten post, as it was submitted."""
    return post[post.index(FORM_OPEN) + len(FORM_OPEN) : post.rindex(FORM_CLOSE)]


def rewritten(body: str, sub: Submission) -> str | None:
    """The new first post for the form ``body``, accepted as ``sub``; None to leave it as it
    is."""
    if FORM_OPEN in body:
        return None
    parsed = parse_issue_body(body)
    again, _ = to_submission(parsed, title=sub.title)
    if again is None or again.to_json() != sub.to_json():
        return None
    parts = []
    for name, side in (("A", sub.a), ("B", sub.b)):
        parts += [f"**{name} · {LANGUAGE_TEXT[side.language]}**", _block(side.language, side.code)]
    rows = (
        "" if sub.data.kind == "csv" else f" · {_listed([f'{n:,}' for n in sub.data.sizes])} rows"
    )
    parts.append(f"`{esc(sub.data.source, 200)}`{rows} · {', '.join(sub.os)}")
    settings = parsed.fields["advanced"]
    if settings:
        parts.append(_block("toml", settings))
    parts.append(
        "<details><summary>The form as submitted</summary>\n\n"
        f"{FORM_OPEN}{body}{FORM_CLOSE}\n\n</details>\n"
    )
    out = "\n\n".join(parts)
    text = body.replace("\r\n", "\n").replace("\r", "\n")
    copied = all(x in text for x in (sub.a.code, sub.b.code, settings))
    return out if copied and original(out) == body and len(out) <= MAX_POST else None
