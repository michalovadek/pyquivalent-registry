from __future__ import annotations

from pathlib import Path

import pytest
from pyq_registry import config, issue

FIX = Path(__file__).parent / "fixtures"


def body(name: str) -> str:
    # Read bytes so CRLF fixtures reach the parser exactly as written.
    return (FIX / name).read_bytes().decode("utf-8")


def test_parse_valid_body():
    parsed = issue.parse_issue_body(body("valid.md"))
    assert parsed.problems == []
    f = parsed.fields
    assert f["a_language"] == "r"
    assert f["b_language"] == "python"
    assert f["a_code"].startswith("library(fixest)")
    assert "```" not in f["a_code"]  # surrounding fence stripped
    assert f["b_code"].endswith(".tidy()")
    assert f["data"] == "panel/v1"
    assert f["advanced"] == ""  # _No response_


def test_parse_hostile_bodies():
    parsed = issue.parse_issue_body(body("hostile_crlf.md"))
    f = parsed.fields
    assert "\r" not in "".join(f.values())
    # '###' lines inside code are preserved, even one equal to a real label
    assert "### not a header" in f["a_code"]
    assert "# ### Side B code" in f["a_code"]
    assert f["a_language"] == "python"
    assert f["data"] == "cross_section/v1"
    assert f["sizes"] == ""
    assert f["advanced"] == ""
    assert "Side B code is empty" in parsed.problems
    assert "unexpected section 'Something the form never had'" in parsed.problems
    assert not any("Side A" in p for p in parsed.problems)


@pytest.mark.parametrize(
    ("code", "language"),
    [
        ("function(data) lm(y ~ x, data)", "r"),
        ("library(fixest)\n\\(d) feols(y ~ x, d)", "r"),
        ("run = function(data) data", "r"),
        ("import numpy as np\n\ndef run(data):\n    return data", "python"),
        ("def fit(data):\n    return data", "python"),  # no run: a Python problem, not R
        ('def run(data):\n    return r("function(d) d")(data)', "python"),
        ("def run(data)\n    return data", "python"),  # broken, and plainly Python
        ("def run(data)\n    x <- function(d) d", None),
        ("x + 1", None),
    ],
)
def test_the_language_is_read_from_the_code(code, language):
    assert issue.language_of(code) == language


@pytest.mark.parametrize("tag", ["", "text", "r", "R", "text\n```r"])
def test_code_comes_out_of_its_fences_unchanged(tag):
    """The form puts pasted code in a ```text fence, around one the author may have typed."""
    code = "  # indented\n\nfunction(data) {\n\tpaste('``', data)  \n}\n"
    close = "```\n```" if "\n" in tag else "```"
    text = body("valid.md")
    start, end = text.index("```r"), text.index("### Side B code")
    parsed = issue.parse_issue_body(f"{text[:start]}```{tag}\n{code}\n{close}\n\n{text[end:]}")
    assert parsed.problems == []
    assert parsed.fields["a_code"] == code and parsed.fields["a_language"] == "r"
    assert parsed.fields["b_language"] == "python"


def test_code_in_neither_language_is_asked_about():
    text = body("valid.md").replace("```python", "```").replace("import pyfixest as pf", "")
    text = text.replace("def run(data):", "x").replace("return", "")
    _, problems = issue.to_submission(issue.parse_issue_body(text), title="t")
    assert any("Side B" in p and "R or Python" in p for p in problems)


def test_unclosed_fence_does_not_swallow_sections():
    text = body("valid.md")
    text = text.replace("```\n\n### Data", "\n\n### Data")  # drop B's closing fence
    parsed = issue.parse_issue_body(text)
    assert parsed.fields["data"] == "panel/v1"


def test_not_from_form():
    parsed = issue.parse_issue_body("just some text\n\n### heading\n")
    assert any("form" in p for p in parsed.problems)
    assert issue.parse_issue_body("").problems


def test_body_too_long():
    parsed = issue.parse_issue_body(body("valid.md") + "x" * 70_000)
    assert any("too long" in p for p in parsed.problems)


