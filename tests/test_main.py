"""The command line (``python -m pyq_registry``): thin wrappers that read events and dispatch
inputs from files and the environment, driven here with ``FakeGitHub``."""

from __future__ import annotations

import json
import os
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fakes import FIX, NOW, FakeGitHub, StubRefs, body, fake, make_issue
from pyq_registry import comments, runflow, schedule
from pyq_registry.__main__ import main
from pyquivalent.submission import load_submission, parse_submission

REGISTRY = Path(__file__).resolve().parents[1]
BOT = "github-actions[bot]"
SITE = "https://o.github.io/r"
KEY = "ab" * 32
RID = "20261216T110000-windows-ababab"
DISPATCHED = datetime(2026, 12, 16, 11, 0, tzinfo=UTC)  # RID's dispatch time


def environ(tmp_path: Path, event: dict | None = None, name: str = "issues", **extra) -> dict:
    env = {
        "GITHUB_EVENT_NAME": name,
        "GITHUB_REF_NAME": "main",
        "GITHUB_REPOSITORY": "o/r",
        "PYQ_BOT_LOGIN": BOT,
    }
    if event is not None:
        path = tmp_path / f"event-{len(list(tmp_path.glob('event-*')))}.json"
        path.write_text(json.dumps(event), encoding="utf-8")
        env["GITHUB_EVENT_PATH"] = str(path)
    env.update({k: str(v) for k, v in extra.items()})
    return env


def cli(argv, gh, env, **kw) -> int:
    kw.setdefault("now", NOW)
    return main(argv, gh=gh, environ=env, **kw)


def bot_comment(gh: FakeGitHub, n: int, text: str, at: datetime = NOW) -> None:
    gh.add_user_comment(n, BOT, text, at, kind="Bot")


def accept(tmp_path: Path, gh: FakeGitHub, n: int) -> Path:
    """Run intake + intake-apply for issue ``n``; returns the repo root."""
    repo = tmp_path / "repo"
    repo.mkdir(exist_ok=True)
    env = environ(tmp_path, {"action": "opened", "issue": gh.get_issue(n)})
    res = tmp_path / f"intake-{n}.json"
    assert cli(["intake", "--repo", str(repo), "--result", str(res)], gh, env) == 0
    assert cli(["intake-apply", "--repo", str(repo), "--result", str(res)], gh, env) == 0
    return repo


# ------------------------------------------------------------------ intake


def test_intake_prepares_files_then_apply_writes_github(tmp_path):
    gh = fake(make_issue(1))
    repo = tmp_path / "repo"
    env = environ(tmp_path, {"action": "opened", "issue": gh.get_issue(1)})
    res = tmp_path / "res.json"
    assert cli(["intake", "--repo", str(repo), "--result", str(res)], gh, env) == 0
    assert (repo / "submissions" / "1.json").is_file()
    assert gh.writes == []  # nothing on GitHub before the push
    saved = json.loads(res.read_text(encoding="utf-8"))
    assert [r["status"] for r in saved] == ["accepted"]

    assert cli(["intake-apply", "--repo", str(repo), "--result", str(res)], gh, env) == 0
    assert gh.labels[1] == {"pyq:submission", "pyq:queued"}
    assert gh.find_bot_comment(1, comments.MARKER) is not None
    assert {"scheduler.yml", "site.yml", "noise.yml"} <= set(gh.enabled)
    assert gh.dispatched == [("scheduler.yml", "main", {})]


def test_intake_invalid_writes_no_files_and_does_not_kick_the_scheduler(tmp_path):
    gh = fake(make_issue(2, text=body().replace("panel/v1", "")))
    repo = tmp_path / "repo"
    env = environ(tmp_path, {"action": "opened", "issue": gh.get_issue(2)})
    res = tmp_path / "res.json"
    assert cli(["intake", "--repo", str(repo), "--result", str(res)], gh, env) == 0
    assert not (repo / "submissions").exists()
    assert cli(["intake-apply", "--repo", str(repo), "--result", str(res)], gh, env) == 0
    assert gh.labels[2] == {"pyq:submission", "pyq:invalid"}
    assert "Data is empty" in gh.find_bot_comment(2, comments.MARKER)["body"]
    assert gh.dispatched == []


def test_intake_needs_an_event_file(tmp_path):
    env = environ(tmp_path)  # no GITHUB_EVENT_PATH
    res = tmp_path / "res.json"
    assert cli(["intake", "--repo", str(tmp_path), "--result", str(res)], fake(), env) == 2
    assert not res.exists()


def test_intake_sweep_processes_lost_issues(tmp_path):
    old = NOW - timedelta(minutes=30)
    gh = fake(
        make_issue(1, created=old),  # never processed
        make_issue(2, created=NOW - timedelta(minutes=2)),  # its own run may still be queued
        make_issue(3, created=old, labels=("pyq:submission", "pyq:queued")),
        make_issue(4, created=old),  # snapshot pushed, but labels and comment were lost
        make_issue(5, created=old, state="closed"),
    )
    repo = tmp_path / "repo"
    first = environ(tmp_path, {"action": "opened", "issue": gh.get_issue(4)})
    assert (
        cli(["intake", "--repo", str(repo), "--result", str(tmp_path / "a.json")], gh, first) == 0
    )
    assert (repo / "submissions" / "4.json").is_file() and gh.labels[4] == {"pyq:submission"}

    env = environ(tmp_path, {"inputs": {}, "ref": "refs/heads/main"}, name="workflow_dispatch")
    res = tmp_path / "res.json"
    assert cli(["intake", "--repo", str(repo), "--result", str(res)], gh, env) == 0
    saved = json.loads(res.read_text(encoding="utf-8"))
    assert sorted(r["issue"] for r in saved) == [1, 4]
    assert cli(["intake-apply", "--repo", str(repo), "--result", str(res)], gh, env) == 0
    assert "pyq:queued" in gh.labels[1] and "pyq:queued" in gh.labels[4]
    assert gh.labels[2] == {"pyq:submission"} and gh.labels[5] == {"pyq:submission"}
    assert gh.find_bot_comment(4, comments.MARKER) is not None


def test_sweep_repair_never_overwrites_the_status_comment(tmp_path):
    old = NOW - timedelta(minutes=30)
    gh = fake(make_issue(4, created=old))
    repo = tmp_path / "repo"
    first = environ(tmp_path, {"action": "opened", "issue": gh.get_issue(4)})
    assert (
        cli(["intake", "--repo", str(repo), "--result", str(tmp_path / "a.json")], gh, first) == 0
    )
    status = (
        comments.MARKER + "\n" + comments.RESULTS_OPEN + "\nResults kept\n" + comments.RESULTS_CLOSE
    )
    bot_comment(gh, 4, status)
    env = environ(tmp_path, {"inputs": {}}, name="workflow_dispatch")
    res = tmp_path / "res.json"
    assert cli(["intake", "--repo", str(repo), "--result", str(res)], gh, env) == 0
    assert cli(["intake-apply", "--repo", str(repo), "--result", str(res)], gh, env) == 0
    assert "pyq:queued" in gh.labels[4]
    assert gh.find_bot_comment(4, comments.MARKER)["body"] == status
    assert "update_comment" not in gh.writes


def test_rerun_comment_through_intake_then_apply(tmp_path):
    gh = fake(make_issue(1))
    repo = accept(tmp_path, gh, 1)
    gh.labels[1] = {"pyq:submission", "pyq:done"}
    gh.dispatched.clear()
    c = gh.add_user_comment(1, "bob", "/rerun", NOW - timedelta(seconds=5))
    event = {"action": "created", "issue": gh.get_issue(1), "comment": c,
             "sender": {"login": "bob", "type": "User"}}  # fmt: skip
    env = environ(tmp_path, event, name="issue_comment")
    res = tmp_path / "rerun.json"
    assert cli(["intake", "--repo", str(repo), "--result", str(res)], gh, env) == 0
    assert (repo / "submissions" / "1.reruns" / "1.json").is_file()
    assert cli(["intake-apply", "--repo", str(repo), "--result", str(res)], gh, env) == 0
    assert gh.labels[1] == {"pyq:submission", "pyq:queued"}
    assert "Rerun 1 queued" in gh.find_bot_comment(1, comments.MARKER)["body"]
    assert gh.dispatched == [("scheduler.yml", "main", {})]


