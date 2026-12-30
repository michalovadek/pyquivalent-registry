"""The workflows and the CI scripts, checked against the registry's rules. The YAML is parsed
with pyyaml; nothing here runs a workflow."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from pyq_registry import config, runflow

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github" / "workflows"
NAMES = ("intake.yml", "run.yml", "scheduler.yml", "site.yml")
INSTALL_R = ROOT / "tools" / "ci" / "install-r.sh"
PUSH = ROOT / "tools" / "ci" / "push-with-retry.sh"
BASH = shutil.which("bash")
SCRIPTS = sorted((ROOT / "tools").glob("**/*.sh"))
PIN = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+@[0-9a-f]{40}")
PLACEHOLDER = "0" * 40
CFG = config.load()


def load(name: str) -> dict[str, Any]:
    wf = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    if True in wf:  # YAML 1.1 reads the key `on` as the boolean true
        wf["on"] = wf.pop(True)
    return wf


@pytest.fixture(scope="module")
def wfs() -> dict[str, dict[str, Any]]:
    return {name: load(name) for name in NAMES}


def jobs(wfs):
    for name, wf in wfs.items():
        for job_id, job in wf["jobs"].items():
            yield name, job_id, job


def steps(wfs):
    for name, job_id, job in jobs(wfs):
        for step in job.get("steps", []):
            yield name, job_id, step


def step(wf: dict[str, Any], job: str, step_id: str) -> dict[str, Any]:
    return next(s for s in wf["jobs"][job]["steps"] if s.get("id") == step_id)


def uses(s: dict[str, Any]) -> str:
    return str(s.get("uses", "")).split("@", 1)[0]


# ------------------------------------------------------------------ triggers


def test_the_workflows_exist():
    assert sorted(p.name for p in WORKFLOWS.glob("*.y*ml")) == sorted(NAMES)


def test_no_dangerous_triggers(wfs):
    for name, wf in wfs.items():
        on = wf["on"]
        events = set(on) if isinstance(on, dict) else {on} if isinstance(on, str) else set(on)
        assert not events & {"pull_request_target", "workflow_run", "pull_request", "push"}, name


def test_triggers(wfs):
    intake = wfs["intake.yml"]["on"]
    assert set(intake["issues"]["types"]) == {"opened", "edited"}
    assert intake["issue_comment"]["types"] == ["created"]
    assert "workflow_dispatch" in intake  # the scheduler's sweep for lost intake runs
    run = wfs["run.yml"]["on"]
    assert set(run) == {"workflow_dispatch"}
    inputs = run["workflow_dispatch"]["inputs"]
    assert set(inputs) == {"submission_id", "run_id", "trigger", "os", "request", "key"}
    assert inputs["os"]["options"] == list(runflow.OSES)  # what dispatch_from_env accepts
    assert inputs["trigger"]["options"] == list(runflow.TRIGGERS)


def test_intake_filters_comments_and_edits_before_a_runner_starts(wfs):
    """Only new issues, new /rerun comments and the author's edits of an issue with no snapshot
    yet start a runner."""
    cond = " ".join(wfs["intake.yml"]["jobs"]["intake"]["if"].split())
    assert "startsWith(github.event.comment.body, '/rerun')" in cond
    assert "!github.event.issue.pull_request" in cond and "pyq:submission" in cond
    assert "github.event.action == 'created'" in cond  # never edited or deleted comments
    assert "github.event.action == 'opened'" in cond
    assert (
        "github.event.action == 'edited' && "
        "github.event.sender.login == github.event.issue.user.login" in cond
    )
    for state in ("queued", "running", "done", "retrying"):
        assert f"!contains(github.event.issue.labels.*.name, 'pyq:{state}')" in cond
    assert "(github.event_name == 'issues' ||" not in cond  # no bare issues event passes


def test_comment_events_never_check_out_a_head(wfs):
    """issue_comment runs with write permissions on the default branch's workflow: it must
    never fetch code named by the event (a pull request head or any other ref)."""
    for name, job_id, s in steps(wfs):
        if uses(s) != "actions/checkout":
            continue
        ref = (s.get("with") or {}).get("ref")
        assert ref in (None, "${{ github.event.repository.default_branch }}"), (name, job_id, ref)
        assert "repository" not in (s.get("with") or {}), (name, job_id)
    intake = wfs["intake.yml"]["jobs"]["intake"]["steps"]
    checkout = next(s for s in intake if uses(s) == "actions/checkout")
    assert checkout["with"]["ref"] == "${{ github.event.repository.default_branch }}"
    for name in NAMES:
        text = (WORKFLOWS / name).read_text(encoding="utf-8")
        assert "head_ref" not in text and "head.sha" not in text and "head.ref" not in text


def test_every_workflow_limits_concurrency(wfs):
    for name, wf in wfs.items():  # for the whole workflow, or for its one job
        jobs = wf["jobs"].values()
        assert "concurrency" in wf or all("concurrency" in j for j in jobs), name


# ------------------------------------------------------------------ permissions


def test_workflow_level_permissions_are_empty(wfs):
    for name, wf in wfs.items():
        assert wf.get("permissions") == {}, name


def test_every_job_has_explicit_permissions_and_a_timeout(wfs):
    for name, job_id, job in jobs(wfs):
        assert "permissions" in job, (name, job_id)
        assert isinstance(job.get("timeout-minutes"), int), (name, job_id)


def test_job_permissions(wfs):
    want = {
        ("intake.yml", "intake"): {"contents": "write", "issues": "write", "actions": "write"},
        ("scheduler.yml", "schedule"): {"contents": "read", "issues": "write", "actions": "write"},
        ("run.yml", "runner"): {},
        ("run.yml", "compare"): {},
        ("run.yml", "commit"): {"contents": "write", "issues": "write", "actions": "write"},
        ("run.yml", "finalize"): {"contents": "read", "issues": "write"},
        ("site.yml", "build"): {"contents": "read"},
        ("site.yml", "deploy"): {"pages": "write", "id-token": "write"},
    }
    got = {(name, job_id): job["permissions"] for name, job_id, job in jobs(wfs)}
    assert got == want


def test_runner_and_compare_jobs_hold_no_token(wfs):
    run = wfs["run.yml"]
    for job_id in ("runner", "compare"):
        for s in run["jobs"][job_id]["steps"]:
            text = yaml.safe_dump(s)
            if s.get("id") == "resolve":  # public reads only (rate limit); permissions are {}
                assert s["env"]["GITHUB_TOKEN"] == "${{ github.token }}"
                continue
            assert "github.token" not in text and "secrets." not in text, (job_id, s)


def test_no_secrets_besides_the_job_token(wfs):
    for name in NAMES:
        text = (WORKFLOWS / name).read_text(encoding="utf-8")
        assert "secrets." not in text, name


# ------------------------------------------------------------------ injection


def test_no_expressions_in_run_scripts(wfs):
    for name, job_id, s in steps(wfs):
        script = s.get("run")
        if script is None:
            continue
        assert "${{" not in script, (name, job_id, s.get("name"))
        assert "github.event." not in script and "inputs." not in script, (name, job_id)


def test_issue_text_reaches_commands_by_file_only(wfs):
    for name, job_id, s in steps(wfs):
        for value in (s.get("env") or {}).values():
            v = str(value)
            for field in ("issue.body", "issue.title", "comment.body", "event.issue", "head_ref"):
                assert field not in v, (name, job_id, s.get("name"), v)


# ------------------------------------------------------------------ actions


def test_actions_are_pinned_by_sha(wfs):
    for name, job_id, s in steps(wfs):
        if "uses" in s:
            assert PIN.fullmatch(s["uses"]), (name, job_id, s["uses"])
            assert PLACEHOLDER not in s["uses"], (name, job_id, s["uses"])
    for name in NAMES:  # each pin carries its version as a comment
        for line in (WORKFLOWS / name).read_text(encoding="utf-8").splitlines():
            if line.strip().startswith(("uses:", "- uses:")):
                assert re.search(r"@[0-9a-f]{40} # v\d", line), (name, line)


def test_checkout_never_persists_credentials(wfs):
    found = 0
    for name, job_id, s in steps(wfs):
        if uses(s) == "actions/checkout":
            found += 1
            assert s.get("with", {}).get("persist-credentials") is False, (name, job_id)
    assert found >= 7


def test_no_actions_cache_anywhere(wfs):
    for name in NAMES:
        assert "actions/cache" not in (WORKFLOWS / name).read_text(encoding="utf-8"), name
    for name, job_id, s in steps(wfs):
        w = s.get("with") or {}
        if uses(s) == "astral-sh/setup-uv":
            assert w.get("enable-cache") is False, (name, job_id)
        assert "cache" not in w and "cache-dependency-path" not in w, (name, job_id)


# ------------------------------------------------------------------ concurrency


def test_concurrency_groups(wfs):
    # one queue per issue, and the job's: a comment on another issue, or one that the job's
    # filter drops, must not take the place of a waiting /rerun
    assert "concurrency" not in wfs["intake.yml"]
    assert wfs["intake.yml"]["jobs"]["intake"]["concurrency"] == {
        "group": "intake-${{ github.event.issue.number || 'sweep' }}",
        "cancel-in-progress": False,
    }
    assert wfs["scheduler.yml"]["concurrency"] == {
        "group": "scheduler", "cancel-in-progress": False,
    }  # fmt: skip
    assert wfs["run.yml"]["concurrency"] == {
        "group": "run-${{ inputs.submission_id }}-${{ inputs.os }}",
        "cancel-in-progress": False,
    }
    assert wfs["site.yml"]["concurrency"] == {"group": "site", "cancel-in-progress": True}


# ------------------------------------------------------------------ the run workflow


def test_run_jobs_are_chained_with_needs(wfs):
    j = wfs["run.yml"]["jobs"]
    assert "needs" not in j["runner"]
    assert j["compare"]["needs"] == "runner"
    assert j["commit"]["needs"] == ["runner", "compare"]  # the resolve step's hash, again
    assert j["compare"]["runs-on"] == "ubuntu-latest" and j["commit"]["runs-on"] == "ubuntu-latest"
    assert "inputs.os" in j["runner"]["runs-on"]


def test_runner_job_limits(wfs):
    runner = wfs["run.yml"]["jobs"]["runner"]
    assert runner["timeout-minutes"] == CFG.per_job_minutes
    for name, job_id, s in steps(wfs):
        if uses(s) == "actions/upload-artifact":
            assert s["with"]["retention-days"] == 3, (name, job_id)


def test_runner_isolates_the_sides_before_running_them(wfs):
    ids = [s.get("id") for s in wfs["run.yml"]["jobs"]["runner"]["steps"] if s.get("id")]
    order = ["resolve", "sides", "install", "verify", "execute", "stop", "check", "upload"]
    assert [i for i in ids if i in order] == order
    run = wfs["run.yml"]
    assert "pyquivalent sandbox-script" in step(run, "runner", "sides")["run"]
    for sid in ("sides", "verify", "stop"):
        s = step(run, "runner", sid)
        assert s["if"] == "runner.os == 'Linux'" and 'sudo bash "$' in s["run"]


def test_install_r_checks_rig():
    text = INSTALL_R.read_text(encoding="utf-8")
    assert "sha256sum -c" in text and "shasum -a 256 -c" in text and "/latest/" not in text
    assert "tar --no-same-owner" in text  # root extracts it: not owned by the archive's uid
    assert not re.search(r"\|\s*(?:sudo\s+)?(?:ba)?sh(?:\s|$)", text)  # nothing piped to a shell


def test_runner_stages_and_side_users(wfs):
    run = wfs["run.yml"]
    for sid, stage in (("install", "install"), ("execute", "execute")):
        script = step(run, "runner", sid)["run"]
        assert f"--stage {stage}" in script
        assert "who=(--sandbox systemd)" in script
        assert "who=(--sandbox none)" in script  # macOS and Windows
        assert "75" in script  # an infrastructure failure is named as one
    assert f"--side-total {CFG.per_side_minutes * 60}" in step(run, "runner", "execute")["run"]
    assert "umask 0022" in step(run, "runner", "install")["run"]
    for s in run["jobs"]["runner"]["steps"]:  # nothing the runner writes is the sides'
        assert "umask 0002" not in s.get("run", ""), s.get("id")


def test_runner_tools_and_logs_are_out_of_the_sides_reach(wfs):
    """The runner user executes its tool environment with sudo rights: the sides must not be
    able to replace it, nor plant links in the logs a public job log prints."""
    run = wfs["run.yml"]
    work = step(run, "runner", "work")["run"]
    assert 'echo "UV_PROJECT_ENVIRONMENT=$root/tools/venv"' in work
    assert 'echo "UV_PYTHON_INSTALL_DIR=$root/tools/python"' in work
    assert 'echo "UV_CACHE_DIR=$RUNNER_TEMP/pyq-uv-cache"' in work
    assert 'echo "PYQ_LOGS=$RUNNER_TEMP/pyq-logs"' in work
    for sid in ("install", "execute"):
        script = step(run, "runner", sid)["run"]
        assert f'"$PYQ_LOGS/{sid}.log"' in script and "$PYQ_ROOT/" + sid not in script
    assert "pyq_registry size-check" in step(run, "runner", "check")["run"]
    upload = step(run, "runner", "upload")
    assert upload["with"]["name"] == "raw"


def test_compare_and_commit_jobs(wfs):
    run = wfs["run.yml"]
    commit = run["jobs"]["commit"]["steps"]
    place = next(s for s in commit if "pyq_registry commit " in s.get("run", ""))
    assert place["env"]["PYQ_CONTENT_HASH"] == "${{ needs.runner.outputs.content_hash }}"
    push = next(s for s in commit if "push-with-retry.sh" in s.get("run", ""))
    assert '"${#paths[@]}" -eq 0' in push["run"]  # never `git add` with no path
    assert run["jobs"]["commit"]["concurrency"] == {
        "group": "commit-${{ inputs.submission_id }}", "cancel-in-progress": False,
    }  # fmt: skip
    runs = [s.get("run", "") for s in commit]
    order = [
        next(i for i, r in enumerate(runs) if key in r)
        for key in ("size-check", "pyq_registry commit ", "push-with-retry.sh", "commit-apply")
    ]
    assert order == sorted(order)


def test_finalize_requeues_failed_or_cancelled_runs(wfs):
    fin = wfs["run.yml"]["jobs"]["finalize"]
    assert fin["needs"] == list(runflow.JOBS)  # the jobs runflow.unfinished reads
    # seen live: GitHub found no macOS machine, and failure() || cancelled() skipped this job
    assert fin["if"] == "always() && needs.commit.result != 'success'"
    assert fin["runs-on"] == "ubuntu-latest"
    used = {uses(s) for s in fin["steps"] if "uses" in s}
    assert used == {"actions/checkout", "astral-sh/setup-uv"}  # no artifact is touched
    runs = [s.get("run", "") for s in fin["steps"]]
    assert any("pyq_registry finalize" in r for r in runs)
    results = {f"PYQ_RESULT_{j.upper()}": f"${{{{ needs.{j}.result }}}}" for j in fin["needs"]}
    for s in fin["steps"]:  # the PYQ_* inputs come from the workflow's env:
        env = dict(s.get("env") or {})
        env.pop("GITHUB_TOKEN", None)
        assert env in ({}, results)  # what happened, from needs.<job>.result


def test_intake_prepares_pushes_then_applies(wfs):
    st = wfs["intake.yml"]["jobs"]["intake"]["steps"]
    runs = [s.get("run", "") for s in st]
    i_prep = next(i for i, r in enumerate(runs) if "pyq_registry intake " in r)
    i_push = next(i for i, r in enumerate(runs) if "push-with-retry.sh" in r)
    i_apply = next(i for i, r in enumerate(runs) if "pyq_registry intake-apply" in r)
    assert i_prep < i_push < i_apply


def test_scheduler_reaps_then_schedules(wfs):
    runs = [s.get("run", "") for s in wfs["scheduler.yml"]["jobs"]["schedule"]["steps"]]
    reap = next(i for i, r in enumerate(runs) if "pyq_registry reap" in r)
    sched = next(i for i, r in enumerate(runs) if "pyq_registry schedule" in r)
    assert reap < sched


# ------------------------------------------------------------------ scripts and data


def _lf_only(path: Path) -> bool:
    return b"\r" not in path.read_bytes()


@pytest.mark.parametrize("path", SCRIPTS, ids=lambda p: p.name)
def test_shell_scripts_are_strict(path: Path):
    text = path.read_text(encoding="utf-8")
    assert text.startswith("#!/usr/bin/env bash\n")
    assert "set -euo pipefail" in text
    assert _lf_only(path), "shell scripts must have LF line endings"
    bash = shutil.which("bash")
    if bash:
        res = subprocess.run([bash, "-n", str(path)], capture_output=True, text=True, check=False)
        assert res.returncode == 0, res.stderr
    shellcheck = shutil.which("shellcheck")
    if shellcheck:
        res = subprocess.run([shellcheck, str(path)], capture_output=True, text=True, check=False)
        assert res.returncode == 0, res.stdout


# ------------------------------------------------------------------ regressions


def test_in_flight_window_covers_the_run_workflow(wfs):
    """A dispatch counts as in flight at least as long as run.yml's job timeouts add up to."""
    jobs_ = wfs["run.yml"]["jobs"]
    total = sum(int(j["timeout-minutes"]) for j in jobs_.values())
    window = runflow.in_flight_window(CFG)
    assert window.total_seconds() / 60 >= total
    assert jobs_["compare"]["timeout-minutes"] == runflow.COMPARE_MINUTES
    assert jobs_["commit"]["timeout-minutes"] == runflow.COMMIT_MINUTES
    three = sum(int(jobs_[j]["timeout-minutes"]) for j in runflow.JOBS)
    assert window.total_seconds() / 60 == three + runflow.IN_FLIGHT_MARGIN_MINUTES