def test_checkboxes():
    f = issue.parse_issue_body(body("valid.md")).fields
    assert issue.checked(f["sizes"]) == ["10,000", "100,000"]
    assert issue.checked(f["os"]) == ["linux"]
    assert issue.checked("_No response_") == []
    assert issue.checked("- [X] a\n- [ ] b\n* [x] c") == ["a", "c"]


def test_labels_loaded_from_template(tmp_path):
    labels = issue.field_labels()
    assert labels["a_code"] == "Side A code"
    assert set(labels) >= {"a_code", "b_code", "data", "advanced"}
    assert "title" not in labels  # the issue title is not a body section
    # a renamed label in a different template is honoured
    t = tmp_path / "t.yml"
    t.write_text(
        "body:\n  - type: textarea\n    id: a_code\n    attributes:\n      label: Left code\n",
        encoding="utf-8",
    )
    assert issue.field_labels(t) == {"a_code": "Left code"}
    parsed = issue.parse_issue_body("### Left code\n\nx <- 1\n", template=t)
    assert parsed.fields["a_code"] == "x <- 1"


def test_to_submission_valid():
    parsed = issue.parse_issue_body(body("valid.md"))
    sub, problems = issue.to_submission(parsed, title="fixest vs pyfixest")
    assert problems == []
    assert sub is not None
    assert sub.title == "fixest vs pyfixest"
    assert (sub.a.language, sub.b.language) == ("r", "python")
    assert sub.data.source == "panel/v1"
    assert sub.data.sizes == (10_000, 100_000)
    assert sub.os == ("linux",)


def test_sizes_default_to_the_engines():
    text = body("valid.md").replace("- [x]", "- [ ]")
    sub, problems = issue.to_submission(issue.parse_issue_body(text), title="t")
    assert problems == []
    assert sub is not None
    assert sub.data.sizes == (10_000,) and sub.os == ("linux",)


def test_advanced_toml_merged():
    parsed = issue.parse_issue_body(body("valid_advanced.md"))
    sub, problems = issue.to_submission(parsed, title="fixest vs pyfixest")
    assert problems == []
    assert sub is not None
    assert sub.a.packages == ("fixest@0.12.1", "broom")
    assert sub.a.threads == 2
    assert sub.b.packages == ("pyfixest==0.30.0",)
    assert sub.b.frame == "polars"
    assert sub.a.code.startswith("library(fixest)")  # form values survive the merge
    assert sub.data.params == {"periods": 6}
    assert sub.data.source == "panel/v1"
    assert sub.compare.keys == ("term",)
    assert sub.description == "Two-way fixed effects."
    assert sub.os == ("linux", "windows")


def test_advanced_data_source_replaces_dropdown():
    text = body("valid.md").replace(
        "### Advanced settings (TOML)\n\n_No response_",
        '### Advanced settings (TOML)\n\n```toml\n[data]\ngenerator = "cross_section/v1"\n```',
    )
    sub, problems = issue.to_submission(issue.parse_issue_body(text), title="t")
    assert problems == [], problems
    assert sub is not None
    assert sub.data.source == "cross_section/v1"


def test_to_submission_problems_are_plain_language():
    text = body("valid.md").replace(
        "### Advanced settings (TOML)\n\n_No response_",
        "### Advanced settings (TOML)\n\n```toml\n[a]\nthreads = 2\nthreads 3\n```",
    )
    sub, problems = issue.to_submission(issue.parse_issue_body(text), title="t")
    assert sub is None
    assert len(problems) == 1
    assert "Advanced settings" in problems[0]
    assert "line 3" in problems[0]  # fence stripped, so the bad line is line 3


def _with_b_code(code: str) -> str:
    start = body("valid.md").index("```python")
    end = body("valid.md").index("```", start + 3) + 3
    return body("valid.md")[:start] + "```python\n" + code + "```" + body("valid.md")[end:]