# ------------------------------------------------------------------ reaper and scheduler


def marker(sid, os="linux", key=KEY, trigger="new", request=None, date=None, at=DISPATCHED):
    """A dispatch marker line for a run dispatched at ``at``."""
    d = schedule.Dispatch(sid, trigger, os, request, key, date or at.date().isoformat())
    return schedule.dispatch_marker(d, schedule.run_id(at, os, key))


def dispatched(gh: FakeGitHub, n: int, at: datetime = DISPATCHED, **kw) -> str:
    """Append a dispatch marker line to issue ``n``'s marker comment, as the scheduler does
    (the comment is posted once, then edited); returns the line."""
    line = marker(str(n), at=at, **kw)
    mine = [c for c in gh.comments.get(n, []) if c["user"]["login"] == BOT]
    found = schedule.marker_comments(mine)
    if not found:
        bot_comment(gh, n, schedule.with_marker(None, line), at)
    else:
        existing = found[0]
        existing["body"] = schedule.with_marker(existing["body"], line)
        existing["updated_at"] = at.isoformat()
    return line


def test_reap_requeues_caps_and_ignores_forged_markers(tmp_path):
    stuck = NOW - timedelta(hours=8)
    gh = fake(
        *(
            make_issue(n, labels=("pyq:submission", "pyq:running"), updated=stuck)
            for n in (5, 6, 8)
        ),
        make_issue(7, labels=("pyq:submission", "pyq:running"), updated=NOW - timedelta(hours=1)),
    )
    for n in (5, 6, 8):
        dispatched(gh, n, stuck)
    dispatched(gh, 7, NOW - timedelta(hours=1))
    for _ in range(3):
        bot_comment(gh, 6, schedule.ATTEMPT_MARKER, stuck + timedelta(minutes=1))
        gh.add_user_comment(8, "mallory", schedule.ATTEMPT_MARKER, NOW)  # not the bot: ignored
        gh.add_user_comment(8, "other-app[bot]", schedule.ATTEMPT_MARKER, NOW, kind="Bot")
    assert cli(["reap", "--repo", str(tmp_path)], gh, environ(tmp_path)) == 0
    assert gh.writes[:2] == ["add_labels", "remove_label"]  # never without a state label
    assert gh.labels[5] == {"pyq:submission", "pyq:queued"}
    assert gh.labels[8] == {"pyq:submission", "pyq:queued"}
    assert schedule.ATTEMPT_MARKER in gh.comments[5][-1]["body"]
    assert gh.labels[6] == {"pyq:submission", "pyq:retrying"}
    last = gh.comments[6][-1]["body"]
    assert schedule.CAPPED_COMMENT in last and schedule.CAP_MARKER in last
    assert gh.labels[7] == {"pyq:submission", "pyq:running"}


def test_schedule_dispatches_posts_the_marker_and_sets_running(tmp_path):
    gh = fake(make_issue(1))
    repo = accept(tmp_path, gh, 1)
    gh.dispatched.clear()
    gh.writes.clear()
    assert cli(["schedule", "--repo", str(repo)], gh, environ(tmp_path)) == 0
    snap = json.loads((repo / "submissions" / "1.json").read_text(encoding="utf-8"))
    key = schedule.idempotency_key(snap["content_hash"], "new", "2026-12-16", "linux", None, "1")
    want = {"submission_id": "1", "run_id": f"20261216T120000-linux-{key[:6]}",
            "trigger": "new", "os": "linux", "request": "", "key": key}  # fmt: skip
    assert gh.dispatched == [("run.yml", "main", want)]
    assert gh.labels[1] == {"pyq:submission", "pyq:running"}
    (log,) = [c for c in gh.comments[1] if schedule.MARKERS in c["body"]]
    assert marker("1", key=key, at=NOW) in log["body"]
    # the marker and the label come first: a dispatched run always has its marker
    assert gh.writes == ["create_comment", "add_labels", "remove_label", "dispatch_workflow"]


def test_schedule_leaves_a_failed_dispatch_to_the_reaper(tmp_path):
    gh = fake(make_issue(1))
    repo = accept(tmp_path, gh, 1)
    gh.dispatched.clear()
    gh.fail_dispatch = True
    assert cli(["schedule", "--repo", str(repo)], gh, environ(tmp_path)) == 1
    assert gh.labels[1] == {"pyq:submission", "pyq:running"}
    assert schedule.DISPATCH_PREFIX in gh.comments[1][-1]["body"]


def test_schedule_ignores_forged_dispatch_markers(tmp_path):
    gh = fake(make_issue(1), make_issue(2, labels=("pyq:submission", "pyq:running")))
    forged = schedule.with_marker(schedule.with_marker(None, marker("2")), marker("2", os="macos"))
    gh.add_user_comment(2, "mallory", forged, NOW)
    gh.add_user_comment(2, "other-app[bot]", schedule.with_marker(None, marker("2", os="windows")),
                        NOW, kind="Bot")  # fmt: skip
    repo = accept(tmp_path, gh, 1)
    gh.dispatched.clear()
    cfg = tmp_path / "config.toml"
    cfg.write_text("max_concurrent_jobs = 2\n", encoding="utf-8")
    assert cli(["schedule", "--repo", str(repo), "--config", str(cfg)], gh, environ(tmp_path)) == 0
    assert [d[0] for d in gh.dispatched] == ["run.yml"]  # issue 2 counts as one job, not two


def test_schedule_sweeps_lost_intake_runs(tmp_path):
    gh = fake(
        make_issue(1, created=NOW - timedelta(minutes=30)),
        make_issue(2, created=NOW - timedelta(minutes=2)),
    )
    assert cli(["schedule", "--repo", str(tmp_path)], gh, environ(tmp_path)) == 0
    assert gh.dispatched == [("intake.yml", "main", {})]
    gh2 = fake(make_issue(2, created=NOW - timedelta(minutes=2)))
    assert cli(["schedule", "--repo", str(tmp_path)], gh2, environ(tmp_path)) == 0
    assert gh2.dispatched == []


# ------------------------------------------------------------------ resolve


SHA = "0123456789abcdef0123456789abcdef01234567"


def test_resolve_writes_the_submission_and_the_hash_output(tmp_path):
    gh = fake(make_issue(1))
    repo = accept(tmp_path, gh, 1)
    out, gh_out = tmp_path / "work", tmp_path / "gh-output"
    env = environ(tmp_path, PYQ_SUBMISSION_ID="1", PYQ_REQUEST="", GITHUB_OUTPUT=gh_out)
    assert (
        cli(["resolve", "--repo", str(repo), "--out", str(out)], None, env, refs=StubRefs({})) == 0
    )
    sub = load_submission(out / "submission.json")
    snap = json.loads((repo / "submissions" / "1.json").read_text(encoding="utf-8"))
    assert sub.content_hash() == snap["content_hash"]
    resolved = json.loads((out / "resolved.json").read_text(encoding="utf-8"))
    assert resolved["refs"] == [] and resolved["content_hash"] == sub.content_hash()
    assert gh_out.read_text(encoding="utf-8") == f"content_hash={sub.content_hash()}\n"


def test_resolve_a_rerun_request_with_a_git_ref(tmp_path):
    gh = fake(make_issue(1))
    repo = accept(tmp_path, gh, 1)
    snap = json.loads((repo / "submissions" / "1.json").read_text(encoding="utf-8"))
    sub = {k: v for k, v in snap.items() if k not in ("id", "author", "created_at", "issue",
                                                      "content_hash")}  # fmt: skip
    sub["b"]["packages"] = ["pyfixest @ git+https://github.com/py-econometrics/pyfixest@main"]
    req = repo / "submissions" / "1.reruns" / "2.json"
    req.parent.mkdir(parents=True)
    req.write_text(json.dumps({"submission": sub, "content_hash": "x"}), encoding="utf-8")
    out = tmp_path / "work"
    env = environ(tmp_path, PYQ_SUBMISSION_ID="1", PYQ_REQUEST="2")
    stub = StubRefs({("py-econometrics", "pyfixest", "main"): SHA})
    assert cli(["resolve", "--repo", str(repo), "--out", str(out)], None, env, refs=stub) == 0
    got = load_submission(out / "submission.json")
    tarball = f"https://codeload.github.com/py-econometrics/pyfixest/tar.gz/{SHA}"
    assert got.b.packages == (f"pyfixest @ {tarball}",)
    refs = json.loads((out / "resolved.json").read_text(encoding="utf-8"))["refs"]
    assert refs[0]["sha"] == SHA and refs[0]["tarball"] == tarball


