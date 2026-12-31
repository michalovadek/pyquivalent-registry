from __future__ import annotations

import json
from datetime import timedelta

from fakes import BOT_LOGIN, NOW, body, make_issue
from fakes import fake as setup
from pyq_registry import config, intake, post
from pyq_registry.comments import MARKER
from pyq_registry.state import read_snapshot

CFG = config.RegistryConfig()


def go(gh, issue, root, *, cfg=CFG, apply=True, action="opened"):
    event = {"action": action, "sender": issue["user"], "issue": gh.get_issue(issue["number"])}
    res = intake.prepare(event, gh, repo_root=root, cfg=cfg, now=NOW)
    if apply:
        intake.apply(res, gh)
    return res


def test_accept_writes_snapshot_labels_and_a_summary(tmp_path):
    issue = make_issue(7)
    gh = setup(issue)
    res = go(gh, issue, tmp_path)
    assert res.status == "accepted"
    path = tmp_path / "submissions" / "7.json"
    snap, sub = read_snapshot(path)
    assert (snap["id"], snap["author"], snap["issue"]) == ("7", "alice", 7)
    assert snap["created_at"] == issue["created_at"]
    assert snap["content_hash"] == sub.content_hash()  # the hash of the submission it describes
    text = path.read_text(encoding="utf-8")
    assert (
        text
        == json.dumps(snap, sort_keys=True, ensure_ascii=False, allow_nan=False, indent=2) + "\n"
    )
    assert gh.labels[7] == {"pyq:submission", "pyq:queued"}
    assert "pyq:queued" in res.labels_add
    md = res.comment_md
    assert MARKER in md and "**Queued.**" in md
    assert gh.find_bot_comment(7, MARKER)["body"] == md
    assert "latest" in md.lower()  # unpinned: tracking


def test_not_from_form(tmp_path):
    issue = make_issue(3, text="please compare these")
    gh = setup(issue)
    res = go(gh, issue, tmp_path)
    assert res.status == "invalid"
    assert "form" in res.comment_md
    assert "pyq:invalid" in gh.labels[3]


def test_ignored_without_submission_label(tmp_path):
    issue = make_issue(4, labels=("bug",))
    gh = setup(issue)
    res = go(gh, issue, tmp_path)
    assert res.status == "ignored" and res.comment_md == ""
    assert gh.comments == {} and gh.labels[4] == {"bug"}


def test_rate_limit(tmp_path):
    issues = [make_issue(n, created=NOW - timedelta(hours=n)) for n in range(1, 6)]
    old = make_issue(20, created=NOW - timedelta(hours=30))  # outside the window
    other = make_issue(21, login="bob")
    mine = make_issue(10)
    gh = setup(*issues, old, other, mine)
    res = go(gh, mine, tmp_path)
    assert res.status == "rate_limited"
    assert "5" in res.comment_md and "24" in res.comment_md
    assert "pyq:queued" not in gh.labels[10]
    assert not (tmp_path / "submissions").exists()
    # four earlier issues in the window are fine
    gh2 = setup(*issues[:4], old, other, make_issue(10))
    assert go(gh2, gh2.issues[10], tmp_path).status == "accepted"


def test_young_account(tmp_path):
    issue = make_issue(5, login="newbie")
    gh = setup(issue, users={"newbie": NOW - timedelta(days=3)})
    res = go(gh, issue, tmp_path)
    assert res.status == "invalid"
    assert "30" in res.comment_md and "days" in res.comment_md
    assert "pyq:invalid" in gh.labels[5]
    assert not (tmp_path / "submissions").exists()


def test_an_accepted_form_becomes_the_comparison_with_the_form_below(tmp_path):
    issue = make_issue(5)
    gh = setup(issue)
    assert go(gh, issue, tmp_path).status == "accepted"
    shown = gh.issues[5]["body"]
    assert shown.startswith("**A · R**\n\n```r\nlibrary(fixest)")
    assert post.original(shown) == body()
    # the bot's own edit is no new submission
    assert go(gh, gh.get_issue(5), tmp_path, action="edited").status == "ignored"


