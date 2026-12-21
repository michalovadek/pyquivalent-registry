from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fakes import fake, make_issue
from pyq_registry import config, intake, schedule, state
from pyq_registry.state import Rerun, RunSummary, SubmissionInfo

NOW = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
CFG = config.RegistryConfig()
FIX = Path(__file__).parent / "fixtures"


def sub(n, *, os=("linux",), pinned=False, reruns=()):
    return SubmissionInfo(str(n), f"sha256:{n:064x}", tuple(os), pinned, tuple(reruns))


def issue(n, state_label="done", *, updated=None, comments=(), author=""):
    out = {
        "number": n,
        "labels": [{"name": "pyq:submission"}, {"name": f"pyq:{state_label}"}],
        "updated_at": (updated or NOW - timedelta(days=1)).isoformat(),
        "comments": [c if isinstance(c, dict) else {"body": c} for c in comments],
    }
    out["user"] = {"login": author or f"u{n}"}  # every issue has an author (see fail-closed)
    return out


def run(sid, days_ago, *, trigger="rotation", os="linux", outcome="ok", published=True, key=None):
    when = NOW - timedelta(days=days_ago)
    return RunSummary(
        str(sid), f"r-{sid}-{days_ago}-{os}", when, trigger, os, key or f"k-{sid}-{days_ago}-{os}",
        outcome, published,
    )  # fmt: skip


def history(*runs):
    out: dict[str, list[RunSummary]] = {}
    for r in runs:
        out.setdefault(r.submission_id, []).append(r)
    return out


def plan(
    subs, hist=(), issues=(), *, cfg=CFG, running=0, now=NOW, in_flight_rotations=0,
    running_by_author=None, in_flight_keys=None, minutes_today=0.0,
):  # fmt: skip
    return schedule.plan(
        now,
        submissions={s.id: s for s in subs},
        history=history(*hist),
        issues=list(issues),
        cfg=cfg,
        running=running,
        in_flight_rotations=in_flight_rotations,
        running_by_author=running_by_author,
        in_flight_keys=in_flight_keys,
        minutes_today=minutes_today,
    )


def ids(ds):
    return [(d.submission_id, d.trigger, d.os) for d in ds]


def dmark(key, *, trigger="new", os="linux", request=None, date="2026-12-16", at=None, sid="1"):
    """A dispatch marker line as the scheduler appends it (dispatched at ``at``)."""
    at = at or datetime.fromisoformat(f"{date}T10:00:00+00:00")
    d = schedule.Dispatch(sid, trigger, os, request, key, date)
    return schedule.dispatch_marker(d, schedule.run_id(at, os, key))


def markers(*lines, at=None):
    """The issue's marker comment holding ``lines``."""
    body = None
    for line in lines:
        body = schedule.with_marker(body, line)
    out = {"body": body}
    if at is not None:
        out["created_at"] = at.isoformat()
    return out


def test_new_first_then_rotation():
    subs = [sub(1), sub(2), sub(3)]
    hist = [run(1, 90), run(3, 40)]  # 1 and 3 are due; 2 is new
    issues = [issue(2, "queued"), issue(1), issue(3)]
    out = plan(subs, hist, issues)
    assert ids(out) == [
        ("2", "new", "linux"),
        ("1", "rotation", "linux"),
        ("3", "rotation", "linux"),
    ]


def test_rerun_requests_come_before_rotation():
    s = sub(5, reruns=[Rerun("1", "sha256:a"), Rerun("2", "sha256:b")])
    out = plan([s, sub(1)], [run(5, 3), run(1, 90)], [issue(5, "queued"), issue(1)])
    assert [(d.submission_id, d.trigger, d.request) for d in out] == [
        ("5", "rerun", "1"),
        ("1", "rotation", None),
    ]
    assert schedule.idempotency_key("sha256:a", "rerun", "2026-12-16", "linux", "1", "5") == (
        out[0].idempotency_key
    )


def test_rotation_budget_and_period():
    subs = [sub(n) for n in range(1, 8)]
    hist = [run(n, 100 - n) for n in range(1, 6)]  # 1..5 are older than 30 days
    hist += [run(6, 29), run(7, 5)]  # not due
    issues = [issue(n) for n in range(1, 8)]
    cfg = replace(CFG, rotation_daily_budget=3)
    out = plan(subs, hist, issues, cfg=cfg)
    assert [d.submission_id for d in out] == ["1", "2", "3"]  # oldest first, up to the budget
    # two rotations already finished today leave a budget of one
    today = [run(6, 0, trigger="rotation", os="windows"), run(7, 0, trigger="rotation")]
    out = plan(subs, hist + today, issues, cfg=cfg)
    assert [d.submission_id for d in out] == ["1"]


def test_rotation_is_per_os():
    s = sub(1, os=("linux", "windows"))
    out = plan([s], [run(1, 90, os="linux"), run(1, 2, os="windows")], [issue(1)])
    assert ids(out) == [("1", "rotation", "linux")]