def test_resolve_the_noise_submission(tmp_path):
    out = tmp_path / "work"
    env = environ(tmp_path, PYQ_SUBMISSION_ID="noise", PYQ_REQUEST="")
    assert cli(["resolve", "--repo", str(REGISTRY), "--out", str(out)], None, env,
               refs=StubRefs({})) == 0  # fmt: skip
    noise = load_submission(REGISTRY / "noise" / "avsa.toml")
    assert load_submission(out / "submission.json") == noise


@pytest.mark.parametrize(("sid", "req"), [("../1", ""), ("1", "x"), ("", ""), ("1", "../2")])
def test_resolve_refuses_bad_inputs(tmp_path, sid, req):
    out = tmp_path / "work"
    env = environ(tmp_path, PYQ_SUBMISSION_ID=sid, PYQ_REQUEST=req)
    assert cli(["resolve", "--repo", str(tmp_path), "--out", str(out)], None, env,
               refs=StubRefs({})) == 2  # fmt: skip
    assert not out.exists()


# ------------------------------------------------------------------ size check


def test_size_check_dir(tmp_path):
    d = tmp_path / "raw"
    (d / "s1000").mkdir(parents=True)
    (d / "s1000" / "x.bin").write_bytes(b"x" * 2048)
    env = environ(tmp_path)
    assert cli(["size-check", "--kind", "raw", "--dir", str(d)], None, env) == 0
    cfg = tmp_path / "config.toml"
    cfg.write_text("max_raw_artifact_mb = 0\n", encoding="utf-8")
    assert cli(["size-check", "--kind", "raw", "--dir", str(d), "--config", str(cfg)], None,
               env) == 1  # fmt: skip
    assert cli(["size-check", "--kind", "raw", "--dir", str(tmp_path / "none")], None, env) == 1


def test_size_check_refuses_links(tmp_path):
    d = tmp_path / "raw"
    d.mkdir()
    try:
        os.symlink(tmp_path / "elsewhere", d / "link")
    except (OSError, NotImplementedError):
        pytest.skip("this system cannot create symbolic links")
    assert cli(["size-check", "--kind", "raw", "--dir", str(d)], None, environ(tmp_path)) == 1


def test_size_check_artifact_through_the_api(tmp_path):
    gh = fake()
    env = environ(tmp_path, GITHUB_RUN_ID="99")
    gh.artifacts["99"] = {"result": 1000}
    assert cli(["size-check", "--kind", "result", "--artifact", "result"], gh, env) == 0
    gh.artifacts["99"] = {"result": 61 * 2**20}
    assert cli(["size-check", "--kind", "result", "--artifact", "result"], gh, env) == 1
    gh.artifacts["99"] = {}
    assert cli(["size-check", "--kind", "result", "--artifact", "result"], gh, env) == 1


# ------------------------------------------------------------------ stamp


STARTED, FINISHED = "2026-12-16T11:05:00Z", "2026-12-16T11:30:00Z"  # RID dispatched at 11:00


def record_dir(tmp_path: Path, name: str = "out", asked=("windows",), **edits) -> Path:
    """A record of a submission that asks for the operating systems ``asked``."""
    out = tmp_path / name
    shutil.copytree(FIX / "records" / "ols", out)
    rec = json.loads((out / "record.json").read_text(encoding="utf-8"))
    rec["submission"]["normalized"]["os"] = list(asked)
    sub = parse_submission(rec["submission"]["normalized"])
    rec["submission"]["content_hash"] = sub.content_hash()
    rec["run"].update(started=STARTED, finished=FINISHED)
    for dotted, value in edits.items():
        node = rec
        *path, last = dotted.split("__")
        for k in path:
            node = node[k]
        node[last] = value
    (out / "record.json").write_text(json.dumps(rec), encoding="utf-8")
    return out


def read_record(out: Path) -> dict:
    return json.loads((out / "record.json").read_text(encoding="utf-8"))


def stamp_env(tmp_path, out, **over):
    rec = read_record(out)
    values = {"PYQ_SUBMISSION_ID": "1", "PYQ_RUN_ID": RID, "PYQ_TRIGGER": "new",
              "PYQ_OS": "windows", "PYQ_KEY": KEY,
              "PYQ_CONTENT_HASH": rec["submission"]["content_hash"]}  # fmt: skip
    values.update(over)
    return environ(tmp_path, **values)


def sandboxed_config(tmp_path: Path) -> Path:
    cfg = tmp_path / "sandboxed.toml"
    cfg.write_text("sides_isolated = true\n", encoding="utf-8")
    return cfg


def test_stamp_sets_the_registry_identity(tmp_path):
    out = record_dir(tmp_path, run__integrity="shared-user")
    assert cli(["stamp", "--out", str(out)], None, stamp_env(tmp_path, out)) == 0
    rec = read_record(out)
    assert rec["submission"]["id"] == "1"
    assert (rec["run"]["id"], rec["run"]["trigger"], rec["run"]["idempotency_key"]) == (
        RID, "new", KEY,
    )  # fmt: skip
    assert rec["run"]["integrity"] == "shared-user"
    assert rec["run"]["integrity_note"] == runflow.INTEGRITY_NOTES["windows"]
    assert rec["run"]["integrity_note"].startswith("single shared user")


def test_stamp_claims_no_isolation_until_the_sides_are_isolated(tmp_path):
    out = record_dir(tmp_path, run__integrity="isolated-users", machine__os="linux")
    env = stamp_env(tmp_path, out, PYQ_OS="linux")
    assert cli(["stamp", "--out", str(out)], None, env) == 0
    rec = read_record(out)
    assert rec["run"]["integrity"] == "shared-user"
    assert rec["run"]["integrity_note"] == runflow.INTEGRITY_NOTES["linux"]
    assert rec["run"]["integrity_note"].startswith("the sides ran in systemd units")

    out = record_dir(tmp_path, "out2", run__integrity="isolated-users", machine__os="linux")
    env = stamp_env(tmp_path, out, PYQ_OS="linux")
    cfg = sandboxed_config(tmp_path)
    assert cli(["stamp", "--out", str(out), "--config", str(cfg)], None, env) == 0
    rec = read_record(out)
    assert rec["run"]["integrity"] == "isolated-users" and "integrity_note" not in rec["run"]


@pytest.mark.parametrize(
    "over",
    [
        {"PYQ_OS": "linux"},  # the record says windows
        {"PYQ_CONTENT_HASH": "sha256:" + "0" * 64},  # not what the trusted step resolved
        {"PYQ_RUN_ID": "a.meta"},  # not a safe path component
    ],
)
def test_stamp_refuses_mismatches(tmp_path, over):
    out = record_dir(tmp_path, run__integrity="shared-user")
    before = (out / "record.json").read_bytes()
    assert cli(["stamp", "--out", str(out)], None, stamp_env(tmp_path, out, **over)) != 0
    assert (out / "record.json").read_bytes() == before


def test_stamp_refuses_an_integrity_the_os_cannot_have(tmp_path):
    out = record_dir(tmp_path, run__integrity="isolated-users")  # a windows run cannot be
    assert cli(["stamp", "--out", str(out)], None, stamp_env(tmp_path, out)) == 1
    out = record_dir(tmp_path, "out2", run__integrity="local")
    assert cli(["stamp", "--out", str(out)], None, stamp_env(tmp_path, out)) == 1
    out = record_dir(tmp_path, "out3", run__integrity="shared-user", machine__os="linux")
    assert cli(["stamp", "--out", str(out)], None, stamp_env(tmp_path, out, PYQ_OS="linux")) == 1