def test_a_form_edited_meanwhile_or_refused_stays_as_it_is(tmp_path):
    issue = make_issue(5)
    gh = setup(issue)
    res = intake.prepare({"action": "opened", "issue": dict(issue)}, gh, repo_root=tmp_path,
                         cfg=CFG, now=NOW)  # fmt: skip
    gh.issues[5]["body"] = body() + "\nP.S."
    intake.apply(res, gh)
    assert gh.issues[5]["body"] == body() + "\nP.S." and "update_issue" not in gh.writes
    bad = make_issue(6, text=body().replace("panel/v1", "my/own"))
    gh = setup(bad)
    assert go(gh, bad, tmp_path).status == "invalid"
    assert gh.issues[6]["body"] == bad["body"] and "update_issue" not in gh.writes


def test_status_comment_updated_not_duplicated(tmp_path):
    text = body().replace("panel/v1", "")
    issue = make_issue(6, text=text)
    gh = setup(issue)
    assert go(gh, issue, tmp_path).status == "invalid"
    gh.issues[6]["body"] = body()  # the author fixes the issue
    res = go(gh, gh.issues[6], tmp_path)
    assert res.status == "accepted"
    assert len(gh.comments[6]) == 1
    assert "**Queued.**" in gh.comments[6][0]["body"]
    assert gh.labels[6] == {"pyq:submission", "pyq:queued"}  # exactly one state label


def test_edit_after_acceptance_ignored(tmp_path):
    issue = make_issue(8)
    gh = setup(issue)
    assert go(gh, issue, tmp_path).status == "accepted"
    snap = (tmp_path / "submissions" / "8.json").read_text(encoding="utf-8")
    gh.issues[8]["body"] = body().replace("panel/v1", "cross_section/v1")
    gh.labels[8] = {"pyq:submission", "pyq:done"}
    before = gh.comments[8][0]["body"]
    res = go(gh, gh.issues[8], tmp_path)
    assert res.status == "ignored"
    assert (tmp_path / "submissions" / "8.json").read_text(encoding="utf-8") == snap
    assert gh.labels[8] == {"pyq:submission", "pyq:done"}
    assert gh.comments[8][0]["body"] == before and len(gh.comments[8]) == 1


def test_mentions_escaped(tmp_path):
    text = body().replace("panel/v1", "@everyone <!-- pyq-status -->")
    issue = make_issue(9, text=text, title="hi @octocat")
    gh = setup(issue)
    res = go(gh, issue, tmp_path)
    assert "@everyone" not in res.comment_md and "@\u200beveryone" in res.comment_md
    assert res.comment_md.count(MARKER) == 1  # user text cannot forge the marker


def test_size_limits(tmp_path):
    big = body().replace("- [ ] 1,000,000", "- [x] 1,000,000")
    issue = make_issue(14, text=big)
    gh = setup(issue)
    assert go(gh, issue, tmp_path).status == "accepted"  # at the limit
    cfg = config.RegistryConfig(max_rows=50_000)
    issue = make_issue(14, text=big)
    res = go(setup(issue), issue, tmp_path / "x", cfg=cfg)
    assert res.status == "invalid" and "50,000" in res.comment_md
    mac = big.replace("- [ ] macos", "- [x] macos")
    issue2 = make_issue(15, text=mac)
    res = go(setup(issue2), issue2, tmp_path / "y")
    assert res.status == "invalid"
    assert "100,000" in res.comment_md and "macos" in res.comment_md.lower()
    ok = body().replace("- [ ] macos", "- [x] macos")  # 100,000 on macOS is allowed
    issue3 = make_issue(16, text=ok)
    assert go(setup(issue3), issue3, tmp_path / "z").status == "accepted"


def test_prepare_does_not_touch_github(tmp_path):
    issue = make_issue(30)
    gh = setup(issue)
    res = go(gh, issue, tmp_path, apply=False)
    assert res.status == "accepted" and (tmp_path / "submissions" / "30.json").exists()
    assert gh.writes == [] and gh.comments == {} and gh.labels[30] == {"pyq:submission"}
    assert "pyq:queued" in res.labels_add and res.comment_md
    intake.apply(res, gh)
    assert gh.labels[30] == {"pyq:submission", "pyq:queued"} and len(gh.comments[30]) == 1
    bad = make_issue(31, text="nope")
    gh = setup(bad)
    res = go(gh, bad, tmp_path, apply=False)
    assert res.status == "invalid" and "form" in res.comment_md and gh.writes == []