def test_pinned_not_rotated():
    out = plan([sub(1, pinned=True), sub(2)], [run(1, 400), run(2, 400)], [issue(1), issue(2)])
    assert [d.submission_id for d in out] == ["2"]


def test_idempotent():
    s = sub(1, reruns=[Rerun("1", "sha256:a")])
    key = schedule.idempotency_key("sha256:a", "rerun", "2026-12-16", "linux", "1", "1")
    base = [run(1, 3)]
    issues = [issue(1, "queued")]
    assert ids(plan([s], base, issues)) == [("1", "rerun", "linux")]
    # a record (even a pending one) with the same key means: never dispatch it again
    clash = replace(run(1, 0, trigger="rerun"), idempotency_key=key)
    assert plan([s], base + [clash], issues) == []
    assert plan([s], base + [replace(clash, published=False)], issues) == []
    # the next UTC day the key differs
    assert len(plan([s], base + [clash], issues, now=NOW + timedelta(days=1))) == 1


def test_key_is_sha256_of_parts():
    import hashlib

    want = hashlib.sha256(b"h|new|2026-12-16|linux||7").hexdigest()
    assert schedule.idempotency_key("h", "new", "2026-12-16", "linux", None, "7") == want


def test_catch_up_after_gap():
    # the scheduler was idle for 3 days: everything that came due meanwhile goes out, up to
    # the budget, oldest first
    subs = [sub(n) for n in range(1, 9)]
    hist = [run(n, 27 + n) for n in range(1, 9)]  # 28..35 days old: none due today
    issues = [issue(n) for n in range(1, 9)]
    cfg = replace(CFG, rotation_daily_budget=5)
    later = NOW + timedelta(days=3)
    out = plan(subs, hist, issues, cfg=cfg, now=later)
    assert [d.submission_id for d in out] == ["8", "7", "6", "5", "4"]
    assert all(d.trigger == "rotation" for d in out)


def test_daily_minutes_stop_dispatching():
    subs = [sub(n) for n in range(1, 6)]
    issues = [issue(n, "queued") for n in range(1, 6)]
    assert plan(subs, [], issues, minutes_today=600) == []
    assert plan(subs, [], issues, minutes_today=1e6) == []


def test_daily_minutes_cap_the_number_of_dispatches():
    subs = [sub(n) for n in range(1, 6)]
    issues = [issue(n, "queued") for n in range(1, 6)]
    # each dispatch may take a whole job: 60 minutes left is room for one
    assert len(plan(subs, [], issues, minutes_today=540)) == 1
    assert len(plan(subs, [], issues, minutes_today=0)) == 5


def test_minutes_used_counts_running_jobs_at_their_timeout():
    def r(created, started, updated, status="completed"):
        return {"created_at": created, "run_started_at": started, "updated_at": updated,
                "status": status}  # fmt: skip

    runs = [
        r("2026-12-16T01:00:00Z", "2026-12-16T01:00:30Z", "2026-12-16T01:20:30Z"),  # 20 min
        r("2026-12-16T02:00:00Z", "2026-12-16T02:00:00Z", "2026-12-16T02:05:00Z"),  # 5 min
        r("2026-12-16T11:50:00Z", "2026-12-16T11:50:00Z", "2026-12-16T11:55:00Z", "in_progress"),
        r("2026-12-16T11:59:00Z", None, "2026-12-16T11:59:00Z", "queued"),
        r("2026-12-15T23:00:00Z", "2026-12-15T23:00:00Z", "2026-12-16T00:30:00Z"),  # yesterday
    ]
    assert schedule.minutes_used(runs, NOW, CFG) == 20 + 5 + 2 * CFG.per_job_minutes
    assert schedule.minutes_used([], NOW, CFG) == 0.0


def test_concurrency_cap():
    subs = [sub(n) for n in range(1, 6)]
    issues = [issue(n, "queued") for n in range(1, 6)]
    assert len(plan(subs, [], issues, running=0, cfg=replace(CFG, max_concurrent_jobs=3))) == 3
    assert len(plan(subs, [], issues, running=2, cfg=replace(CFG, max_concurrent_jobs=3))) == 1
    assert plan(subs, [], issues, running=9, cfg=replace(CFG, max_concurrent_jobs=3)) == []


def test_running_issue_not_dispatched_again():
    assert plan([sub(1)], [run(1, 90)], [issue(1, "running")]) == []


def test_deterministic():
    subs = [sub(n, os=("linux", "macos")) for n in (10, 2, 33)]
    hist = [run(n, 60, os=o) for n in (10, 2, 33) for o in ("linux", "macos")]
    issues = [issue(n) for n in (10, 2, 33)]
    first = plan(subs, hist, issues)
    assert first == plan(list(reversed(subs)), list(reversed(hist)), list(reversed(issues)))


