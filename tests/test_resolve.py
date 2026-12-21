"""resolve: git references become commit SHAs (and codeload tarballs) before a run."""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.request
from dataclasses import replace

import pytest
from fakes import StubRefs
from pyq_registry import resolve
from pyquivalent.submission import Side, parse_submission, side_is_pinned

SHA = "0123456789abcdef0123456789abcdef01234567"
SHA2 = "fedcba9876543210fedcba9876543210fedcba98"


def side(language: str, *packages: str) -> Side:
    code = "function(data) data" if language == "r" else "def run(data):\n    return data\n"
    return Side(language=language, code=code, packages=tuple(packages), inferred=())  # type: ignore[arg-type]


def test_python_git_ref_becomes_a_codeload_tarball():
    stub = StubRefs({("py-econometrics", "pyfixest", "main"): SHA})
    ref = "pyfixest @ git+https://github.com/py-econometrics/pyfixest@main"
    new, entries = resolve.resolve_side(side("python", ref, "numpy"), stub, "b")
    tarball = f"https://codeload.github.com/py-econometrics/pyfixest/tar.gz/{SHA}"
    assert new.packages == (f"pyfixest @ {tarball}", "numpy")
    assert entries == [
        {"side": "b", "ref": ref, "resolved": f"pyfixest @ {tarball}", "sha": SHA,
         "tarball": tarball},
    ]  # fmt: skip
    assert stub.calls == [("py-econometrics", "pyfixest", "main")]


def test_python_git_ref_without_a_ref_uses_the_default_branch():
    stub = StubRefs({("o", "pkg", None): SHA})
    new, _ = resolve.resolve_side(side("python", "pkg @ git+https://github.com/o/pkg.git"), stub)
    assert new.packages == (f"pkg @ https://codeload.github.com/o/pkg/tar.gz/{SHA}",)


def test_python_fragment_and_extras_are_kept():
    stub = StubRefs({("o", "mono", "v1.2"): SHA})
    ref = "pkg[fast] @ git+https://github.com/o/mono@v1.2#subdirectory=python"
    new, _ = resolve.resolve_side(side("python", ref), stub)
    url = f"https://codeload.github.com/o/mono/tar.gz/{SHA}#subdirectory=python"
    assert new.packages == (f"pkg[fast] @ {url}",)


def test_r_github_ref_is_pinned_in_paks_own_form():
    stub = StubRefs({("lrberge", "fixest", "master"): SHA})
    new, entries = resolve.resolve_side(side("r", "github::lrberge/fixest@master"), stub)
    assert new.packages == (f"github::lrberge/fixest@{SHA}",)
    assert entries[0]["tarball"] == f"https://codeload.github.com/lrberge/fixest/tar.gz/{SHA}"
    assert side_is_pinned(new)


def test_r_git_https_ref_name_prefix_and_subdir():
    stub = StubRefs({("o", "r", "v0.12"): SHA, ("o", "mono", None): SHA2})
    new, _ = resolve.resolve_side(
        side("r", "git::https://github.com/o/r.git@v0.12", "pk=github::o/mono/pkg"), stub
    )
    assert new.packages == (f"github::o/r@{SHA}", f"pk=github::o/mono/pkg@{SHA2}")


def test_a_full_sha_needs_no_lookup():
    stub = StubRefs()
    ref = f"github::o/r@{SHA}"
    new, entries = resolve.resolve_side(side("r", ref), stub)
    assert new.packages == (ref,) and stub.calls == []
    assert entries[0]["sha"] == SHA
    py = f"pkg @ git+https://github.com/o/pkg@{SHA}"
    new, _ = resolve.resolve_side(side("python", py), stub)
    assert new.packages == (f"pkg @ https://codeload.github.com/o/pkg/tar.gz/{SHA}",)
    assert stub.calls == []


@pytest.mark.parametrize(
    ("language", "ref"),
    [
        ("r", "fixest"),
        ("r", "fixest@0.12.1"),
        ("r", "gitlab::o/r@main"),
        ("r", "github::o/r#12"),  # a pull request: left to pak
        ("r", "github::o/r@*release"),
        ("r", "github::o/r/../x@main"),
        ("r", "url::https://example.org/pkg.tar.gz"),
        ("python", "numpy==2.1.0"),
        ("python", "pkg @ https://example.org/pkg-1.0.tar.gz"),
        ("python", "pkg @ git+https://gitlab.com/o/r@main"),
        ("python", "pkg @ git+https://github.com.evil.example/o/r@main"),
        ("python", "pkg @ git+https://github.com/o/r@-x"),
        ("python", "pkg @ git+https://github.com/o/r@a..b"),
    ],
)
def test_other_refs_are_left_alone(language, ref):
    stub = StubRefs({("o", "r", "main"): SHA})
    new, entries = resolve.resolve_side(side(language, ref), stub)
    assert new.packages == (ref,) and entries == [] and stub.calls == []