def test_ref_names():
    from pyq_registry.comments import ref_name

    assert ref_name("git+https://github.com/o/pyfixest.git@main", "python") == "pyfixest"
    assert ref_name("pkg[extra]==1.0", "python") == "pkg"
    assert ref_name("mypkg @ https://example.test/x.whl", "python") == "mypkg"
    assert ref_name("url::https://example.test/src/fixest_0.12.tar.gz", "r") == "fixest"
    assert ref_name("https://codeload.github.com/o/repo/tar.gz/" + "a" * 40, "r") == "repo"
    assert ref_name("lrberge/fixest@v0.12", "r") == "fixest"


# ----------------------------------------------------------------- /rerun


def rerun(
    gh, n, text, *, login="alice", root, at=NOW, apply=True, action="created", kind="User", **ev
):
    comment = gh.add_user_comment(n, login, text, at, kind=kind)
    event = {
        "action": action,
        "issue": {**gh.get_issue(n), **ev},
        "comment": comment,
        "sender": {"login": login, "type": kind},
    }
    res = intake.prepare_rerun(event, gh, repo_root=root, cfg=CFG, now=at)
    if apply:
        intake.apply(res, gh)
    return res


def bot_comments(gh, n):
    return [c for c in gh.comments[n] if c["user"]["login"] == BOT_LOGIN]


def accepted(tmp_path, n=1, text=None):
    issue = make_issue(n, text=text)
    gh = setup(issue)
    assert go(gh, issue, tmp_path).status == "accepted"
    gh.labels[n] = {"pyq:submission", "pyq:done"}
    return gh


def test_rerun_writes_numbered_requests_of_the_submission(tmp_path):
    gh = accepted(tmp_path)
    assert rerun(gh, 1, "/rerun", root=tmp_path).status == "accepted"
    assert rerun(gh, 1, "thanks!\n/rerun", root=tmp_path).status == "accepted"
    d = tmp_path / "submissions" / "1.reruns"
    assert sorted(p.name for p in d.iterdir()) == ["1.json", "2.json"]
    req = json.loads((d / "1.json").read_text("utf-8"))
    snap, sub = read_snapshot(tmp_path / "submissions" / "1.json")
    assert (req["issue"], req["rerun"], req["author"]) == (1, 1, "alice")
    assert req["submission"] == sub.to_json() and req["content_hash"] == snap["content_hash"]
    assert gh.labels[1] == {"pyq:submission", "pyq:queued"}


def test_rerun_keeps_results_block_and_edits_only_its_own(tmp_path):
    gh = accepted(tmp_path)
    status = bot_comments(gh, 1)[0]
    status["body"] = status["body"].replace(
        "<!-- /pyq-results -->", "RESULTS: agree to 1e-9\n<!-- /pyq-results -->"
    )
    rerun(gh, 1, "/rerun", root=tmp_path)
    rerun(gh, 1, "/rerun", root=tmp_path)
    (status,) = bot_comments(gh, 1)
    assert "RESULTS: agree to 1e-9" in status["body"]
    assert status["body"].count("<!-- pyq-rerun -->") == 1
    assert "Rerun 2 queued" in status["body"] and "Rerun 1 queued" not in status["body"]
    assert "**Queued.** The results" in status["body"]  # original block kept verbatim


def test_rerun_without_status_comment_does_not_say_queued_heading(tmp_path):
    gh = accepted(tmp_path)
    gh.comments[1] = []
    rerun(gh, 1, "/rerun", root=tmp_path)
    (status,) = bot_comments(gh, 1)
    assert "**Queued.**" not in status["body"] and "pyq-rerun" in status["body"]


def test_rerun_while_running_keeps_label(tmp_path):
    gh = accepted(tmp_path)
    gh.labels[1] = {"pyq:submission", "pyq:running"}
    res = rerun(gh, 1, "/rerun", root=tmp_path)
    assert res.status == "accepted" and (tmp_path / "submissions" / "1.reruns").exists()
    assert gh.labels[1] == {"pyq:submission", "pyq:running"}
    assert "after the current run" in bot_comments(gh, 1)[0]["body"]


