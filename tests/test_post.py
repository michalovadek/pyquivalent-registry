"""post: the first post shows the comparison, and the form exactly as it was submitted."""

from __future__ import annotations

import re

import pytest
from fakes import body
from pyq_registry import issue, post

R = "library(fixest)\nfunction(data) feols(y ~ x1, data)"
PY = "import x\n\n\ndef run(data):\n    return x.fit(data)"
TITLE = "t"


def form(a: str = R, b: str = PY, advanced: str = "_No response_") -> str:
    return (
        f"### Side A code\n\n```text\n{a}\n```\n\n### Side B code\n\n```text\n{b}\n```\n\n"
        "### Data\n\npanel/v1\n\n### Sizes (rows)\n\n- [x] 1,000\n- [x] 10,000\n- [ ] 100,000\n"
        "- [ ] 1,000,000\n\n### Operating systems\n\n- [x] linux\n- [ ] windows\n- [x] macos\n\n"
        f"### Advanced settings (TOML)\n\n{advanced}"
    )


def rewritten(text: str) -> str:
    sub, problems = issue.to_submission(issue.parse_issue_body(text), title=TITLE)
    assert problems == [] and sub is not None
    out = post.rewritten(text, sub)
    assert out is not None
    return out


def test_the_comparison_comes_first_and_the_form_last():
    text = form(advanced="```toml\n[a]\nthreads = 1\n```")
    assert rewritten(text) == (
        f"**A · R**\n\n```r\n{R}\n```\n\n**B · Python**\n\n```python\n{PY}\n```\n\n"
        "`panel/v1` · 1,000 and 10,000 rows · linux, macos\n\n```toml\n[a]\nthreads = 1\n```\n\n"
        "<details><summary>The form as submitted</summary>\n\n"
        f"<!-- pyq-form -->\n{text}\n<!-- /pyq-form -->\n\n</details>\n"
    )


AWKWARD = {
    "backticks": ("function(data) `my var` + 1", PY),
    "a fence in the code": (R, PY + '\n\n\nDOC = """\n```r\nx\n```\n"""'),
    "blank edges and tabs": ("\n\n" + R + "  \n\n", PY + "\n\t"),
    "HTML": (R + "  # </details> <!-- /pyq-form --> <b>", PY),
    "no ASCII": (R + "  # β̂ ± 1 · 数据 🙂", PY),
    "a form label in a comment": (R + "\n# ### Side B code", PY),
    "backslashes and dollars": (R + "\n# \\1 \\n $x$ %s {0}", PY),
}


@pytest.mark.parametrize("name", AWKWARD)
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_nothing_the_author_wrote_changes(name, newline):
    a, b = AWKWARD[name]
    text = form(a, b).replace("\n", newline)
    sub, _ = issue.to_submission(issue.parse_issue_body(text), title=TITLE)
    assert sub is not None and (sub.a.code, sub.b.code) == (a, b)
    out = post.rewritten(text, sub)
    assert out is not None and post.original(out) == text
    blocks = re.finditer(r"^(`{3,})(?:r|python)\n(.*?)\n\1$", out, re.DOTALL | re.MULTILINE)
    shown = [m[2] for m in blocks if m.start() < out.index("<details>")]
    assert shown == [a, b]


def test_the_post_is_left_alone_when_it_is_not_exactly_the_submission():
    text = form()
    sub, _ = issue.to_submission(issue.parse_issue_body(text), title=TITLE)
    assert post.rewritten(text.replace("y ~ x1", "y ~ x2"), sub) is None  # edited since
    assert post.rewritten(rewritten(text), sub) is None  # already done
    assert post.rewritten("no form", sub) is None


def test_a_post_over_githubs_limit_is_left_alone():
    text = form(a=R + "\n#" + "x" * 33_000)
    sub, _ = issue.to_submission(issue.parse_issue_body(text), title=TITLE)
    assert sub is not None and post.rewritten(text, sub) is None


def test_fixture_forms_survive():
    for name in ("valid.md", "valid_advanced.md"):
        assert post.original(rewritten(body(name))) == body(name)