def test_a_python_side_must_define_run():
    for code in ("def fit(data):\n    return data\n", "import numpy as np\nx = 1\n"):
        sub, problems = issue.to_submission(issue.parse_issue_body(_with_b_code(code)), title="t")
        assert sub is None
        assert problems == ["Side B code must define a function run(data)"], problems
    for code in (
        "def run(data):\n    return data\n",
        "run = lambda data: data\n",
        "from statistics import fmean as run\n",
        "import os\nif os.name:\n    def run(data):\n        return data\n",
        "for run in [len]:\n    pass\n",
    ):
        sub, problems = issue.to_submission(issue.parse_issue_body(_with_b_code(code)), title="t")
        assert problems == [] and sub is not None, (code, problems)


def test_a_python_syntax_error_is_reported_at_once():
    text = _with_b_code("def run(data:\n    return data\n")
    sub, problems = issue.to_submission(issue.parse_issue_body(text), title="t")
    assert sub is None
    assert len(problems) == 1 and problems[0].startswith("Side B code is not valid Python")
    assert "line 1" in problems[0]


def test_to_submission_reports_form_and_engine_problems():
    parsed = issue.parse_issue_body(body("hostile_crlf.md"))
    sub, problems = issue.to_submission(parsed, title="t")
    assert sub is None
    assert problems == [
        "unexpected section 'Something the form never had'",
        "Side B code is empty",
    ]

    text = body("valid_advanced.md").replace("threads = 2", "threads = 0")
    sub, problems = issue.to_submission(issue.parse_issue_body(text), title="t")
    assert sub is None
    assert any("threads" in p for p in problems)

    sub, problems = issue.to_submission(issue.parse_issue_body(body("valid.md")), title="  ")
    assert sub is None
    assert any("title" in p for p in problems)


def test_config_file_holds_the_defaults():
    cfg = config.load()
    assert cfg == config.RegistryConfig()  # config.toml adds nothing hidden
    with pytest.raises(AttributeError):
        cfg.max_rows = 1  # type: ignore[misc]


def test_config_is_read_from_the_workflow_checkout(tmp_path, monkeypatch):
    """The workflows may run an installed copy of this package (uv run --no-editable): the
    limits are the checkout's config.toml (GITHUB_WORKSPACE), not a file beside the module."""
    (tmp_path / "config.toml").write_text("max_rows = 7\n", encoding="utf-8")
    monkeypatch.setenv("GITHUB_WORKSPACE", str(tmp_path))
    assert config.load().max_rows == 7
    monkeypatch.delenv("GITHUB_WORKSPACE")
    assert config.load() == config.RegistryConfig()


def test_limits_are_whole_numbers(tmp_path):
    p = tmp_path / "c.toml"
    for bad in ("max_rows = true\n", "max_capped_days = -1\n", 'max_rows = "7"\n'):
        p.write_text(bad, encoding="utf-8")
        with pytest.raises(ValueError):
            config.load(p)