def test_rerun_prepare_does_not_touch_github(tmp_path):
    gh = accepted(tmp_path)
    gh.writes.clear()
    rerun(gh, 1, "/rerun", root=tmp_path, apply=False)
    assert (tmp_path / "submissions" / "1.reruns" / "1.json").exists() and gh.writes == []
    assert gh.labels[1] == {"pyq:submission", "pyq:done"}


def test_rerun_ignores_other_comments_and_unknown_issues(tmp_path):
    gh = accepted(tmp_path)
    assert rerun(gh, 1, "looks good, no /rerun needed", root=tmp_path).status == "ignored"
    issue = make_issue(2)
    gh.add_issue(issue)  # never accepted: no snapshot
    assert rerun(gh, 2, "/rerun", root=tmp_path).status == "ignored"
    assert not (tmp_path / "submissions" / "2.reruns").exists()


def test_rerun_ignores_edits_bots_locked_and_closed(tmp_path):
    gh = accepted(tmp_path)
    assert rerun(gh, 1, "/rerun", root=tmp_path, action="edited").status == "ignored"
    assert rerun(gh, 1, "/rerun", root=tmp_path, action="deleted").status == "ignored"
    assert rerun(gh, 1, "/rerun", root=tmp_path, login="some-bot[bot]", kind="Bot").status == (
        "ignored"
    )
    assert rerun(gh, 1, "/rerun", root=tmp_path, locked=True).status == "ignored"
    assert rerun(gh, 1, "/rerun", root=tmp_path, state="closed").status == "ignored"
    assert not (tmp_path / "submissions" / "1.reruns").exists()
    assert len(bot_comments(gh, 1)) == 1


def test_rerun_with_arguments_gets_a_reply_not_a_status_edit(tmp_path):
    gh = accepted(tmp_path)
    before = bot_comments(gh, 1)[0]["body"]
    res = rerun(gh, 1, "/rerun pyfixest==0.30.0 $(curl evil)", root=tmp_path)
    assert res.status == "invalid" and "variation_of" in res.comment_md
    assert "curl" not in res.comment_md  # the arguments are not echoed
    assert not (tmp_path / "submissions" / "1.reruns").exists()
    assert gh.labels[1] == {"pyq:submission", "pyq:done"}
    status, reply = bot_comments(gh, 1)
    assert status["body"] == before and "variation_of" in reply["body"]
    assert MARKER not in reply["body"]


def test_refusal_replies_once_per_user_per_day(tmp_path):
    gh = accepted(tmp_path)
    for _ in range(3):
        rerun(gh, 1, "/rerun nosuchpkg==1.0", root=tmp_path)
    assert len(bot_comments(gh, 1)) == 2  # status + one reply
    rerun(gh, 1, "/rerun nosuchpkg==1.0", login="bob", root=tmp_path)
    assert len(bot_comments(gh, 1)) == 3  # another person is told too
    rerun(gh, 1, "/rerun nosuchpkg==1.0", root=tmp_path, at=NOW + timedelta(days=1))
    assert len(bot_comments(gh, 1)) == 4  # and the next day again


def test_rerun_rate_limit_counts_comments_through_the_api(tmp_path):
    gh = accepted(tmp_path)
    for _ in range(10):
        assert rerun(gh, 1, "/rerun", root=tmp_path).status == "accepted"
    res = rerun(gh, 1, "/rerun", root=tmp_path)
    assert res.status == "rate_limited"
    assert len(list((tmp_path / "submissions" / "1.reruns").iterdir())) == 10
    status, *_, reply = bot_comments(gh, 1)
    assert "Rerun 10 queued" in status["body"] and "limit is 10" in reply["body"]
    # a different user is not affected; a day later the limit has reset
    assert rerun(gh, 1, "/rerun", login="bob", root=tmp_path).status == "accepted"
    later = NOW + timedelta(hours=25)
    assert rerun(gh, 1, "/rerun", root=tmp_path, at=later).status == "accepted"