def test_an_unknown_ref_is_left_as_given_and_noted():
    stub = StubRefs()
    ref = "github::o/r@no-such-branch"
    new, entries = resolve.resolve_side(side("r", ref), stub, "a")
    assert new.packages == (ref,)
    assert entries == [{"side": "a", "ref": ref, "resolved": ref, "sha": None, "tarball": None,
                        "note": "not found on GitHub"}]  # fmt: skip


def test_lookup_failure_is_raised():
    with pytest.raises(resolve.ResolveError):
        resolve.resolve_side(side("r", "github::o/r@main"), StubRefs(fail=True))


def test_same_ref_is_looked_up_once():
    stub = StubRefs({("o", "r", "main"): SHA})
    resolve.resolve_side(side("r", "github::o/r@main", "x=github::o/r@main"), stub)
    assert stub.calls == [("o", "r", "main")]


def test_resolved_submission_parses_and_is_pinned():
    raw = {
        "title": "t",
        "a": {"language": "r", "code": "function(data) data", "packages": ["github::o/r@main"]},
        "b": {"language": "python", "code": "def run(data):\n    return data\n",
              "packages": ["r @ git+https://github.com/o/r@main"]},
        "data": {"generator": "cross_section/v1", "sizes": [1000]},
    }  # fmt: skip
    sub = parse_submission(raw)
    stub = StubRefs({("o", "r", "main"): SHA})
    new, entries = resolve.resolve_submission(sub, stub)
    assert [e["side"] for e in entries] == ["a", "b"]
    again = parse_submission(json.loads(json.dumps(new.to_json())))
    assert again == new and again.is_pinned("a") and again.is_pinned("b")
    assert new.content_hash() != sub.content_hash()
    assert replace(new, a=sub.a, b=sub.b) == sub  # nothing but the refs changed


# ------------------------------------------------------------------ the default client


class Resp(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def http_error(code):
    return urllib.error.HTTPError("https://x", code, "no", {}, io.BytesIO(b""))  # type: ignore[arg-type]


def test_client_asks_for_the_sha_media_type(monkeypatch):
    seen = []

    def fake(req, timeout=None):
        seen.append(req)
        return Resp(SHA.encode())

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    refs = resolve.GitHubRefs(api="https://api.example.test", token="tok")
    assert refs.sha("o", "r", "feature/x") == SHA
    req = seen[0]
    assert req.full_url == "https://api.example.test/repos/o/r/commits/feature%2Fx"
    assert req.get_header("Accept") == "application/vnd.github.sha"
    assert req.get_header("Authorization") == "Bearer tok"


def test_client_default_branch_then_commit(monkeypatch):
    answers = [Resp(json.dumps({"default_branch": "trunk"}).encode()), Resp(SHA.encode())]
    seen = []

    def fake(req, timeout=None):
        seen.append(req.full_url)
        return answers.pop(0)

    monkeypatch.setattr(urllib.request, "urlopen", fake)
    assert resolve.GitHubRefs(api="https://a.test").sha("o", "r", None) == SHA
    assert seen == ["https://a.test/repos/o/r", "https://a.test/repos/o/r/commits/trunk"]


@pytest.mark.parametrize(("code", "found"), [(404, None), (422, None)])
def test_client_unknown_ref(monkeypatch, code, found):
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda req, timeout=None: (_ for _ in ()).throw(http_error(code))
    )
    assert resolve.GitHubRefs(api="https://a.test").sha("o", "r", "x") is found


@pytest.mark.parametrize("code", [403, 429, 500])
def test_client_outage_or_rate_limit_is_an_error(monkeypatch, code):
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda req, timeout=None: (_ for _ in ()).throw(http_error(code))
    )
    with pytest.raises(resolve.ResolveError) as e:
        resolve.GitHubRefs(api="https://a.test", token="sekret").sha("o", "r", "x")
    assert "sekret" not in str(e.value)


def test_client_refuses_a_reply_that_is_not_a_sha(monkeypatch):
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None: Resp(b"<html>"))
    with pytest.raises(resolve.ResolveError):
        resolve.GitHubRefs(api="https://a.test").sha("o", "r", "x")


def test_pinned_like_requires_the_commit_a_snapshot_pins():
    raw = {
        "title": "t",
        "a": {"language": "r", "code": "function(data) data",
              "packages": [f"github::o/r@{SHA}"]},
        "b": {"language": "python", "code": "def run(data):\n    return data\n"},
        "data": {"generator": "cross_section/v1", "sizes": [1000]},
    }  # fmt: skip
    sub = parse_submission(raw)
    same = sub.to_json()
    assert resolve.pinned_like(sub, same) == sub
    other = sub.to_json()
    other["a"]["packages"] = [f"github::o/r@{SHA2}"]
    with pytest.raises(resolve.PinMismatch):
        resolve.pinned_like(sub, other)
    other["a"]["packages"] = ["github::o/r@main"]  # no commit at all where one was pinned
    with pytest.raises(resolve.PinMismatch):
        resolve.pinned_like(sub, other)