def test_reaper_requeues_and_caps():
    marker = schedule.ATTEMPT_MARKER
    stuck = NOW - timedelta(hours=8)
    fresh = NOW - timedelta(hours=6)
    running = [
        issue(1, "running", updated=stuck),
        issue(2, "running", updated=fresh),
        issue(3, "running", updated=stuck, comments=[marker, "hi", marker]),
        issue(4, "running", updated=stuck, comments=[marker, marker, marker]),
    ]
    assert schedule.reap(running, NOW) == (["1", "3"], ["4"])


def test_retrying_issue_retried_next_day():
    s = sub(1)
    yesterday = issue(1, "retrying", updated=NOW - timedelta(days=1))
    assert ids(plan([s], [], [yesterday])) == [("1", "retry", "linux")]
    assert plan([s], [], [issue(1, "retrying", updated=NOW - timedelta(hours=2))]) == []


def test_failure_policy():
    s = sub(1)
    decide = schedule.publish_decision
    # first install failure: held back as pending
    first = run(1, 0, outcome="install_failed", trigger="new")
    assert decide([], first) == "pending"
    # re-dispatched the next UTC day as a retry
    out = plan(
        [s], [replace(first, published=False)], [issue(1, "done")], now=NOW + timedelta(days=1)
    )
    assert ids(out) == [("1", "retry", "linux")]
    # the same day: not yet
    assert plan([s], [replace(first, published=False)], [issue(1, "done")]) == []
    # same failure on a later day: published
    second = run(1, -1, outcome="install_failed", trigger="retry")
    assert decide([replace(first, published=False)], second) == "publish"
    # a different failure class, or an ok run in between: pending again
    assert (
        decide([replace(first, published=False)], replace(second, outcome_class="fetch_failed"))
        == "pending"
    )
    ok = run(1, 0, outcome="ok")
    assert decide([ok], second) == "pending"
    # the same day with the issue already labelled retrying: still not dispatched
    held = replace(first, published=False)
    assert plan([s], [held], [issue(1, "retrying", updated=NOW - timedelta(hours=1))]) == []
    # same UTC day does not count as reproducing on a later day
    assert (
        decide([replace(first, published=False)], run(1, 0, outcome="install_failed")) == "pending"
    )
    # another OS does not count
    assert decide([replace(first, os="windows")], second) == "pending"
    # ok runs are always published
    assert decide([], ok) == "publish"


def test_tombstoned_runs_ignored(tmp_path):
    def write(path, rid, key, outcomes=(), finished="2026-12-01T10:00:00Z"):
        path.parent.mkdir(parents=True, exist_ok=True)
        rec = {
            "submission": {"id": "7", "content_hash": "sha256:x"},
            "run": {"id": rid, "finished": finished, "trigger": "new", "idempotency_key": key},
            "machine": {"os": "linux"},
            "sizes": [{"outcomes": list(outcomes)}],
        }
        path.write_text(json.dumps(rec), encoding="utf-8")

    write(tmp_path / "records/7/7/good.json", "good", "k1")
    write(tmp_path / "records/7/7/bad.json", "bad", "k2")
    write(tmp_path / "pending/7/pend.json", "pend", "k3", ["could_not_install"])
    (tmp_path / "tombstones").mkdir()
    (tmp_path / "tombstones/bad.json").write_text("{}", encoding="utf-8")
    h = state.load_history(tmp_path)
    assert [(r.run_id, r.published, r.outcome_class) for r in h["7"]] == [
        ("good", True, "ok"),
        ("pend", False, "install_failed"),
    ]
    # a tombstoned run no longer blocks its idempotency key nor counts as the latest run
    assert "k2" not in {r.idempotency_key for r in h["7"]}


def test_outcome_classes():
    f = state.outcome_class
    assert f({"sizes": [{"outcomes": ["different_rows"]}, {"outcomes": []}]}) == "ok"
    assert f({"sizes": [{"outcomes": ["could_not_fetch_source"]}]}) == "fetch_failed"
    both = {
        "sizes": [{"outcomes": ["could_not_fetch_source"]}, {"outcomes": ["could_not_install"]}]
    }
    assert f(both) == "install_failed"
    assert f({}) == "ok"


def test_load_submissions_and_reruns_from_intake_files(tmp_path):
    ev = make_issue(12)
    res = intake.prepare({"issue": ev}, fake(ev), repo_root=tmp_path, cfg=CFG, now=NOW)
    assert res.status == "accepted"
    for n in (2, 1):
        p = tmp_path / "submissions/12.reruns" / f"{n}.json"
        p.parent.mkdir(exist_ok=True)
        p.write_text(json.dumps({"content_hash": f"sha256:{n}"}), encoding="utf-8")
    subs = state.load_submissions(tmp_path)
    assert list(subs) == ["12"]
    assert subs["12"].os == ("linux",)
    assert subs["12"].fully_pinned is False
    assert subs["12"].content_hash.startswith("sha256:")
    assert subs["12"].reruns == (Rerun("1", "sha256:1"), Rerun("2", "sha256:2"))