def test_rerun_rate_limit_does_not_depend_on_files(tmp_path):
    gh = accepted(tmp_path)
    for _ in range(10):
        gh.add_user_comment(1, "alice", "/rerun", NOW - timedelta(hours=1))
    assert rerun(gh, 1, "/rerun", root=tmp_path).status == "rate_limited"


def test_rerun_young_account(tmp_path):
    gh = accepted(tmp_path)
    gh.users["newbie"] = NOW - timedelta(days=2)
    res = rerun(gh, 1, "/rerun", login="newbie", root=tmp_path)
    assert res.status == "invalid" and "30" in res.comment_md
    assert not (tmp_path / "submissions" / "1.reruns").exists()


def test_rerun_burst_judged_in_order_not_by_later_comments(tmp_path):
    gh = accepted(tmp_path)
    # 11 comments are already posted when the first one is processed
    comments = [gh.add_user_comment(1, "alice", "/rerun", NOW) for _ in range(11)]
    results = []
    for c in comments:
        event = {"action": "created", "issue": gh.get_issue(1), "comment": c}
        res = intake.prepare_rerun(event, gh, repo_root=tmp_path, cfg=CFG, now=NOW)
        intake.apply(res, gh)
        results.append(res.status)
    assert results == ["accepted"] * 10 + ["rate_limited"]


def test_rerun_rate_limit_fails_closed_on_truncation(tmp_path):
    gh = accepted(tmp_path)
    gh.truncate_comments = True
    res = rerun(gh, 1, "/rerun", root=tmp_path)
    assert res.status == "rate_limited" and "can't verify" in res.comment_md
    assert not (tmp_path / "submissions" / "1.reruns").exists()


def test_ref_name_distribution_files():
    from pyq_registry.comments import ref_name

    whl = "https://example.test/dl/my_pkg-1.2.3-py3-none-any.whl"
    assert ref_name(whl, "python") == "my_pkg"
    assert ref_name("https://example.test/dl/pyfixest-0.30.0.tar.gz", "python") == "pyfixest"
    assert ref_name("https://example.test/dl/my-pkg2-1.0.tar.gz", "python") == "my-pkg2"
    assert ref_name("git+https://github.com/o/my-pkg-2.git", "python") == "my-pkg-2"


def test_with_rerun_is_capped():
    from pyq_registry import comments as c

    body = c.MARKER + "\n" + "x" * 70_000
    assert len(c.with_rerun(body, c.rerun_block(["n"]))) <= c.MAX_COMMENT


# ----------------------------------------------------------------- regressions


def test_rerun_ignored_on_an_invalid_issue(tmp_path):
    """A maintainer stops a submission with pyq:invalid (and locks the issue); a /rerun posted
    before the lock, or by someone who still can, must not queue it again."""
    gh = accepted(tmp_path)
    gh.labels[1] = {"pyq:submission", "pyq:invalid"}
    gh.writes.clear()
    res = rerun(gh, 1, "/rerun", root=tmp_path)
    assert res.status == "ignored"
    assert gh.labels[1] == {"pyq:submission", "pyq:invalid"}
    assert not (tmp_path / "submissions" / "1.reruns").exists()
    assert gh.writes == []
    res = rerun(gh, 1, "/rerun pyfixest==0.30.0", root=tmp_path, login="bob")
    assert res.status == "ignored" and gh.labels[1] == {"pyq:submission", "pyq:invalid"}


def test_only_the_author_edit_is_checked(tmp_path):
    """An edit by someone other than the author is ignored (the workflow drops it before a
    runner starts, and the command checks again)."""
    text = body().replace("panel/v1", "")
    issue = make_issue(6, text=text)
    gh = setup(issue)
    assert go(gh, issue, tmp_path).status == "invalid"
    gh.issues[6]["body"] = body()
    event = {"action": "edited", "issue": gh.get_issue(6), "sender": {"login": "mallory"}}
    res = intake.prepare(event, gh, repo_root=tmp_path, cfg=CFG, now=NOW)
    assert res.status == "ignored" and not (tmp_path / "submissions").exists()
    event["sender"] = {"login": "Alice"}  # logins compare without case
    res = intake.prepare(event, gh, repo_root=tmp_path, cfg=CFG, now=NOW)
    assert res.status == "accepted"