@pytest.mark.skipif(shutil.which("git") is None or BASH is None, reason="needs git and bash")
def test_a_push_that_lost_a_race_is_rebased_and_pushed(tmp_path):
    """Seen live: two intake runs pushed at once, and the retry's rebase stopped because a
    runner's git knows no identity."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env |= {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GITHUB_TOKEN": "x",
            "HOME": str(tmp_path), "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "user.useConfigOnly", "GIT_CONFIG_VALUE_0": "true"}  # fmt: skip

    ours, commit = tmp_path / "ours", ("-c", "user.name=t", "-c", "user.email=t@example.org",
                                       "commit", "-q", "--allow-empty", "-m")  # fmt: skip

    def git(*args: str) -> str:
        cwd = ours if ours.is_dir() else tmp_path
        done = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
        return done.stdout

    git("init", "-q", "--bare", "-b", "main", "remote")
    git("clone", "-q", "remote", "ours")
    git(*commit, "first")
    git(*commit, "their record")
    git("push", "-q", "origin", "HEAD:refs/heads/main")
    git("reset", "-q", "--hard", "HEAD~1")  # as if someone else had pushed it
    git(*commit, "our record")
    done = subprocess.run([BASH, PUSH.as_posix(), "main"], cwd=ours, env=env,
                          capture_output=True, text=True, timeout=60)  # fmt: skip
    assert done.returncode == 0, done.stderr
    log = git("log", "--format=%s", "--reverse", "origin/main")
    assert log.splitlines() == ["first", "their record", "our record"]