def _served(sid, request, *, trigger="rerun", published=True, days_ago=0):
    return replace(run(sid, days_ago, trigger=trigger, published=published), request=request)


def test_rerun_served_versus_unserved():
    s = sub(5, reruns=[Rerun("1", "sha256:a"), Rerun("2", "sha256:b")])
    base = [run(5, 3)]
    for label in ("done", "queued"):  # dispatched whatever the label, oldest request first
        out = plan([s], base, [issue(5, label)])
        assert [(d.trigger, d.request) for d in out] == [("rerun", "1")]
    out = plan([s], base + [_served(5, "1", days_ago=1)], [issue(5)])
    assert [(d.trigger, d.request) for d in out] == [("rerun", "2")]
    # a held-back (pending) record does not serve its request: today its key is taken, on
    # a later day the request is dispatched again, as itself
    key2 = schedule.idempotency_key("sha256:b", "rerun", "2026-12-16", "linux", "2", "5")
    held = replace(
        _served(5, "2", published=False), idempotency_key=key2, outcome_class="install_failed",
    )  # fmt: skip
    pend = base + [_served(5, "1", days_ago=2), held]
    assert plan([s], pend, [issue(5)]) == []
    later = plan([s], pend, [issue(5)], now=NOW + timedelta(days=1))
    assert [(d.trigger, d.request) for d in later] == [("rerun", "2")]
    # once all are served (published) nothing is re-dispatched
    done = base + [_served(5, "1", days_ago=2), _served(5, "2")]
    assert plan([s], done, [issue(5)]) == []
    assert plan([s], done, [issue(5)], now=NOW + timedelta(days=5)) == []
    # not while the issue is running; not for a missing or invalid issue
    assert plan([s], base, [issue(5, "running")]) == []
    assert plan([s], base, [issue(5, "invalid")]) == []
    assert plan([s], base, []) == []


def test_rerun_served_is_per_os():
    s = sub(5, os=("linux", "windows"), reruns=[Rerun("1", "sha256:a")])
    hist = [run(5, 3), run(5, 3, os="windows"), _served(5, "1")]
    assert [(d.os, d.request) for d in plan([s], hist, [issue(5)])] == [("windows", "1")]


def test_markers_and_request_in_dispatch():
    s = sub(5, reruns=[Rerun("3", "sha256:c")])
    (d,) = plan([s], [run(5, 3)], [issue(5)])
    assert d.request == "3" and d.date == "2026-12-16"
    rid = schedule.run_id(NOW, d.os, d.idempotency_key)
    line = schedule.dispatch_marker(d, rid)
    assert line.startswith(f"<!-- pyq-dispatch key={d.idempotency_key} ") and "request=3" in line
    (p,) = schedule.posted([markers(line)])
    assert (p.key, p.trigger, p.os, p.request, p.date, p.run, p.at) == (
        d.idempotency_key, "rerun", "linux", "3", "2026-12-16", rid, NOW,
    )  # fmt: skip


def test_attempts_counted_per_dispatch_cycle():
    stuck = NOW - timedelta(hours=8)
    att = schedule.ATTEMPT_MARKER
    t0 = datetime(2026, 12, 1, 10, tzinfo=UTC)

    def at(hours, body=att):
        return {"body": body, "created_at": (t0 + timedelta(hours=hours)).isoformat()}

    def d(key, hours, date="2026-12-01"):
        return dmark(key, date=date, at=t0 + timedelta(hours=hours))

    # three attempts on one run (re-dispatched under the same key): capped. The dispatch
    # lines are in the one marker comment; the attempts are comments of their own, ordered
    # against the lines by time
    same = [markers(d("k1", 0), d("k1", 1), d("k1", 2)), at(0.5), at(1.5), at(2.5)]
    assert schedule.reap([issue(1, "running", updated=stuck, comments=same)], NOW) == ([], ["1"])
    # a later run with a new key starts counting afresh
    later = [markers(d("k1", 0), d("k1", 1), d("k1", 2), d("k2", 24, "2026-12-02")),
             at(0.5), at(1.5), at(2.5), at(24.5, schedule.FINALIZE_ATTEMPT_MARKER)]  # fmt: skip
    assert schedule.attempts(issue(1, "running", comments=later)) == 1
    assert schedule.reap([issue(1, "running", updated=stuck, comments=later)], NOW) == (["1"], [])
    # without dispatch markers, count from the last cap marker
    capped = [att, att, att, schedule.CAP_MARKER, att]
    assert schedule.reap([issue(1, "running", updated=stuck, comments=capped)], NOW)[0] == ["1"]