# ------------------------------------------------------------------ commit


def stamped(tmp_path: Path, name="art", os_name="windows", rid=RID, key=KEY, trigger="new",
            asked=("windows",)):  # fmt: skip
    integrity = "isolated-users" if os_name == "linux" else "shared-user"
    out = record_dir(tmp_path, name, asked, run__integrity=integrity, machine__os=os_name)
    env = stamp_env(tmp_path, out, PYQ_OS=os_name, PYQ_RUN_ID=rid, PYQ_KEY=key, PYQ_TRIGGER=trigger)
    assert cli(["stamp", "--out", str(out)], None, env) == 0
    return out


def snapshot(repo: Path, art: Path, sid: str = "1") -> None:
    """The snapshot an accepted issue would have, for the record's submission."""
    sub = read_record(art)["submission"]
    snap = {
        **sub["normalized"],
        "id": sid,
        "author": "alice",
        "issue": int(sid),
        "created_at": "2026-12-01T00:00:00+00:00",
        "content_hash": sub["content_hash"],
    }
    path = repo / "submissions" / f"{sid}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(snap), encoding="utf-8")


def commit_env(tmp_path, art, rid=RID, os_name="windows", request="", key=KEY, **over):
    values = {"PYQ_SUBMISSION_ID": "1", "PYQ_RUN_ID": rid, "PYQ_REQUEST": request,
              "PYQ_OS": os_name, "PYQ_TRIGGER": "new", "PYQ_KEY": key,
              "PYQ_CONTENT_HASH": read_record(art)["submission"]["content_hash"]}  # fmt: skip
    values.update(over)
    return environ(tmp_path, **values)


def status_issue(gh: FakeGitHub) -> None:
    bot_comment(gh, 1, comments.MARKER + "\n" + comments.RESULTS_OPEN + "\nAccepted\n"
                + comments.RESULTS_CLOSE)  # fmt: skip


def test_commit_places_files_then_apply_updates_the_issue(tmp_path):
    repo = tmp_path / "repo"
    art = stamped(tmp_path)
    snapshot(repo, art)
    res = tmp_path / "commit.json"
    gh = fake(make_issue(1, labels=("pyq:submission", "pyq:running")))
    status_issue(gh)
    dispatched(gh, 1, os="windows")
    env = commit_env(tmp_path, art)
    args = ["commit", "--repo", str(repo), "--artifact", str(art), "--result", str(res)]
    assert cli(args, gh, env) == 0
    assert (repo / "records" / "1" / "1" / f"{RID}.json").is_file()
    assert gh.writes == []

    gh.calls.clear()
    assert cli(["commit-apply", "--repo", str(repo), "--result", str(res)], gh, env) == 0
    assert gh.calls.index("get_issue") < gh.calls.index("list_comments")  # labels first
    text = gh.find_bot_comment(1, comments.MARKER)["body"]
    assert "Accepted" not in text and "**Windows**" in text and f"run {RID} (new)" in text
    assert "differ by at most" in text and "3 of 3" in text  # the engine's report
    assert f"{SITE}/s/1/" in text and "{site_url}" not in text
    assert gh.labels[1] == {"pyq:submission", "pyq:done"}
    assert gh.dispatched == [("scheduler.yml", "main", {}), ("site.yml", "main", {})]


def test_commit_apply_waits_for_every_os_of_the_dispatch(tmp_path):
    repo = tmp_path / "repo"
    gh = fake(make_issue(1, labels=("pyq:submission", "pyq:running")))
    status_issue(gh)
    other_key, other_rid = "cd" * 32, "20261216T110000-linux-cdcdcd"
    dispatched(gh, 1, os="windows")
    dispatched(gh, 1, os="linux", key=other_key)
    res = tmp_path / "c1.json"
    args = ["--repo", str(repo), "--result", str(res)]
    art = stamped(tmp_path)
    snapshot(repo, art)
    env = commit_env(tmp_path, art)
    assert cli(["commit", *args, "--artifact", str(art)], gh, env) == 0
    assert cli(["commit-apply", *args], gh, env) == 0
    assert gh.labels[1] == {"pyq:submission", "pyq:running"}  # linux is still out

    art2 = stamped(tmp_path, "art2", os_name="linux", rid=other_rid, key=other_key)
    env2 = commit_env(tmp_path, art2, rid=other_rid, os_name="linux", key=other_key)
    res2 = tmp_path / "c2.json"
    args2 = ["--repo", str(repo), "--result", str(res2)]
    assert cli(["commit", *args2, "--artifact", str(art2)], gh, env2) == 0
    assert cli(["commit-apply", *args2], gh, env2) == 0
    text = gh.find_bot_comment(1, comments.MARKER)["body"]
    assert "**Windows**" in text and "**Linux**" in text and RID in text and other_rid in text
    assert gh.labels[1] == {"pyq:submission", "pyq:done"}


def test_a_system_that_had_no_free_slot_still_runs(tmp_path):
    """Seen on issue 7: it asked for two systems, one slot was free, and the first system's
    record made the issue done, so the second never ran."""
    repo = tmp_path / "repo"
    asked = ("windows", "linux")
    art = stamped(tmp_path, asked=asked)
    snapshot(repo, art)
    gh = fake(make_issue(1, labels=("pyq:submission", "pyq:running")))
    status_issue(gh)
    dispatched(gh, 1, os="windows")  # and not linux
    args = ["--repo", str(repo), "--result", str(tmp_path / "c1.json")]
    env = commit_env(tmp_path, art)
    assert cli(["commit", *args, "--artifact", str(art)], gh, env) == 0
    assert cli(["commit-apply", *args], gh, env) == 0
    assert gh.labels[1] == {"pyq:submission", "pyq:queued"}
    # finalize says the same if commit-apply never got to it
    gh.labels[1] = {"pyq:submission", "pyq:running"}
    env = finalize_env(tmp_path, PYQ_RESULT_COMMIT="failure")
    assert cli(["finalize", "--repo", str(repo)], gh, env) == 0
    assert gh.labels[1] == {"pyq:submission", "pyq:queued"}

    gh.dispatched.clear()
    assert cli(["schedule", "--repo", str(repo)], gh, environ(tmp_path)) == 0
    ((_, _, run),) = gh.dispatched
    assert (run["os"], run["trigger"]) == ("linux", "new")
    rid = run["run_id"]
    art2 = stamped(tmp_path, "art2", os_name="linux", rid=rid, key=run["key"], asked=asked)
    record = read_record(art2)
    record["run"]["finished"] = NOW.isoformat()  # it was dispatched at NOW
    (art2 / "record.json").write_text(json.dumps(record), encoding="utf-8")
    env2 = commit_env(tmp_path, art2, rid=rid, os_name="linux", key=run["key"])
    args2 = ["--repo", str(repo), "--result", str(tmp_path / "c2.json")]
    assert cli(["commit", *args2, "--artifact", str(art2)], gh, env2) == 0
    assert cli(["commit-apply", *args2], gh, env2) == 0
    assert gh.labels[1] == {"pyq:submission", "pyq:done"}


def commit_refused(tmp_path, art, env, repo=None) -> None:
    repo = repo or tmp_path / "repo"
    res = tmp_path / "commit.json"
    args = ["commit", "--repo", str(repo), "--artifact", str(art), "--result", str(res)]
    assert cli(args, fake(), env) == 1
    assert not (repo / "records").exists() and not (repo / "pending").exists()


@pytest.mark.parametrize(
    "over",
    [
        {"PYQ_TRIGGER": "rotation"},
        {"PYQ_KEY": "cd" * 32},
        {"PYQ_CONTENT_HASH": "sha256:" + "0" * 64},
    ],
)
def test_commit_rechecks_the_dispatch(tmp_path, over):
    art = stamped(tmp_path)
    snapshot(tmp_path / "repo", art)
    commit_refused(tmp_path, art, commit_env(tmp_path, art, **over))