def test_config_override_and_unknown_key(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text("max_rows = 5\n", encoding="utf-8")
    assert config.load(p).max_rows == 5
    p.write_text("max_rowz = 5\n", encoding="utf-8")
    with pytest.raises(ValueError, match="max_rowz"):
        config.load(p)


def test_unknown_and_duplicate_sections():
    text = body("valid.md") + "\n### Extra\n\nhi\n\n### Data\n\ncross_section/v1\n"
    parsed = issue.parse_issue_body(text)
    assert "unexpected section 'Extra'" in parsed.problems
    assert "section 'Data' appears more than once" in parsed.problems
    assert parsed.fields["data"] == "panel/v1"  # the first one wins
    assert parsed.fields["advanced"] == ""  # the unknown section ended 'advanced'


def test_bad_dropdown_value_names_the_field():
    parsed = issue.parse_issue_body(body("valid.md").replace("panel/v1", "my/own"))
    assert any(p.startswith("Data must be one of") and "'my/own'" in p for p in parsed.problems)


def with_advanced(toml: str) -> str:
    return body("valid.md").replace(
        "### Advanced settings (TOML)\n\n_No response_",
        f"### Advanced settings (TOML)\n\n```toml\n{toml}\n```",
    )


def submit(toml: str):
    return issue.to_submission(issue.parse_issue_body(with_advanced(toml)), title="t")


REJECTED = [
    ('title = "x"', "`title`", "set this in the form, not in Advanced"),
    ('os = ["linux"]', "`os`", "set this in the form, not in Advanced"),
    ('[a]\nlanguage = "python"', "`[a].language`", "set this in the form, not in Advanced"),
    ('[b]\ncode = "x"', "`[b].code`", "set this in the form, not in Advanced"),
    ('[a]\nenvironment = "current"', "`[a].environment`", "can't be set in a public submission"),
    ('[b]\nenvironment = "/tmp/venv"', "`[b].environment`", "can't be set in a public submission"),
    ('[b]\npython = "/usr/bin/python3"', "`[b].python`", "interpreter paths"),
    ('[b]\npython = "3.12; rm"', "`[b].python`", "interpreter paths"),
    ("[b]\npython = 3.12", "`[b].python`", "interpreter paths"),
    ('[a]\nr = "C:\\\\R\\\\bin"', "`[a].r`", "interpreter paths"),
    ('[data]\ncsv = "data/local.csv"', "`[data].csv`", "https:// URL"),
    ('[data]\ncsv = "http://example.org/a.csv"', "`[data].csv`", "https:// URL"),
    ('[data]\ncsv = "file:///etc/passwd"', "`[data].csv`", "https:// URL"),
    ("colour = 1", "`colour`", "not a recognised"),
    ("[a]\nwidgets = 1", "`[a].widgets`", "not a recognised"),
    ("[data]\nwidgets = 1", "`[data].widgets`", "not a recognised"),
    ('[data]\ndataset = "nist/longley"', "`[data].dataset`", "not a recognised"),
    ("a = 1", "`[a]`", "must be a table"),
]


ALLOWED = [
    ('description = "d"', lambda s: s.description == "d"),
    ('variation_of = "#12"', lambda s: s.variation_of == "#12"),
    ("[a]\nthreads = 3", lambda s: s.a.threads == 3),
    ('[b]\nframe = "polars"', lambda s: s.b.frame == "polars"),
    ('[a]\nr = "4.4"', lambda s: s.a.r == "4.4"),
    ("[a]\nstochastic = true\nseed = 7", lambda s: s.a.stochastic and s.a.seed == 7),
    ('[b]\npython = "3.12"', lambda s: s.b.python == "3.12"),
    ('[b]\npython = "3.13.1"', lambda s: s.b.python == "3.13.1"),
    ('[a]\nr = "4.4.1"', lambda s: s.a.r == "4.4.1"),
    ('[a]\npackages = ["broom", "fixest"]\nsubject = "fixest"', lambda s: s.a.subject == "fixest"),
    ("[data]\nseed = 5\nsizes = [1000]", lambda s: s.data.seed == 5 and s.data.sizes == (1000,)),
    ("[data.params]\nperiods = 4", lambda s: s.data.params == {"periods": 4}),
    ('[data]\ngenerator = "cross_section/v1"', lambda s: s.data.source == "cross_section/v1"),
    (
        '[data]\ncsv = "https://example.org/a.csv"',
        lambda s: s.data.source == "https://example.org/a.csv" and s.data.kind == "csv",
    ),
    (
        '[compare]\npreset = "none"\nkeys = ["term"]\norder_matters = true\n'
        '[compare.column_map.a]\nterm = "name"',
        lambda s: (
            s.compare.preset == "none"
            and s.compare.keys == ("term",)
            and s.compare.order_matters
            and s.compare.column_map == {"a": {"term": "name"}}
        ),
    ),
]


@pytest.mark.parametrize(("toml", "check"), ALLOWED)
def test_advanced_allowed(toml, check):
    sub, problems = submit(toml)
    assert problems == []
    assert sub is not None and check(sub)


def test_advanced_reports_every_rejected_key():
    sub, problems = submit('title = "x"\n[a]\nenvironment = "current"\n[data]\nwidgets = "s"')
    assert sub is None
    assert len(problems) == 3


REJECTED += [
    ("[a.environment]", "`[a].environment`", "can't be set in a public submission"),
    ("[[a]]\nthreads = 1", "`[a]`", "must be a table"),
    ("[[b]]\nthreads = 1", "`[b]`", "must be a table"),
    ("[[data]]\nseed = 1", "`[data]`", "must be a table"),
    ('[a]\nEnvironment = "current"', "`[a].Environment`", "not a recognised"),
    ('[b]\npython = "3.12\\n"', "`[b].python`", "interpreter paths"),
    ('[b]\npython = "\u0663.\u0661\u0662"', "`[b].python`", "interpreter paths"),
    ("[a]\npackages = [1]", "`[a].packages`", "must be text"),
    ('[a]\npackages = "fixest"', "`[a].packages`", "list of text values"),
    ('[a]\npackages = [""]', "`[a].packages`", "is empty"),
    ('[b]\npackages = ["--index-url"]', "`[b].packages`", "command-line options"),
    ('[b]\npackages = ["-e ."]', "`[b].packages`", "command-line options"),
    (
        '[b]\npackages = ["requests --index-url https://x.org/simple"]',
        "`[b].packages`",
        "command-line options",
    ),
    ('[b]\npackages = ["pkg @ file:///tmp/pkg"]', "`[b].packages`", "local file"),
    ('[a]\npackages = ["pkg@FILE:/x"]', "`[a].packages`", "local file"),
    ('[a]\npackages = ["local::."]', "`[a].packages`", "local file"),
    ('[a]\npackages = ["deps::."]', "`[a].packages`", "local file"),
    ('[b]\npackages = ["./localpkg"]', "`[b].packages`", "local path"),
    ('[b]\npackages = ["/abs/path"]', "`[b].packages`", "local path"),
    ("[b]\npackages = ['C:\\pkgs\\x']", "`[b].packages`", "local path"),
    (
        '[b]\npackages = ["pkg @ http://example.org/p.tar.gz"]',
        "`[b].packages`",
        "https:// or git+https://",
    ),
    (
        '[b]\npackages = ["pkg @ git+ssh://git@github.com/o/r"]',
        "`[b].packages`",
        "https:// or git+https://",
    ),
    ('[b]\npackages = ["pkg @ ../dir"]', "`[b].packages`", "direct reference"),
    (
        '[a]\npackages = ["url::http://example.org/p.tar.gz"]',
        "`[a].packages`",
        "followed by https://",
    ),
    ('[a]\npackages = ["url::/tmp/p.tar.gz"]', "`[a].packages`", "followed by https://"),
    (
        '[a]\npackages = ["git::git@github.com:o/r.git"]',
        "`[a].packages`",
        "followed by https://",
    ),
    (
        '[a]\npackages = ["git::ssh://git@github.com/o/r"]',
        "`[a].packages`",
        "followed by https://",
    ),
]
CHARS = "contains characters that aren't allowed"
REJECTED += [
    (f"[a]\npackages = [{ref}]", "`[a].packages`", why)
    for ref, why in [
        ('"pkg\\" ; rm -rf /"', CHARS),
        ("\"pkg'; system('x')\"", CHARS),
        ('"pkg`id`"', CHARS),
        ('"pkg$(id)"', CHARS),
        ('"pkg;id"', CHARS),
        ('"pkg|cat"', CHARS),
        ('"pkg&id"', CHARS),
        ('"pkg > out.txt"', CHARS),
        ('"pkg >> out.txt"', CHARS),
        ('"pkg < in.txt"', CHARS),
        ('"pkg\\nother"', CHARS),
        ('"pkg\\u0007"', CHARS),
        ('"pkg\\u007f"', CHARS),
        ('"."', "local path"),
        ('".."', "local path"),
        ('"registry/tools"', "local path"),
        ('"owner/repo"', "local path"),
    ]
]


@pytest.mark.parametrize(("toml", "where", "why"), REJECTED)
def test_advanced_rejected(toml, where, why):
    sub, problems = submit(toml)
    assert sub is None
    assert len(problems) == 1, problems
    assert where in problems[0] and why in problems[0]


CSV_REJECTED = [
    "https://localhost/a.csv",
    "https://example/a.csv",
    "https://127.0.0.1/a.csv",
    "https://10.0.0.1/a.csv",
    "https://127.1/a.csv",
    "https://0x7f.0x1/a.csv",
    "https://[::1]/a.csv",
    "https://[2001:db8::1]:8443/a.csv",
    "https://example.org:8443/a.csv",
    "https://user@example.org/a.csv",
    "https://user:pw@example.org/a.csv",
    "https://example.org@evil.org/a.csv",
    "https://foo.localhost/a.csv",
    "https://exa mple.org/a.csv",
    "https://example..org/a.csv",
    "https://-bad.example.org/a.csv",
    "https://\u00e9xample.org/a.csv",
    "https://2130706433/a.csv",
    "https://0177.0.0.1/a.csv",
    "https://localhost./a.csv",
    "https://%31.example.org/a.csv",
    "https://127.0.0.%31/a.csv",
    "https://example.org./a.csv",
]


@pytest.mark.parametrize("url", CSV_REJECTED)
def test_csv_host_rejected(url):
    sub, problems = submit(f'[data]\ncsv = "{url}"')
    assert sub is None
    assert len(problems) == 1, problems
    assert "`[data].csv`" in problems[0]


def test_csv_scheme_case_normalised():
    sub, problems = submit('[data]\ncsv = "HTTPS://Example.org/A.csv"')
    assert problems == []
    assert sub is not None
    assert sub.data.source == "https://Example.org/A.csv"
    sub, problems = submit('[data]\ncsv = "https://raw.githubusercontent.com/o/r/main/a.csv?x=1"')
    assert problems == [] and sub is not None


ALLOWED_PACKAGES = [
    "fixest",
    "fixest@0.12.1",
    "github::lrberge/fixest",
    "gitlab::o/r",
    "bioc::limma",
    "cran::broom",
    "git::https://github.com/o/r.git",
    "o/r@v1.2.3",
    "url::https://example.org/p.tar.gz",
    "pyfixest",
    "pyfixest==0.30.0",
    "pyfixest>=0.30,<1",
    "pandas[extra]",
    "pkg @ git+https://github.com/o/r@0123456789012345678901234567890123456789",
    "pkg @ https://example.org/pkg-1.0.tar.gz",
    "my-pkg_2",
    "pkg>=1.0,<2",
    "pkg<=2",
    "pkg<2",
    "pkg>1",
    "pkg >= 1, < 2",
    "o/r@v1",
    "git+https://github.com/o/r.git",
    "https://codeload.github.com/o/r/tar.gz/0123456789012345678901234567890123456789",
]


@pytest.mark.parametrize("ref", ALLOWED_PACKAGES)
def test_package_forms_allowed(ref):
    side = "a"  # validation does not depend on the language
    sub, problems = submit(f'[{side}]\npackages = ["{ref}"]')
    assert problems == [], problems
    assert sub is not None
    assert getattr(sub, side).packages == (ref,)


def test_ascii_version_only():
    for bad in ("\u0664.\u0664", "4.4\u00b2", "4.4 ", "4", "4.4.4.4"):
        sub, problems = submit(f'[a]\nr = "{bad}"')
        assert sub is None and "`[a].r`" in problems[0], bad


def test_checkbox_lines_parse_in_linear_time():
    """A checkbox line padded with blanks (an issue body allows ~65k characters) must not make
    the pattern backtrack over every blank."""
    import time

    from pyq_registry.issue import checked

    line = "- [x] a" + " " * 60_000 + "b   "
    t = time.perf_counter()
    assert checked(line) == ["a" + " " * 60_000 + "b"]
    assert time.perf_counter() - t < 0.5  # the quadratic pattern took about 10 s here
    assert checked("- [x]   10,000  \n- [ ] 100\n* [X] macos") == ["10,000", "macos"]


def test_a_pinned_submission_is_told_what_a_rerun_runs():
    """The acceptance says that it runs once and what /rerun does."""
    from pyq_registry import comments
    from pyquivalent.submission import parse_submission

    side = {"language": "python", "code": "import numpy\ndef run(data):\n    return data\n",
            "packages": ["numpy==2.1.0"]}  # fmt: skip
    sub = parse_submission(
        {"title": "t", "a": side, "b": side, "data": {"generator": "panel/v1", "sizes": [1000]}}
    )
    text = comments.accepted(sub, rotation_days=30)
    assert "Both sides are pinned, so this runs once." in text
    assert "Comment `/rerun` to run it again." in text