def test_retrying_with_history_uses_stuck_trigger():
    s = sub(1, os=("linux", "windows"))
    marker = markers(dmark("abc", trigger="rotation", os="windows", date="2026-12-14"))
    iss = issue(1, "retrying", comments=[marker])
    hist = [run(1, 3), run(1, 3, os="windows")]
    out = plan([s], hist, [iss])
    assert [(d.os, d.trigger, d.request) for d in out] == [("windows", "rotation", None)]
    # same day as the cap: wait; unknown trigger falls back to "retry" on every OS
    assert plan([s], hist, [issue(1, "retrying", updated=NOW - timedelta(hours=1))]) == []
    out = plan([s], hist, [issue(1, "retrying")])
    assert [(d.os, d.trigger) for d in out] == [("linux", "retry"), ("windows", "retry")]


def test_skip_missing_and_invalid_issues():
    hist = [run(1, 90, trigger="rotation"), run(2, 90)]
    pend = replace(run(3, 3, outcome="install_failed"), published=False)
    subs = [sub(1), sub(2), sub(3)]
    assert plan(subs, hist + [pend], [issue(1, "invalid")]) == []
    out = plan(subs, hist + [pend], [issue(1), issue(2), issue(3)])
    assert sorted(d.submission_id for d in out) == ["1", "2", "3"]


def test_in_flight_rotations_use_budget():
    subs = [sub(n) for n in range(1, 4)]
    hist = [run(n, 90 + n) for n in range(1, 4)]
    issues = [issue(n) for n in range(1, 4)]
    cfg = replace(CFG, rotation_daily_budget=3)
    assert len(plan(subs, hist, issues, cfg=cfg, in_flight_rotations=2)) == 1


def test_corrupt_files_warn(tmp_path):
    import pytest

    (tmp_path / "records/9/9").mkdir(parents=True)
    (tmp_path / "records/9/9/bad.json").write_text("{nope", encoding="utf-8")
    (tmp_path / "submissions").mkdir()
    (tmp_path / "submissions/9.json").write_text("[]", encoding="utf-8")
    with pytest.warns(UserWarning, match="bad.json"):
        assert state.load_history(tmp_path) == {}
    with pytest.warns(UserWarning, match=r"9\.json"):
        assert state.load_submissions(tmp_path) == {}


def test_sidecar_request_loading(tmp_path):
    rec = {
        "submission": {"id": "7"},
        "run": {"id": "r1", "finished": "2026-12-01T10:00:00Z", "trigger": "rerun",
                "idempotency_key": "k"},
        "machine": {"os": "linux"},
        "sizes": [],
    }  # fmt: skip
    d = tmp_path / "records/7/7"
    d.mkdir(parents=True)
    (d / "r1.json").write_text(json.dumps(rec), encoding="utf-8")
    (d / "r1.meta.json").write_text('{"request": 2}', encoding="utf-8")
    (runs,) = state.load_history(tmp_path).values()
    assert [(r.run_id, r.request) for r in runs] == [("r1", "2")]  # the sidecar is not a record


def test_capped_issue_waits_for_tomorrow_on_every_path():
    s = sub(1)
    pend = replace(run(1, 1, outcome="install_failed", trigger="new"), published=False)
    old = [run(2, 90)]
    today = issue(1, "retrying", updated=NOW - timedelta(hours=1))
    # a same-day retrying issue: no failure retry, no rotation, no rerun
    assert plan([s], [pend], [today]) == []
    s2 = sub(2)
    assert plan([s2], old, [issue(2, "retrying", updated=NOW - timedelta(hours=1))]) == []
    s3 = sub(3, reruns=[Rerun("1", "sha256:a")])
    assert plan([s3], [run(3, 3)], [issue(3, "retrying", updated=NOW - timedelta(hours=1))]) == []
    # tomorrow it goes out (once, not twice)
    tomorrow = NOW + timedelta(days=1)
    out = plan([s], [pend], [today], now=tomorrow)
    assert ids(out) == [("1", "retry", "linux")]


def test_retrying_skips_oses_that_already_finished():
    s = sub(1, os=("linux", "windows"))
    marker = markers(dmark("a", date="2026-12-14"), dmark("b", os="windows", date="2026-12-14"))
    iss = issue(1, "retrying", comments=[marker])
    finished = run(1, 1, os="linux", trigger="new")  # linux finished after the dispatch
    out = plan([s], [finished], [iss])
    assert [(d.os, d.trigger) for d in out] == [("windows", "new")]
    # a served rerun request is not redispatched either
    s = sub(1, reruns=[Rerun("2", "sha256:b")])
    rr = markers(dmark("c", trigger="rerun", request="2", date="2026-12-14"))
    served = replace(run(1, 1, trigger="rerun"), request="2")
    assert plan([s], [served], [issue(1, "retrying", comments=[rr])]) == []