def test_commit_rechecks_os_and_integrity(tmp_path):
    art = stamped(tmp_path)
    snapshot(tmp_path / "repo", art)
    commit_refused(tmp_path, art, commit_env(tmp_path, art, PYQ_OS="macos"))
    rec = read_record(art)
    rec["run"]["integrity"] = "isolated-users"  # changed after the stamp
    (art / "record.json").write_text(json.dumps(rec), encoding="utf-8")
    commit_refused(tmp_path, art, commit_env(tmp_path, art))


def test_commit_needs_the_snapshot_it_ran(tmp_path):
    art = stamped(tmp_path)
    commit_refused(tmp_path, art, commit_env(tmp_path, art))  # no snapshot at all
    other = record_dir(tmp_path, "other")
    shutil.copytree(FIX / "records" / "fixest", other, dirs_exist_ok=True)
    snapshot(tmp_path / "repo", other)  # a different submission under the same id
    commit_refused(tmp_path, art, commit_env(tmp_path, art))


@pytest.mark.parametrize("finished", ["2026-12-16T10:30:00Z", "2026-12-16T12:30:00Z"])
def test_commit_checks_the_run_finished_between_dispatch_and_now(tmp_path, finished):
    art = stamped(tmp_path)
    rec = read_record(art)
    rec["run"]["finished"] = finished
    (art / "record.json").write_text(json.dumps(rec), encoding="utf-8")
    snapshot(tmp_path / "repo", art)
    commit_refused(tmp_path, art, commit_env(tmp_path, art))


def git_ref_record(tmp_path: Path, pinned: str, name: str) -> Path:
    from pyquivalent.submission import parse_submission

    art = stamped(tmp_path, name)
    rec = read_record(art)
    norm = rec["submission"]["normalized"]
    side = "b" if norm["b"]["language"] == "python" else "a"
    norm[side]["packages"] = [*norm[side]["packages"], pinned]
    rec["submission"]["content_hash"] = parse_submission(norm).content_hash()
    (art / "record.json").write_text(json.dumps(rec), encoding="utf-8")
    return art


def test_commit_accepts_git_refs_pinned_by_the_resolve_step(tmp_path):
    sha = "0123456789abcdef0123456789abcdef01234567"
    art = git_ref_record(tmp_path, f"pkg @ https://codeload.github.com/o/pkg/tar.gz/{sha}", "a1")
    repo = tmp_path / "repo"
    snapshot(repo, art)
    snap = json.loads((repo / "submissions" / "1.json").read_text(encoding="utf-8"))
    side = "b" if snap["b"]["language"] == "python" else "a"
    snap[side]["packages"][-1] = "pkg @ git+https://github.com/o/pkg@main"  # as submitted
    (repo / "submissions" / "1.json").write_text(json.dumps(snap), encoding="utf-8")
    res = tmp_path / "commit.json"
    args = ["commit", "--repo", str(repo), "--artifact", str(art), "--result", str(res)]
    assert cli(args, fake(), commit_env(tmp_path, art)) == 0

    # a record that pinned another repository than the snapshot names is refused
    evil = git_ref_record(tmp_path, f"pkg @ https://codeload.github.com/o/evil/tar.gz/{sha}", "a2")
    repo2 = tmp_path / "repo2"
    (repo2 / "submissions").mkdir(parents=True)
    shutil.copy(repo / "submissions" / "1.json", repo2 / "submissions" / "1.json")
    commit_refused(tmp_path, evil, commit_env(tmp_path, evil), repo=repo2)


def test_commit_refuses_a_bad_artifact(tmp_path, capsys):
    repo = tmp_path / "repo"
    art = stamped(tmp_path)
    snapshot(repo, art)
    env = commit_env(tmp_path, art)
    (art / "record.json").write_text('{"record_version": NaN}', encoding="utf-8")
    res = tmp_path / "commit.json"
    args = ["commit", "--repo", str(repo), "--artifact", str(art), "--result", str(res)]
    assert cli(args, fake(), env) == 1
    assert not (repo / "records").exists()
    assert "NaN" in capsys.readouterr().out


def test_commit_apply_for_noise_touches_no_issue(tmp_path):
    res = tmp_path / "noise.json"
    res.write_text(json.dumps({"submission_id": "noise", "run_id": RID, "os": "linux",
                               "published": True, "comment": "x", "paths": [],
                               "problems": []}), encoding="utf-8")  # fmt: skip
    gh = fake()
    assert cli(["commit-apply", "--repo", str(tmp_path), "--result", str(res)], gh,
               environ(tmp_path)) == 0  # fmt: skip
    assert gh.writes == ["dispatch_workflow"] and gh.dispatched == [("site.yml", "main", {})]


# ------------------------------------------------------------------ finalize


def finalize_env(tmp_path, **over):
    values = {"PYQ_SUBMISSION_ID": "1", "PYQ_RUN_ID": RID, "PYQ_TRIGGER": "new",
              "PYQ_OS": "windows", "PYQ_KEY": KEY, "PYQ_REQUEST": ""}  # fmt: skip
    values.update(over)
    return environ(tmp_path, **values)


def running_issue(attempts=0, capped_days=0) -> FakeGitHub:
    gh = fake(make_issue(1, labels=("pyq:submission", "pyq:running")))
    for d in range(capped_days, 0, -1):
        bot_comment(gh, 1, schedule.CAP_MARKER, NOW - timedelta(days=d))
    dispatched(gh, 1, os="windows")  # run RID
    for _ in range(attempts):
        bot_comment(gh, 1, schedule.FINALIZE_ATTEMPT_MARKER, NOW - timedelta(minutes=40))
    return gh


def test_finalize_requeues_a_failed_run_at_once(tmp_path):
    gh = running_issue()
    env = finalize_env(tmp_path, PYQ_RESULT_RUNNER="failure", PYQ_RESULT_COMPARE="skipped",
                       PYQ_RESULT_COMMIT="skipped")  # fmt: skip
    assert cli(["finalize", "--repo", str(tmp_path)], gh, env) == 0
    assert gh.labels[1] == {"pyq:submission", "pyq:queued"}
    last = gh.comments[1][-1]["body"]
    assert schedule.FINALIZE_ATTEMPT_MARKER in last and schedule.ATTEMPT_MARKER not in last
    assert schedule.final_marker(KEY, RID, "requeued") in last
    assert "did not complete (runner failure)" in last and "infrastructure" not in last
    assert gh.writes.index("add_labels") < gh.writes.index("remove_label")  # never unlabelled


def test_finalize_caps_after_three_attempts(tmp_path):
    gh = running_issue(attempts=3)
    env = finalize_env(tmp_path, PYQ_RESULT_COMMIT="cancelled")
    assert cli(["finalize", "--repo", str(tmp_path)], gh, env) == 0
    assert gh.labels[1] == {"pyq:submission", "pyq:retrying"}
    last = gh.comments[1][-1]["body"]
    assert schedule.CAPPED_COMMENT in last and schedule.CAP_MARKER in last
    assert schedule.final_marker(KEY, RID, "capped") in last
    assert "did not complete (commit cancelled)" in last


def test_finalize_gives_up_after_seven_capped_days(tmp_path):
    gh = running_issue(attempts=3, capped_days=6)
    assert cli(["finalize", "--repo", str(tmp_path)], gh, finalize_env(tmp_path)) == 0
    assert gh.labels[1] == {"pyq:submission", "pyq:retrying"}
    last = gh.comments[1][-1]["body"]
    assert schedule.GAVE_UP_MARKER in last and schedule.CAP_MARKER in last and "7 days" in last
    assert schedule.final_marker(KEY, RID, "gave-up") in last


def test_finalize_leaves_other_states_and_noise_alone(tmp_path):
    gh = fake(make_issue(1, labels=("pyq:submission", "pyq:queued")))
    assert cli(["finalize", "--repo", str(tmp_path)], gh, finalize_env(tmp_path)) == 0
    assert gh.writes == []
    env = finalize_env(tmp_path, PYQ_SUBMISSION_ID="noise", PYQ_OS="linux")
    assert cli(["finalize", "--repo", str(tmp_path)], gh, env) == 0
    assert gh.writes == []


# ------------------------------------------------------------------ noise


