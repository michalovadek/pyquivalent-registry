from __future__ import annotations

import io
import json
import urllib.error
import urllib.request
from datetime import UTC, datetime

import pytest
from pyq_registry import github


class Resp(io.BytesIO):
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def http_error(code):
    return urllib.error.HTTPError("https://x", code, "boom", {}, io.BytesIO(b"{}"))  # type: ignore[arg-type]


def test_headers_and_one_retry_on_5xx(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "sekret-token")
    monkeypatch.setenv("GITHUB_API_URL", "https://api.example.test")
    calls = []

    def fake_urlopen(req, timeout=None):
        calls.append(req)
        if len(calls) == 1:
            raise http_error(502)
        return Resp(json.dumps({"id": 5, "body": "x"}).encode())

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(github.time, "sleep", lambda s: None)
    gh = github.GitHub("o/r")
    assert gh.create_comment(3, "hi")["id"] == 5
    assert len(calls) == 2
    req = calls[-1]
    assert req.full_url == "https://api.example.test/repos/o/r/issues/3/comments"
    assert req.get_header("User-agent") == "pyquivalent-registry"
    assert json.loads(req.data) == {"body": "hi"}
    # the token is never forwarded on a redirect
    assert "Authorization" not in req.headers
    assert req.unredirected_hdrs["Authorization"] == "Bearer sekret-token"


def test_list_workflow_runs_pages(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    seen = []
    pages = [
        {"total_count": 101, "workflow_runs": [{"id": i} for i in range(100)]},
        {"total_count": 101, "workflow_runs": [{"id": 100}]},
    ]

    def fake_urlopen(req, timeout=None):
        seen.append(req.full_url)
        return Resp(json.dumps(pages[len(seen) - 1]).encode())

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    since = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
    runs = github.GitHub("o/r").list_workflow_runs("run.yml", since)
    assert [r["id"] for r in runs] == list(range(101))
    assert "/repos/o/r/actions/workflows/run.yml/runs?created=%3E%3D2026-12-16" in seen[0]
    assert "page=2" in seen[1]


def test_missing_token_is_an_error(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    with pytest.raises(github.GitHubError):
        github.GitHub("o/r")


def test_find_bot_comment_trusts_only_our_bot(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.delenv("PYQ_BOT_LOGIN", raising=False)
    page = [
        {"id": 1, "body": "<!-- m -->", "user": {"type": "User", "login": "alice"}},
        {"id": 2, "body": "<!-- m -->", "user": {"type": "Bot", "login": "other-app[bot]"}},
        {"id": 3, "body": "<!-- m --> hi", "user": {"type": "Bot", "login": "github-actions[bot]"}},
        {"id": 4, "body": "<!-- m -->", "user": {"type": "User", "login": "my-app[bot]"}},
    ]
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda req, timeout=None: Resp(json.dumps(page).encode())
    )
    assert github.GitHub("o/r").find_bot_comment(1, "<!-- m -->")["id"] == 3
    assert not github.is_bot({"user": {"type": "Bot", "login": "other-app[bot]"}})
    monkeypatch.setenv("PYQ_BOT_LOGIN", "my-app[bot]")  # the login is what counts
    assert github.GitHub("o/r").find_bot_comment(1, "<!-- m -->")["id"] == 4


def test_4xx_is_not_retried_and_persistent_5xx_gives_two_calls(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "sekret-token")
    monkeypatch.setattr(github.time, "sleep", lambda s: None)
    calls = []

    def failing(code):
        def fake(req, timeout=None):
            calls.append(req)
            raise http_error(code)

        return fake

    monkeypatch.setattr(urllib.request, "urlopen", failing(403))
    with pytest.raises(github.GitHubError):
        github.GitHub("o/r").get_issue(1)
    assert len(calls) == 1
    calls.clear()
    monkeypatch.setattr(urllib.request, "urlopen", failing(503))
    with pytest.raises(github.GitHubError) as e:
        github.GitHub("o/r").get_issue(1)
    assert len(calls) == 2
    assert "sekret-token" not in str(e.value)


def test_timeout_and_bad_json_become_github_errors(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")

    def slow(req, timeout=None):
        raise TimeoutError("slow")

    monkeypatch.setattr(urllib.request, "urlopen", slow)
    with pytest.raises(github.GitHubError):
        github.GitHub("o/r").get_issue(1)
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None: Resp(b"<html>"))
    with pytest.raises(github.GitHubError):
        github.GitHub("o/r").get_issue(1)


def test_list_repo_comments_adds_issue_number(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    from datetime import UTC, datetime

    page = [{"id": 1, "issue_url": "https://api.github.com/repos/o/r/issues/42"}]
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda req, timeout=None: Resp(json.dumps(page).encode())
    )
    out = github.GitHub("o/r").list_repo_comments(datetime(2026, 1, 1, tzinfo=UTC))
    assert out[0]["issue_number"] == 42


def test_a_comment_that_cannot_be_folded_away_is_no_error(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    sent = []

    def answer(raw):
        def urlopen(req, timeout=None):
            sent.append((req.full_url, json.loads(req.data)))
            return Resp(raw)

        monkeypatch.setattr(urllib.request, "urlopen", urlopen)
        return github.GitHub("o/r").hide_comment({"id": 7, "node_id": "IC_x"})

    assert answer(b'{"data": {}}') is True
    assert sent[0][0].endswith("/graphql") and sent[0][1]["variables"] == {"id": "IC_x"}
    assert answer(b'{"errors": [{"message": "no permission"}]}') is False
    assert answer(b"not json") is False


def test_bad_utf8_and_truncation(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None: Resp(b"\xff\xfe"))
    with pytest.raises(github.GitHubError):
        github.GitHub("o/r").get_issue(1)
    full = json.dumps([{"id": i} for i in range(github.PER_PAGE)]).encode()
    monkeypatch.setattr(urllib.request, "urlopen", lambda req, timeout=None: Resp(full))
    with pytest.raises(github.GitHubTruncated):
        github.GitHub("o/r").list_repo_comments(__import__("datetime").datetime(2026, 1, 1))


def test_sha_of_a_ref(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "sekret")
    monkeypatch.setattr(github.time, "sleep", lambda s: None)
    sha = "0123456789abcdef" * 2 + "01234567"
    seen, answers = [], {"commits/main": {"sha": sha}, "commits/HEAD": {"sha": sha}}
    codes = {"commits/gone": 404, "commits/a%2Fb": 422, "commits/busy": 403, "commits/odd": None}

    def fake_urlopen(req, timeout=None):
        seen.append(req.full_url)
        tail = "/".join(req.full_url.split("/")[-2:])
        if codes.get(tail):
            raise http_error(codes[tail])
        return Resp(json.dumps(answers.get(tail, {"sha": "<html>"})).encode())

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    gh = github.GitHub("o/r")
    assert gh.sha("own", "repo", "main") == sha == gh.sha("own", "repo", None)  # default branch
    assert seen[0] == "https://api.github.com/repos/own/repo/commits/main"
    assert gh.sha("own", "repo", "gone") is None and gh.sha("own", "repo", "a/b") is None
    for ref in ("busy", "odd"):  # a rate limit; an answer that is no commit
        with pytest.raises(github.GitHubError) as e:
            gh.sha("own", "repo", ref)
        assert "sekret" not in str(e.value)