def test_capped_rerun_not_suppressed_by_earlier_run_same_day():
    s = sub(1, reruns=[Rerun("1", "sha256:a")])
    earlier = run(1, 1, trigger="new")  # finished on day D (yesterday)
    stuck = markers(dmark("r", trigger="rerun", request="1", date="2026-12-15"))
    iss = issue(1, "retrying", comments=[stuck])  # capped on D, so updated before today
    out = plan([s], [earlier], [iss])
    assert [(d.trigger, d.request) for d in out] == [("rerun", "1")]
    # same day as the cap: waits
    assert plan([s], [earlier], [issue(1, "retrying", updated=NOW, comments=[stuck])]) == []


# ------------------------------------------------------------------ fix round 1


def test_running_slots_are_capped_per_author():
    subs = [sub(1), sub(2), sub(3), sub(4)]
    issues = [issue(n, "queued", author="alice") for n in (1, 2, 3)]
    issues.append(issue(4, "queued", author="Bob"))
    cfg = replace(CFG, max_running_per_author=2)
    out = plan(subs, (), issues, cfg=cfg, running_by_author={"alice": 1})
    assert ids(out) == [("1", "new", "linux"), ("4", "new", "linux")]
    out = plan(subs, (), issues, cfg=cfg, running_by_author={"ALICE": 2, "bob": 2})
    assert out == []  # logins compare without case


def test_author_cap_counts_every_os():
    s = sub(1, os=("linux", "windows", "macos"))
    cfg = replace(CFG, max_running_per_author=2)
    out = plan([s], (), [issue(1, "queued", author="alice")], cfg=cfg)
    assert [d.os for d in out] == ["linux", "windows"]


def test_stuck_runs_are_timed_from_the_dispatch_marker():
    old = dmark("k1", at=NOW - timedelta(hours=8))
    fresh = dmark("k1", at=NOW - timedelta(hours=1))
    # a stray comment bumped updated_at, but the run was dispatched 8 hours ago (the time is
    # the line's, not the marker comment's: that comment was edited a minute ago)
    bumped = issue(1, "running", updated=NOW - timedelta(minutes=5),
                   comments=[markers(old, at=NOW - timedelta(days=3))])  # fmt: skip
    assert schedule.reap([bumped], NOW) == (["1"], [])
    # updated_at is old, but the latest dispatch is recent
    recent = issue(2, "running", updated=NOW - timedelta(hours=9), comments=[markers(old, fresh)])
    assert schedule.reap([recent], NOW) == ([], [])


def test_capped_days_in_a_row():
    today = NOW.date()

    def cap(days_ago):
        return {
            "body": schedule.CAP_MARKER,
            "created_at": (NOW - timedelta(days=days_ago)).isoformat(),
        }

    six = [cap(d) for d in range(1, 7)]
    assert schedule.give_up(six, today, 7) is True  # today's cap would be the 7th day in a row
    assert schedule.give_up(six[:-1], today, 7) is False
    gap = [cap(d) for d in (1, 2, 3, 5, 6, 7)]
    assert schedule.give_up(gap, today, 7) is False
    assert schedule.give_up([], today, 1) is True


def test_given_up_retrying_issue_is_not_dispatched_again():
    yesterday = NOW - timedelta(days=1)
    gave_up = {"body": schedule.GAVE_UP_MARKER, "created_at": yesterday.isoformat()}
    m = dmark("k1", at=yesterday - timedelta(hours=8), date="2026-12-15")
    stuck = issue(1, "retrying", updated=yesterday, comments=[markers(m), gave_up])
    assert plan([sub(1)], [run(1, 40)], [stuck]) == []
    # a maintainer requeues it by hand: the next dispatch marker ends the give-up
    later = dmark("k2", at=yesterday + timedelta(minutes=5), date="2026-12-15")
    again = issue(1, "retrying", updated=yesterday, comments=[markers(m, later), gave_up])
    assert [d.submission_id for d in plan([sub(1)], [run(1, 40)], [again])] == ["1"]


# ------------------------------------------------------------------ fix round 2


def test_a_key_in_flight_is_not_dispatched_again():
    s = sub(1)
    key = schedule.idempotency_key(s.content_hash, "new", "2026-12-16", "linux", None, "1")
    assert plan([s], (), [issue(1, "queued")], in_flight_keys={key}) == []
    assert ids(plan([s], (), [issue(1, "queued")], in_flight_keys={"other"})) == [
        ("1", "new", "linux")
    ]


def test_an_issue_without_an_author_is_never_dispatched():
    i = issue(1, "queued")
    i.pop("user")
    assert plan([sub(1)], (), [i]) == []
    i["user"] = {"login": ""}
    assert plan([sub(1)], (), [i]) == []


def flight(n, key, minutes_ago, *, trigger="new", os="linux"):
    at = NOW - timedelta(minutes=minutes_ago)
    line = dmark(key, trigger=trigger, os=os, at=at, sid=str(n))
    return {"issue_number": n, "body": schedule.with_marker(None, line),
            "created_at": (NOW - timedelta(days=9)).isoformat()}  # fmt: skip