def noise_record(repo: Path, i: int, apart: bool, when: datetime) -> None:
    rec = json.loads((FIX / "records" / "ols" / "record.json").read_text(encoding="utf-8"))
    rid = f"{when:%Y%m%dT%H%M%S}-linux-00000{i}"
    rec["submission"]["id"] = "noise"
    rec["run"].update(id=rid, trigger="noise", finished=when.isoformat(),
                      idempotency_key=f"{i:064x}")  # fmt: skip
    rec["machine"]["os"] = "linux"
    b = 6.4 if apart else 6.15
    rec["sizes"][0]["speed"]["a"]["per_call_ns"] = [6.0e6, 6.1e6, 6.2e6]  # 6.1 ± 0.1 ms
    rec["sizes"][0]["speed"]["b"]["per_call_ns"] = [(b - 0.1) * 1e6, b * 1e6, (b + 0.1) * 1e6]
    path = repo / "records" / "no" / "noise" / f"{rid}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rec), encoding="utf-8")


@pytest.mark.parametrize(("bad", "opens"), [(1, False), (2, True)])
def test_noise_report_opens_one_health_issue(tmp_path, bad, opens):
    repo = tmp_path / "repo"
    for i in range(5):
        # i=0 is older than the window
        noise_record(repo, i, i == 0 or i <= bad, NOW - timedelta(days=7 * (5 - i)))
    gh = fake()
    assert cli(["noise-report", "--repo", str(repo)], gh, environ(tmp_path)) == 0
    health = [i for i in gh.issues.values() if "pyq:health" in gh.labels[i["number"]]]
    assert len(health) == (1 if opens else 0)
    if opens:
        assert "In 2 of the last 4 A-vs-A noise runs" in health[0]["body"]
    assert cli(["noise-report", "--repo", str(repo)], gh, environ(tmp_path)) == 0
    assert len([i for i in gh.issues.values() if "pyq:health" in gh.labels[i["number"]]]) == len(
        health
    )


def test_noise_report_counts_infra_retries(tmp_path):
    gh = fake(make_issue(1))
    for k in range(21):
        bot_comment(gh, 1, schedule.ATTEMPT_MARKER, NOW - timedelta(days=1, minutes=k))
    bot_comment(gh, 1, schedule.ATTEMPT_MARKER, NOW - timedelta(days=9))
    assert cli(["noise-report", "--repo", str(tmp_path)], gh, environ(tmp_path)) == 0
    health = [i for i in gh.issues.values() if "pyq:health" in gh.labels[i["number"]]]
    assert len(health) == 1 and "21" in health[0]["body"]


def test_noise_report_dispatches_the_weekly_run_once(tmp_path):
    repo = tmp_path / "repo"
    (repo / "noise").mkdir(parents=True)
    shutil.copy(REGISTRY / "noise" / "avsa.toml", repo / "noise" / "avsa.toml")
    gh = fake()
    assert cli(["noise-report", "--repo", str(repo), "--dispatch"], gh, environ(tmp_path)) == 0
    ((wf, ref, inputs),) = gh.dispatched
    sub = load_submission(repo / "noise" / "avsa.toml")
    key = schedule.idempotency_key(
        sub.content_hash(), "noise", "2026-12-16", "linux", None, "noise"
    )
    assert (wf, ref) == ("run.yml", "main")
    assert inputs == {"submission_id": "noise", "run_id": f"20261216T120000-linux-{key[:6]}",
                      "trigger": "noise", "os": "linux", "request": "", "key": key}  # fmt: skip


# ------------------------------------------------------------------ fix round 2


def test_finalize_after_the_push_waits_for_the_other_runs(tmp_path):
    repo = tmp_path / "repo"
    art = stamped(tmp_path)
    snapshot(repo, art)
    res = tmp_path / "commit.json"
    args = ["commit", "--repo", str(repo), "--artifact", str(art), "--result", str(res)]
    assert cli(args, fake(), commit_env(tmp_path, art)) == 0  # pushed; commit-apply failed
    gh = running_issue()
    dispatched(gh, 1, os="linux", key="cd" * 32)
    assert cli(["finalize", "--repo", str(repo)], gh, finalize_env(tmp_path)) == 0
    assert gh.writes == [] and gh.labels[1] == {"pyq:submission", "pyq:running"}


def test_a_late_finalize_from_an_earlier_dispatch_does_nothing(tmp_path):
    gh = fake(make_issue(1, labels=("pyq:submission", "pyq:running")))
    old_key = "ef" * 32
    old = dispatched(gh, 1, NOW - timedelta(days=1), os="windows", key=old_key)
    dispatched(gh, 1, os="windows")
    old_rid = schedule.posted([{"body": old}])[0].run
    env = finalize_env(tmp_path, PYQ_KEY=old_key, PYQ_RUN_ID=old_rid)
    assert cli(["finalize", "--repo", str(tmp_path)], gh, env) == 0
    assert gh.writes == [] and gh.labels[1] == {"pyq:submission", "pyq:running"}
    # the same finalize for the latest dispatch does requeue
    assert cli(["finalize", "--repo", str(tmp_path)], gh, finalize_env(tmp_path)) == 0
    assert gh.labels[1] == {"pyq:submission", "pyq:queued"}


def test_in_flight_runs_count_whatever_the_label(tmp_path):
    """The bypass: a Linux run fails fast and finalize requeues the issue, another issue is
    capped, a new issue is accepted. Their runs are still in flight (recent markers, no
    record), so the author's cap holds and no key is dispatched twice."""
    # different content (sizes), so its own content hash and its own key
    third = make_issue(3, text=body().replace("- [x] 100,000", "- [ ] 100,000"))
    gh = fake(make_issue(1), third)
    repo = accept(tmp_path, gh, 1)
    accept(tmp_path, gh, 3)
    gh.add_issue(make_issue(2, labels=("pyq:submission", "pyq:retrying")))
    snap = json.loads((repo / "submissions" / "1.json").read_text(encoding="utf-8"))
    k1 = schedule.idempotency_key(snap["content_hash"], "new", "2026-12-16", "linux", None, "1")
    dispatched(gh, 1, NOW - timedelta(minutes=20), os="linux", key=k1)
    bot_comment(gh, 1, schedule.ATTEMPT_MARKER, NOW - timedelta(minutes=19))  # no terminal marker
    dispatched(gh, 2, NOW - timedelta(minutes=40), os="linux", key="cd" * 32)
    bot_comment(gh, 2, schedule.CAPPED_COMMENT + "\n" + schedule.CAP_MARKER, NOW)
    gh.dispatched.clear()
    cfg = tmp_path / "config.toml"
    cfg.write_text("max_running_per_author = 2\n", encoding="utf-8")
    run = ["schedule", "--repo", str(repo), "--config", str(cfg)]
    assert cli(run, gh, environ(tmp_path)) == 0
    assert gh.dispatched == []  # alice has 2 runs in flight (issues 1 and 2)
    cfg.write_text("max_running_per_author = 3\n", encoding="utf-8")
    assert cli(run, gh, environ(tmp_path)) == 0
    assert [d[2]["submission_id"] for d in gh.dispatched] == ["3"]  # never key k1 again
    cfg.write_text("max_concurrent_jobs = 3\nmax_running_per_author = 9\n", encoding="utf-8")
    gh.dispatched.clear()
    assert cli(run, gh, environ(tmp_path)) == 0
    assert gh.dispatched == []  # issue 3's new marker makes three jobs in flight


def test_old_markers_are_no_longer_in_flight(tmp_path):
    from pyq_registry import config

    gh = fake(make_issue(1))
    repo = accept(tmp_path, gh, 1)
    snap = json.loads((repo / "submissions" / "1.json").read_text(encoding="utf-8"))
    k1 = schedule.idempotency_key(snap["content_hash"], "new", "2026-12-16", "linux", None, "1")
    window = runflow.in_flight_window(config.load())
    dispatched(gh, 1, NOW - window + timedelta(minutes=1), os="linux", key=k1)
    gh.dispatched.clear()
    assert cli(["schedule", "--repo", str(repo)], gh, environ(tmp_path)) == 0
    assert gh.dispatched == []  # still inside the window: in flight
    gh2 = fake(make_issue(1, labels=("pyq:submission", "pyq:queued")))
    dispatched(gh2, 1, NOW - window - timedelta(minutes=1), os="linux", key=k1)
    gh2.dispatched.clear()
    assert cli(["schedule", "--repo", str(repo)], gh2, environ(tmp_path)) == 0
    assert [d[2]["key"] for d in gh2.dispatched] == [k1]  # the window has passed