def test_in_flight_runs_come_from_recent_markers_without_a_record():
    bad_time = flight(6, "k6", 1)
    bad_time["body"] = bad_time["body"].replace("run=2026", "run=x026")
    comments = [
        flight(1, "k1", 50),
        flight(1, "k1", 5),  # the same key dispatched again (a requeue): one job
        flight(2, "k2", 80),  # older than the window: finished or lost
        flight(3, "k3", 20),  # committed
        flight(4, "k4", 30, trigger="rotation", os="macos"),
        {"issue_number": 5, "body": "no marker", "created_at": NOW.isoformat()},
        bad_time,  # no readable dispatch time: not counted
    ]
    got = schedule.in_flight(comments, now=NOW, window=timedelta(minutes=75), committed={"k3"})
    assert sorted((f.issue, f.key, f.trigger, f.os) for f in got) == [
        (1, "k1", "new", "linux"), (4, "k4", "rotation", "macos"),
    ]  # fmt: skip


# ------------------------------------------------------------------ regressions


def test_identical_submissions_on_two_issues_get_their_own_keys():
    """Finding 1: two issues with the same content (the hash leaves out the title) are two
    runs; one's record must not count as the other's."""
    from pyq_registry import runflow

    h = "sha256:" + "ab" * 32
    subs = {s: SubmissionInfo(s, h, ("linux",), False, ()) for s in ("1", "2")}
    issues = [issue(n, "queued") for n in (1, 2)]
    out = schedule.plan(NOW, submissions=subs, history={}, issues=issues, cfg=CFG, running=0)
    assert [d.submission_id for d in out] == ["1", "2"]
    k1, k2 = (d.idempotency_key for d in out)
    assert k1 != k2
    lines = [markers(schedule.dispatch_marker(d, schedule.run_id(NOW, d.os, d.idempotency_key)))
             for d in out]  # fmt: skip
    assert runflow.all_done([lines[1]], {k1}) is False  # issue 2 is not done by issue 1's record
    assert runflow.all_done([lines[1]], {k2}) is True


def test_a_held_back_rerun_is_retried_as_itself():
    """Finding 4: the day after a rerun was held back, the retry runs that rerun request,
    not the base submission."""
    rh = "sha256:" + "cd" * 32
    s = SubmissionInfo("1", "sha256:" + "ab" * 32, ("linux",), False, (Rerun("1", rh),))
    held = replace(
        run(1, 1, trigger="rerun", outcome="install_failed", published=False), request="1"
    )
    hist = [run(1, 5, trigger="new"), held]
    out = plan([s], hist, [issue(1, "done")])
    assert [(d.trigger, d.request) for d in out] == [("rerun", "1")]
    assert out[0].idempotency_key == schedule.idempotency_key(
        rh, "rerun", "2026-12-16", "linux", "1", "1"
    )
    # the held-back run does not serve the request; the retry's published run does
    assert schedule.served(hist, "linux") == set()
    done = [*hist, replace(run(1, 0, trigger="rerun", outcome="install_failed"), request="1")]
    assert schedule.served(done, "linux") == {"1"}
    assert plan([s], done, [issue(1, "done")], now=NOW + timedelta(days=1)) == []
    # a held-back base run is still retried as the base submission, beside a served rerun
    base_held = run(1, 2, trigger="new", outcome="install_failed", published=False)
    assert schedule.held_back([base_held, *done], "linux", NOW.date()) == [("retry", None)]


def test_publish_decision_compares_runs_of_the_same_request():
    """Finding 4: a base-content failure cannot reproduce a rerun's failure, nor the other
    way round, nor one rerun request another's."""
    decide = schedule.publish_decision

    def failed(days_ago, trigger="new", request=None):
        r = run(1, days_ago, trigger=trigger, outcome="install_failed", published=False)
        return replace(r, request=request)

    base_then = failed(2)
    rerun_now = failed(0, "rerun", "1")
    assert decide([base_then], rerun_now) == "pending"
    assert decide([failed(2, "rerun", "1")], failed(0)) == "pending"
    assert decide([failed(2, "rerun", "2")], rerun_now) == "pending"
    # the same request on an earlier day, or the base submission again: reproduced
    assert decide([failed(2, "rerun", "1")], rerun_now) == "publish"
    assert decide([base_then], failed(0, "retry")) == "publish"
    assert decide([failed(2, "rotation")], failed(0, "retry")) == "publish"


def test_a_terminal_marker_ends_the_flight_at_once():
    """Finding 2: finalize's terminal marker names the run; that run stops counting at once,
    and a later dispatch of the same key counts again."""
    first = flight(1, "k1", 30)
    rid = schedule.posted([first])[0].run
    final = {"issue_number": 1, "body": schedule.final_marker("k1", rid, "requeued"),
             "created_at": (NOW - timedelta(minutes=20)).isoformat()}  # fmt: skip
    window = timedelta(hours=2)
    assert len(schedule.in_flight([first], now=NOW, window=window, committed=set())) == 1
    assert schedule.in_flight([first, final], now=NOW, window=window, committed=set()) == []
    again = flight(1, "k1", 5)  # the requeued key, dispatched again
    got = schedule.in_flight([first, final, again], now=NOW, window=window, committed=set())
    assert [f.key for f in got] == ["k1"]
    # a terminal marker inside a user's comment would be filtered out by the caller (bot only)