def test_commit_refuses_a_changed_pinned_commit(tmp_path, capsys):
    sha1, sha2 = "1" * 40, "2" * 40
    art = git_ref_record(tmp_path, f"pkg @ https://codeload.github.com/o/pkg/tar.gz/{sha2}", "p")
    repo = tmp_path / "repo"
    snapshot(repo, art)
    snap = json.loads((repo / "submissions" / "1.json").read_text(encoding="utf-8"))
    side = "b" if snap["b"]["language"] == "python" else "a"
    snap[side]["packages"][-1] = f"pkg @ git+https://github.com/o/pkg@{sha1}"
    (repo / "submissions" / "1.json").write_text(json.dumps(snap), encoding="utf-8")
    capsys.readouterr()
    commit_refused(tmp_path, art, commit_env(tmp_path, art))
    assert "pins" in capsys.readouterr().out


# ------------------------------------------------------------------ regressions


def history_record(repo: Path, sid: str, rid: str, key: str, *, os_name="linux",
                   finished=NOW, trigger="new") -> None:  # fmt: skip
    """The fields ``state.load_history`` reads, at the record's path."""
    rec = {"submission": {"id": sid}, "machine": {"os": os_name}, "sizes": [],
           "run": {"id": rid, "finished": finished.isoformat(), "trigger": trigger,
                   "idempotency_key": key}}  # fmt: skip
    path = repo / "records" / sid[:2] / sid / f"{rid}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rec), encoding="utf-8")


def test_identical_issues_are_finalized_apart(tmp_path):
    """Finding 1: two identical issues dispatched in one cycle get their own keys, so issue
    1's record does not mark issue 2 done, and issue 2's failure is requeued, not lost."""
    gh = fake(make_issue(1), make_issue(2))  # the same body: the same content hash
    repo = accept(tmp_path, gh, 1)
    accept(tmp_path, gh, 2)
    gh.dispatched.clear()
    assert cli(["schedule", "--repo", str(repo)], gh, environ(tmp_path)) == 0
    runs = {d[2]["submission_id"]: d[2] for d in gh.dispatched}
    assert sorted(runs) == ["1", "2"] and runs["1"]["key"] != runs["2"]["key"]
    history_record(repo, "1", runs["1"]["run_id"], runs["1"]["key"])  # issue 1's run lands
    env = finalize_env(tmp_path, PYQ_SUBMISSION_ID="2", PYQ_RUN_ID=runs["2"]["run_id"],
                       PYQ_KEY=runs["2"]["key"], PYQ_OS="linux",
                       PYQ_RESULT_RUNNER="failure")  # fmt: skip
    assert cli(["finalize", "--repo", str(repo)], gh, env) == 0
    assert gh.labels[2] == {"pyq:submission", "pyq:queued"}  # requeued, not marked done
    assert (
        schedule.final_marker(runs["2"]["key"], runs["2"]["run_id"], "requeued")
        in (gh.comments[2][-1]["body"])
    )


def test_a_second_record_of_a_key_is_refused_and_finalize_closes_the_issue(tmp_path):
    """Finding 2: a run that outlived the in-flight window was dispatched again under the
    same key; the second record is refused whatever its run id, and the failed commit's
    finalize marks the issue done because every key of the group is committed."""
    repo = tmp_path / "repo"
    art = stamped(tmp_path)
    snapshot(repo, art)
    args = ["commit", "--repo", str(repo), "--artifact", str(art),
            "--result", str(tmp_path / "c1.json")]  # fmt: skip
    assert cli(args, fake(), commit_env(tmp_path, art)) == 0
    rid2 = "20261216T111500-windows-ababab"  # the same key, dispatched again at 11:15
    art2 = stamped(tmp_path, "art2", rid=rid2)
    res = tmp_path / "c2.json"
    args2 = ["commit", "--repo", str(repo), "--artifact", str(art2), "--result", str(res)]
    assert cli(args2, fake(), commit_env(tmp_path, art2, rid=rid2)) == 1
    assert any("already committed" in p for p in json.loads(res.read_text("utf-8"))["problems"])
    assert not list((repo / "records").rglob(f"{rid2}*"))
    gh = running_issue()
    dispatched(gh, 1, NOW - timedelta(minutes=45), os="windows")  # the second dispatch (rid2)
    env = finalize_env(tmp_path, PYQ_RUN_ID=rid2, PYQ_RESULT_COMMIT="failure")
    assert cli(["finalize", "--repo", str(repo)], gh, env) == 0
    assert gh.labels[1] == {"pyq:submission", "pyq:done"}


def test_a_requeued_run_is_dispatched_again_in_the_next_cycle(tmp_path):
    """Finding 2: finalize's terminal marker takes the run out of flight at once, so the
    scheduler need not wait for the in-flight window to dispatch it again."""
    gh = fake(make_issue(1))
    repo = accept(tmp_path, gh, 1)
    gh.dispatched.clear()
    gh.clock = NOW - timedelta(minutes=30)
    assert cli(["schedule", "--repo", str(repo)], gh, environ(tmp_path), now=gh.clock) == 0
    ((_, _, first),) = gh.dispatched
    env = finalize_env(tmp_path, PYQ_RUN_ID=first["run_id"], PYQ_KEY=first["key"], PYQ_OS="linux",
                       PYQ_RESULT_RUNNER="cancelled")  # fmt: skip
    gh.clock = NOW - timedelta(minutes=20)
    assert cli(["finalize", "--repo", str(repo)], gh, env) == 0
    assert "did not complete (runner cancelled)" in gh.comments[1][-1]["body"]
    gh.dispatched.clear()
    gh.clock = NOW
    assert cli(["schedule", "--repo", str(repo)], gh, environ(tmp_path)) == 0
    assert [d[2]["key"] for d in gh.dispatched] == [first["key"]]  # same day, same key, at once
    assert gh.dispatched[0][2]["run_id"] != first["run_id"]


def test_dispatches_edit_one_marker_comment(tmp_path):
    """M5: the first dispatch posts the issue's marker comment; later ones (here a rotation)
    edit it, so they notify nobody, and every reader finds them there."""
    gh = fake(make_issue(1))
    repo = accept(tmp_path, gh, 1)
    gh.writes.clear()
    assert cli(["schedule", "--repo", str(repo)], gh, environ(tmp_path)) == 0
    assert gh.writes.count("create_comment") == 1
    (log,) = [c for c in gh.comments[1] if schedule.MARKERS in c["body"]]
    # the run was done 40 days ago; it is unpinned, so a rotation is due
    history_record(repo, "1", "r-old", "k-old", finished=NOW - timedelta(days=40))
    gh.labels[1] = {"pyq:submission", "pyq:done"}
    gh.writes.clear()
    gh.dispatched.clear()
    count = len(gh.comments[1])
    assert cli(["schedule", "--repo", str(repo)], gh, environ(tmp_path)) == 0
    assert [d[2]["trigger"] for d in gh.dispatched] == ["rotation"]
    assert "create_comment" not in gh.writes and gh.writes[0] == "update_comment"
    assert len(gh.comments[1]) == count  # no new comment
    lines = schedule.posted([c for c in gh.comments[1] if c["id"] == log["id"]])
    assert [p.trigger for p in lines] == ["new", "rotation"]
    bots = [c for c in gh.comments[1] if c["user"]["login"] == BOT]
    assert schedule.latest_dispatches({"comments": bots})["linux"].trigger == "rotation"