def test_a_retrying_issue_is_timed_from_its_latest_cap_marker():
    """T3: a comment that bumps updated_at does not postpone a run capped yesterday, and a
    cap today keeps it waiting whatever updated_at says."""
    s = sub(1)
    cap_yesterday = {
        "body": schedule.CAP_MARKER,
        "created_at": (NOW - timedelta(days=1)).isoformat(),
    }
    bumped = issue(1, "retrying", updated=NOW - timedelta(minutes=5), comments=[cap_yesterday])
    assert ids(plan([s], [], [bumped])) == [("1", "retry", "linux")]
    cap_today = {"body": schedule.CAP_MARKER, "created_at": (NOW - timedelta(hours=1)).isoformat()}
    stale = issue(1, "retrying", updated=NOW - timedelta(days=2), comments=[cap_today])
    assert plan([s], [], [stale]) == []


def test_a_rerun_postpones_the_rotation():
    """A /rerun of the submission as submitted is a check of the current result."""
    s = sub(1)
    plain = [run(1, 40, trigger="new"), replace(run(1, 1, trigger="rerun"), request="1")]
    assert plan([s], plain, [issue(1)]) == []


def test_marker_comment_keeps_the_newest_lines():
    """M5: one comment holds the dispatch lines; it is rebuilt from them and bounded."""
    body = None
    for i in range(schedule.MAX_MARKER_LINES + 5):
        body = schedule.with_marker(body, dmark(f"k{i}", at=NOW - timedelta(minutes=500 - i)))
    ps = schedule.posted([{"body": body}])
    assert len(ps) == schedule.MAX_MARKER_LINES
    assert ps[0].key == "k5" and ps[-1].key == f"k{schedule.MAX_MARKER_LINES + 4}"
    assert body.startswith(schedule.MARKERS) and len(body) < 60_000
    assert schedule.marker_comments([{"body": "x"}, {"body": body}]) == [{"body": body}]


# ------------------------------------------------------------------ residuals


def test_a_duplicate_marker_comment_cannot_pass_for_the_latest():
    """A create retried after a 5xx can leave a second marker comment. Its stale lines must
    not win: readers drop repeated run ids and order lines by dispatch time (probe_m5)."""
    from pyq_registry import runflow

    t0 = datetime(2026, 12, 1, 12, tzinfo=UTC)
    t1 = datetime(2026, 12, 15, 12, tzinfo=UTC)
    first = dmark("a" * 64, at=t0, date="2026-12-01")
    stale = dmark("e" * 64, at=t0 - timedelta(days=1), date="2026-11-30")
    lin = dmark("b" * 64, trigger="rotation", at=t1, date="2026-12-15")
    win = dmark("c" * 64, trigger="rotation", os="windows", at=t1, date="2026-12-15")
    a = markers(first, lin, win)  # the edits went to the first comment
    for b in (markers(first), markers(stale, first)):  # the duplicate, as posted or older
        for bots in ([a, b], [b, a]):
            got = schedule.latest_dispatches({"comments": bots})
            assert {o: (p.trigger, p.date) for o, p in got.items()} == {
                "linux": ("rotation", "2026-12-15"), "windows": ("rotation", "2026-12-15"),
            }  # fmt: skip
            assert runflow.all_done(bots, {"a" * 64}) is False
            assert runflow.all_done(bots, {"b" * 64, "c" * 64}) is True
            assert schedule._stuck_runs({"comments": bots})["linux"] == (
                "rotation", None, "2026-12-15",
            )  # fmt: skip
            runs = [p.run for p in schedule.posted(bots)]
            assert len(runs) == len(set(runs))  # each dispatch once
    # merging both bodies keeps every dispatch once, oldest first
    merged = schedule.with_marker(a["body"] + "\n" + markers(stale, first)["body"], lin)
    assert [p.key[0] for p in schedule.posted([{"body": merged}])] == ["e", "a", "b", "c"]


def test_invalid_wins_over_any_other_state_label():
    """A maintainer stops a submission by adding pyq:invalid: a queued issue that also
    carries it is not dispatched (probe_stop2)."""
    both = issue(1, "queued")
    both["labels"].append({"name": "pyq:invalid"})
    assert plan([sub(1)], [], [both]) == []
    assert schedule.state_of_labels({"pyq:running", "pyq:invalid"}) == "invalid"
    assert schedule.state_of_labels({"pyq:submission", "pyq:done"}) == "done"