def test_one_spammed_issue_does_not_stop_reap_or_schedule(tmp_path):
    """An issue with more comments than the client can list is skipped (with a warning),
    and the others are still reaped and dispatched."""
    stuck = NOW - timedelta(hours=8)
    gh = fake(*(make_issue(n, labels=("pyq:submission", "pyq:running"), updated=stuck)
                for n in (5, 6)))  # fmt: skip
    for n in (5, 6):
        dispatched(gh, n, stuck)
    gh.truncated_issues = {5}
    assert cli(["reap", "--repo", str(tmp_path)], gh, environ(tmp_path)) == 0
    assert gh.labels[5] == {"pyq:submission", "pyq:running"}  # skipped
    assert gh.labels[6] == {"pyq:submission", "pyq:queued"}  # reaped
    gh2 = fake(make_issue(1), make_issue(2, labels=("pyq:submission", "pyq:retrying")))
    repo = accept(tmp_path, gh2, 1)
    gh2.dispatched.clear()
    gh2.truncated_issues = {2}
    assert cli(["schedule", "--repo", str(repo)], gh2, environ(tmp_path)) == 0
    assert [d[2]["submission_id"] for d in gh2.dispatched] == ["1"]
    gh2.truncated_issues = {1}  # its marker comment cannot be found: not dispatched
    gh2.dispatched.clear()
    gh2.labels[1] = {"pyq:submission", "pyq:queued"}
    gh2.comments[1] = [c for c in gh2.comments[1] if schedule.MARKERS not in c["body"]]
    assert cli(["schedule", "--repo", str(repo)], gh2, environ(tmp_path), now=NOW
               + timedelta(days=1)) == 0  # fmt: skip
    assert gh2.dispatched == []


def test_commit_apply_names_the_system_and_says_when_a_run_is_held_back():
    md = runflow.results_md(
        "macos", True, "```text\n{site_url}\n```\n\n{site_url}/s/1/\n", SITE + "/"
    )
    # a placeholder inside the report is the report's own text
    assert md == f"**macOS**\n\n```text\n{{site_url}}\n```\n\n{SITE}/s/1/"
    # a run held back is on no page, so there is nothing to link to
    held = runflow.results_md("linux", False, "x\n\nFull record: {site_url}/s/1/\n", SITE)
    assert held.startswith("**Linux**\n\nHeld back: ") and held.endswith("\n\nx")


def test_commit_apply_says_the_rerun_ran(tmp_path):
    """A rerun's published record turns its "Rerun N queued" line into "Rerun N ran"; a
    held-back record, or a record of another request, leaves the line as it is."""
    repo = tmp_path / "repo"
    res = tmp_path / "commit.json"

    def apply(request: str, published: bool) -> str:
        res.write_text(json.dumps({"submission_id": "1", "run_id": RID, "os": "linux",
                                   "trigger": "rerun", "request": request,
                                   "published": published, "comment": "**Results**",
                                   "paths": [], "problems": []}), encoding="utf-8")  # fmt: skip
        assert cli(["commit-apply", "--repo", str(repo), "--result", str(res)], gh,
                   environ(tmp_path)) == 0  # fmt: skip
        return gh.find_bot_comment(1, comments.MARKER)["body"]

    gh = fake(make_issue(1, labels=("pyq:submission", "pyq:running")))
    status_issue(gh)
    st = gh.find_bot_comment(1, comments.MARKER)
    queued = comments.rerun_block(["**Rerun 2 queued** with the latest releases."])
    gh.update_comment(st["id"], comments.with_rerun(st["body"], queued))
    assert "**Rerun 2 queued**" in apply("2", published=False)  # held back: not served
    assert "**Rerun 2 queued**" in apply("1", published=True)  # an older request
    body = apply("2", published=True)
    assert "queued" not in body and "**Rerun 2 ran**; its results are above." in body


def test_noise_report_counts_finalize_requeues_apart(tmp_path):
    """M3: the health check counts the reaper's requeues and finalize's separately."""
    gh = fake(make_issue(1))
    for k in range(21):
        bot_comment(gh, 1, schedule.FINALIZE_ATTEMPT_MARKER, NOW - timedelta(days=1, minutes=k))
    for k in range(5):
        bot_comment(gh, 1, schedule.ATTEMPT_MARKER, NOW - timedelta(days=1, minutes=k))
    assert cli(["noise-report", "--repo", str(tmp_path)], gh, environ(tmp_path)) == 0
    (health,) = [i for i in gh.issues.values() if "pyq:health" in gh.labels[i["number"]]]
    assert "21 runs were requeued by finalize" in health["body"]
    assert "by the reaper" not in health["body"]  # 5 is under the limit


# ------------------------------------------------------------------ residuals


def test_schedule_merges_a_duplicate_marker_comment(tmp_path):
    """A second marker comment (a create retried after a 5xx) is merged into the first one
    and deleted at the next dispatch; finalize meanwhile reads the newest line, not the
    duplicate's stale one."""
    gh = running_issue()  # the first marker comment holds RID (windows, 11:00)
    stale = marker("1", os="windows", key="ef" * 32, at=NOW - timedelta(days=1))
    bot_comment(gh, 1, schedule.with_marker(None, stale), NOW - timedelta(days=1))  # duplicate
    assert cli(["finalize", "--repo", str(tmp_path)], gh, finalize_env(tmp_path)) == 0
    assert gh.labels[1] == {"pyq:submission", "pyq:queued"}  # RID is the latest: requeued
    repo = accept(tmp_path, gh, 1)  # its snapshot; the issue stays queued
    gh.writes.clear()
    assert cli(["schedule", "--repo", str(repo)], gh, environ(tmp_path)) == 0
    logs = [c for c in gh.comments[1] if schedule.MARKERS in c["body"]]
    assert len(logs) == 1 and "delete_comment" in gh.writes
    runs = [p.run for p in schedule.posted(logs)]
    assert schedule.posted([{"body": stale}])[0].run in runs and RID in runs
    assert len(runs) == 3 and runs[-1].startswith("20261216T120000-linux-")


def stopped(*state):
    return ("pyq:submission", *state, "pyq:invalid")


def test_a_stop_holds_against_finalize_the_reaper_and_commit_apply(tmp_path):
    """A maintainer stops a submission by adding pyq:invalid to a running issue; nothing
    requeues it, caps it or marks it done, and the label stays (probe_stop)."""
    gh = running_issue()
    gh.labels[1] = set(stopped("pyq:running"))
    env = finalize_env(tmp_path, PYQ_RESULT_RUNNER="cancelled")
    assert cli(["finalize", "--repo", str(tmp_path)], gh, env) == 0
    assert gh.labels[1] == set(stopped("pyq:running")) and gh.writes == []

    stuck = NOW - timedelta(hours=8)
    gh = fake(make_issue(5, labels=stopped("pyq:running"), updated=stuck))
    dispatched(gh, 5, stuck)
    assert cli(["reap", "--repo", str(tmp_path)], gh, environ(tmp_path)) == 0
    assert gh.labels[5] == set(stopped("pyq:running")) and gh.writes == []

    repo = tmp_path / "repo"
    art = stamped(tmp_path)
    snapshot(repo, art)
    res = tmp_path / "commit.json"
    env = commit_env(tmp_path, art)
    assert cli(["commit", "--repo", str(repo), "--artifact", str(art), "--result", str(res)],
               fake(), env) == 0  # fmt: skip
    gh = fake(make_issue(1, labels=stopped("pyq:running")))
    status_issue(gh)
    dispatched(gh, 1, os="windows")
    assert cli(["commit-apply", "--repo", str(repo), "--result", str(res)], gh, env) == 0
    assert gh.labels[1] == set(stopped("pyq:running"))  # every run has a record: still not done
    assert "add_labels" not in gh.writes and "remove_label" not in gh.writes


def test_a_stopped_queued_issue_is_not_dispatched(tmp_path):
    gh = fake(make_issue(1))
    repo = accept(tmp_path, gh, 1)
    gh.labels[1] = set(stopped("pyq:queued"))
    gh.dispatched.clear()
    gh.writes.clear()
    assert cli(["schedule", "--repo", str(repo)], gh, environ(tmp_path)) == 0
    assert gh.dispatched == [] and gh.writes == []


def test_set_state_never_removes_invalid():
    from pyq_registry.__main__ import _set_state

    gh = fake(make_issue(1, labels=stopped("pyq:running")))
    got = _set_state(gh, 1, set(stopped("pyq:running")), "queued")
    assert got == set(stopped("pyq:queued")) == gh.labels[1]
