"""The commit command: validate a run record, place its files, never overwrite one."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

import numpy as np
import pytest
from pyq_registry import comments, commit, schedule, schema
from pyq_registry.commit import PlaceResult, place, status_comment
from pyq_registry.config import load
from pyq_registry.state import load_history, pending_path
from pyquivalent.frame import Frame
from pyquivalent.record import extract_tables
from pyquivalent.summary import format_summary

FIXTURES = Path(__file__).parent / "fixtures" / "records"
CFG = load()
VERDICT_WORDS = ("pass", "fail", "equivalent", "verified")


def record_of(name: str = "fixest") -> dict:
    return json.loads((FIXTURES / name / "record.json").read_text(encoding="utf-8"))


def artifact(tmp_path: Path, name: str = "fixest", mutate=None, subdir: str = "art") -> Path:
    """A copy of a fixture artifact (record.json + envs/), optionally with the record changed."""
    dest = tmp_path / subdir
    shutil.copytree(FIXTURES / name, dest)
    if mutate is not None:
        record = json.loads((dest / "record.json").read_text(encoding="utf-8"))
        mutate(record)
        (dest / "record.json").write_text(json.dumps(record), encoding="utf-8")
    return dest


def do_place(art: Path, repo: Path, **kw) -> PlaceResult:
    rec = json.loads((art / "record.json").read_text(encoding="utf-8"))
    return place(
        art,
        repo,
        submission_id=rec["submission"]["id"],
        run_id=rec["run"]["id"],
        cfg=CFG,
        **kw,
    )


def record_path(repo: Path, rec: dict) -> Path:
    return commit.record_path(repo, rec["submission"]["id"], rec["run"]["id"])


def env_path(repo: Path, env_hash: str) -> Path:
    return commit.env_path(repo, env_hash.split(":", 1)[1])


# ------------------------------------------------------------------ schema


@pytest.mark.parametrize("name", ["fixest", "ols"])
def test_fixture_records_are_valid(name):
    assert schema.validate_record(record_of(name)) == []


def test_rejects_nan_tokens(tmp_path):
    text = (FIXTURES / "fixest" / "record.json").read_text(encoding="utf-8")
    for token in ("NaN", "Infinity", "-Infinity"):
        bad = text.replace('"digits":14.603398322821917', f'"digits":{token}', 1)
        assert bad != text
        with pytest.raises(ValueError, match="not allowed"):
            schema.parse_json(bad)
    art = artifact(tmp_path)
    (art / "record.json").write_text(bad, encoding="utf-8")
    res = do_place(art, tmp_path / "repo")
    assert not res.paths and not res.published
    assert any("-Infinity" in p for p in res.problems)
    assert not (tmp_path / "repo").exists() or not list((tmp_path / "repo").rglob("*.json"))


def test_rejects_overflowing_number():
    rec = record_of()
    rec["sizes"][0]["agreement"]["headline"]["digits"] = float("inf")
    assert any("non-finite" in p for p in schema.validate_record(rec))
    assert schema.parse_json('{"a": 1e999}')["a"] == float("inf")  # parses; the walk refuses it


@pytest.mark.parametrize("version", [1, 3, "2", True, None])
def test_requires_record_version_2(version):
    rec = record_of()
    rec["record_version"] = version
    assert any("record_version" in p for p in schema.validate_record(rec))


def test_required_keys_and_types():
    for key in ("submission", "run", "machine", "sides", "sizes", "envs"):
        rec = record_of()
        del rec[key]
        assert any(key in p for p in schema.validate_record(rec)), key
    rec = record_of()
    rec["sizes"] = {"not": "a list"}
    assert any("sizes" in p for p in schema.validate_record(rec))
    rec = record_of()
    del rec["run"]["integrity"]
    assert any("run.integrity" in p for p in schema.validate_record(rec))
    rec = record_of()
    rec["sizes"][0]["outcomes"] = "oops"
    assert any("outcomes" in p for p in schema.validate_record(rec))
    assert schema.validate_record([1]) == ["record: must be a JSON object"]


@pytest.mark.parametrize("bad", [[10**400], [-5], ["x"], [True], [1.5], "x", list(range(5000))])
def test_extract_times_must_be_plausible(bad):
    # they come from the harness's stdout, which the side's own code can write to
    for where in ("sides", "speed"):
        rec = record_of()
        rec["sizes"][0][where]["a"]["extract_ns"] = bad
        assert any(f"{where}.a.extract_ns" in p for p in schema.validate_record(rec)), where
    rec = record_of()
    rec["sizes"][0]["sides"]["a"]["extract_ns"] = [0, 2_000_000]
    rec["sizes"][0]["speed"]["a"]["extract_ns"] = []
    assert schema.validate_record(rec) == []


@pytest.mark.parametrize("bad", [None, [10**400], [-5], ["x"], [True], "x", [1.5] * 100_001])
def test_times_per_call_must_be_plausible(bad):
    rec = record_of()
    rec["sizes"][0]["speed"]["b"]["per_call_ns"] = bad
    assert any("speed.b.per_call_ns" in p for p in schema.validate_record(rec))


@pytest.mark.parametrize("bad", ["Inf", "x", True, None, [1]])
def test_digits_are_a_number_or_minus_infinity(bad):
    rec = record_of()
    head = rec["sizes"][0]["agreement"]["headline"]
    head["digits"] = "-inf"
    assert schema.validate_record(rec) == []
    head["digits"] = bad
    assert any("agreement.headline" in p for p in schema.validate_record(rec))


def test_an_agreement_has_its_counts_and_its_gaps():
    rec = record_of()
    rec["sizes"][0]["agreement"]["values"]["compared"] = -1
    del rec["sizes"][1]["agreement"]["not_comparable"]
    problems = schema.validate_record(rec)
    assert any("sizes[0].agreement.values" in p for p in problems)
    assert any("sizes[1].agreement.not_comparable" in p for p in problems)
    rec["sizes"][0]["agreement"] = rec["sizes"][1]["agreement"] = None  # nothing to compare
    assert schema.validate_record(rec) == []


def test_text_must_be_valid_unicode_and_packages_a_list():
    half = chr(0xD800)  # half of a surrogate pair: JSON can hold it, UTF-8 cannot
    for change in ({"title": half}, {half: 1}):
        rec = record_of()
        rec["submission"].update(change)
        assert schema.validate_record(rec), change
    rec = record_of()
    rec["sides"]["b"]["resolved"] = 5
    assert any("sides.b.resolved" in p for p in schema.validate_record(rec))


def test_extra_keys_are_allowed():
    rec = record_of()
    rec["future_key"] = {"x": 1}
    rec["run"]["future"] = "ok"
    rec["sizes"][0]["future"] = [1]
    assert schema.validate_record(rec) == []


@pytest.mark.parametrize("value", ["trusted", "", None, 3])
def test_rejects_unknown_integrity(value):
    rec = record_of()
    rec["run"]["integrity"] = value
    assert any("integrity" in p for p in schema.validate_record(rec))


@pytest.mark.parametrize("level", ["isolated-users", "shared-user", "local"])
def test_known_integrity_levels_validate(level):
    rec = record_of()
    rec["run"]["integrity"] = level
    assert schema.validate_record(rec) == []


def test_string_lengths_are_capped():
    rec = record_of()
    rec["submission"]["title"] = "x" * 501
    assert any("title" in p for p in schema.validate_record(rec))
    rec = record_of()
    rec["sides"]["a"]["code"] = "x" * (schema.MAX_STRING + 1)
    assert any("string of" in p for p in schema.validate_record(rec))
    rec = record_of()
    rec["sizes"][0]["sides"]["a"]["log_tail"] = "x" * 5000
    assert any("log_tail" in p for p in schema.validate_record(rec))


def test_extracts_are_capped():
    rec = record_of()
    side = next(iter(rec["sizes"][0]["extracts"]))
    table = next(iter(rec["sizes"][0]["extracts"][side]))
    rec["sizes"][0]["extracts"][side][table]["rows"] = [[1]] * 1001
    assert any("rows" in p for p in schema.validate_record(rec))


def test_an_extract_the_engine_cut_to_its_byte_cap_is_accepted():
    """Both measure compact JSON: an extract the engine cut to fit is never over the cap here."""
    rng = np.random.default_rng(1)
    wide = Frame.from_dict("t", {f"c{i}": rng.normal(size=1000) for i in range(15)})
    cut = extract_tables(
        {"t": wide}, max_rows=schema.EXTRACT_MAX_ROWS, max_bytes=schema.EXTRACT_MAX_BYTES
    )
    assert cut["t"]["truncated"] and len(cut["t"]["rows"]) > 500
    rec = record_of()
    rec["sizes"][0]["extracts"] = {"a": cut}
    assert schema.validate_record(rec) == []


def test_a_malformed_agreement_is_a_problem_not_a_crash():
    rec = record_of()
    rec["sizes"][0]["agreement"] = [1]
    assert any("agreement" in p for p in schema.validate_record(rec))


def test_unsafe_ids_are_rejected():
    for bad in ("../x", "a/b", "a\\b", "", ".hidden", "a.meta", "x.y", "x" * 101):
        rec = record_of()
        rec["run"]["id"] = bad
        assert any("run.id" in p for p in schema.validate_record(rec)), bad
        rec = record_of()
        rec["submission"]["id"] = bad
        assert any("submission.id" in p for p in schema.validate_record(rec)), bad


def test_size_over_row_limit():
    rec = record_of()
    assert schema.validate_record(rec, max_rows=1000)  # fixest has a 10000 and a 100000 size
    assert schema.validate_record(rec, max_rows=1_000_000) == []


# ------------------------------------------------------------------ place


def test_valid_record_placed(tmp_path):
    art, repo = artifact(tmp_path), tmp_path / "repo"
    rec = record_of()
    res = do_place(art, repo)
    assert res.problems == [] and res.published is True
    assert "differ by at most" in res.comment and "{site_url}" in res.comment
    rpath = record_path(repo, rec)
    assert rpath in res.paths and rpath.read_bytes() == (art / "record.json").read_bytes()
    assert rpath.parent.parent.name == "fb"  # sharded by the first two characters
    for x in ("a", "b"):
        placed = env_path(repo, rec["envs"][x])
        assert placed in res.paths
        hex_part = rec["envs"][x].split(":", 1)[1]
        assert placed.read_bytes() == (art / "envs" / f"{hex_part}.json").read_bytes()
    assert len(res.paths) == 3
    hist = load_history(repo)
    assert [r.run_id for r in hist[rec["submission"]["id"]]] == [rec["run"]["id"]]


def test_commit_never_overwrites(tmp_path):
    repo = tmp_path / "repo"
    rec = record_of()
    first = do_place(artifact(tmp_path), repo)
    assert first.problems == []
    rpath = record_path(repo, rec)
    before = rpath.read_bytes()
    # The same run id again, with a changed record: refused, nothing touched.
    other = artifact(tmp_path, subdir="other", mutate=lambda r: r["sizes"].pop())
    res = do_place(other, repo)
    assert res.paths == [] and not res.published
    assert any("already committed" in p for p in res.problems)
    assert rpath.read_bytes() == before
    # The same artifact again is refused too.
    assert any(
        "already committed" in p
        for p in do_place(artifact(tmp_path, subdir="again"), repo).problems
    )


def test_commit_refuses_a_run_already_pending_or_tombstoned(tmp_path):
    repo = tmp_path / "repo"
    rec = record_of()
    p = pending_path(repo, rec["submission"]["id"], rec["run"]["id"])
    p.parent.mkdir(parents=True)
    p.write_text("{}", encoding="utf-8")
    assert any("already committed" in x for x in do_place(artifact(tmp_path), repo).problems)
    repo2 = tmp_path / "repo2"
    (repo2 / "tombstones").mkdir(parents=True)
    (repo2 / "tombstones" / f"{rec['run']['id']}.json").write_text("{}", encoding="utf-8")
    res = do_place(artifact(tmp_path, subdir="art2"), repo2)
    assert any("withdrawn" in x for x in res.problems) and not res.paths


def test_exclusive_create_even_when_the_check_is_raced(tmp_path, monkeypatch):
    """A record appearing between the check and the write still is not overwritten."""
    repo = tmp_path / "repo"
    rec = record_of()
    rpath = record_path(repo, rec)
    real = commit._free

    def racing(path):
        ok = real(path)
        if path == rpath:  # someone else commits right after our check
            rpath.parent.mkdir(parents=True, exist_ok=True)
            rpath.write_text("theirs", encoding="utf-8")
        return ok

    monkeypatch.setattr(commit, "_free", racing)
    res = do_place(artifact(tmp_path), repo)
    assert any("already committed" in p for p in res.problems)
    assert rpath.read_text(encoding="utf-8") == "theirs"


def test_rejects_oversized(tmp_path, monkeypatch):
    art = artifact(tmp_path)
    with open(art / "record.json", "ab") as f:
        f.truncate(commit.MAX_RECORD_BYTES + 1)
    res = do_place_raw(art, tmp_path / "repo")
    assert any("record.json" in p and "limit" in p for p in res.problems)
    assert not res.paths and not (tmp_path / "repo").exists()
    # Total size: counts every file in the artifact, raw data included.
    art2 = artifact(tmp_path, subdir="art2")
    monkeypatch.setattr(commit, "MAX_TOTAL_BYTES", 100_000)
    (art2 / "raw").mkdir()
    (art2 / "raw" / "big.bin").write_bytes(b"\0" * 100_000)
    res = do_place(art2, tmp_path / "repo2")
    assert any("artifact" in p and "limit" in p for p in res.problems)
    # An oversized environment manifest.
    art3 = artifact(tmp_path, subdir="art3")
    monkeypatch.setattr(commit, "MAX_TOTAL_BYTES", 60 * 2**20)
    monkeypatch.setattr(commit, "MAX_ENV_BYTES", 100)
    assert any("limit" in p for p in do_place(art3, tmp_path / "repo3").problems)


def test_missing_or_bad_files(tmp_path):
    art = artifact(tmp_path)
    (art / "record.json").unlink()
    assert do_place_raw(art, tmp_path / "r").problems
    art = artifact(tmp_path, subdir="b")
    rec = record_of()
    (art / "envs" / f"{rec['envs']['a'].split(':')[1]}.json").unlink()
    res = do_place(art, tmp_path / "r2")
    assert any("manifest" in p and "missing" in p for p in res.problems)
    art = artifact(tmp_path, subdir="c")
    (art / "envs" / ("0" * 64 + ".json")).write_text("{}", encoding="utf-8")
    assert any("not referenced" in p for p in do_place(art, tmp_path / "r3").problems)
    art = artifact(tmp_path, subdir="d")
    (art / "record.json").write_text("{not json", encoding="utf-8")
    assert any("not valid JSON" in p for p in do_place_raw(art, tmp_path / "r4").problems)
    assert not (tmp_path / "r4").exists()


def do_place_raw(art: Path, repo: Path) -> PlaceResult:
    return place(art, repo, submission_id="1", run_id="r", cfg=CFG)


def test_unsafe_ids_are_refused(tmp_path):
    art = artifact(tmp_path)
    res = place(art, tmp_path / "r", submission_id="../..", run_id="../x", cfg=CFG)
    assert res.problems and not res.paths and not (tmp_path / "r").exists()


@pytest.mark.skipif(not hasattr(Path, "symlink_to"), reason="no symlinks")
def test_symlinked_files_are_refused(tmp_path):
    art = artifact(tmp_path)
    secret = tmp_path / "secret.json"
    secret.write_text("{}", encoding="utf-8")
    (art / "record.json").unlink()
    try:
        (art / "record.json").symlink_to(secret)
    except OSError:
        pytest.skip("cannot create symlinks here")
    res = do_place_raw(art, tmp_path / "r")
    assert any("record.json is a link" in p for p in res.problems) and not res.paths


def test_env_manifest_dedup(tmp_path):
    repo = tmp_path / "repo"
    first = do_place(artifact(tmp_path), repo)
    assert first.problems == []
    rec = record_of()
    stamp = {env_path(repo, rec["envs"][x]): env_path(repo, rec["envs"][x]).stat().st_mtime_ns
             for x in ("a", "b")}  # fmt: skip

    def new_run(r):  # another run: its own run id and its own idempotency key
        r["run"].update(id="20261217T040222Z-aaaaaa", idempotency_key="k2")

    res = do_place(artifact(tmp_path, subdir="second", mutate=new_run), repo)
    assert res.problems == [] and res.published
    assert len(res.paths) == 1  # only the record: both manifests were already there
    for p, t in stamp.items():
        assert p.stat().st_mtime_ns == t
    # A committed file that does not hash to its name is corrupt: a problem, nothing written.
    env_path(repo, rec["envs"]["b"]).write_text('{"broken": true}', encoding="utf-8")
    res = do_place(
        artifact(
            tmp_path,
            subdir="fourth",
            mutate=lambda r: r["run"].update(id="r4", idempotency_key="k4"),
        ),
        repo,
    )
    assert any("corrupt" in p for p in res.problems) and res.paths == []


def failing(r):
    r["sizes"][0]["outcomes"] = ["could_not_install"]
    r["sizes"][0]["sides"]["a"]["status"] = "install_failed"


def test_pending_on_first_install_failure(tmp_path):
    repo = tmp_path / "repo"
    rec = record_of()
    res = do_place(artifact(tmp_path, mutate=failing), repo)
    assert res.problems == [] and res.published is False
    pending = pending_path(repo, rec["submission"]["id"], rec["run"]["id"])
    assert pending in res.paths and pending.exists()
    assert not (repo / "records").exists()
    # Environment manifests are kept for the pending run too.
    assert env_path(repo, rec["envs"]["a"]).exists()
    hist = load_history(repo)[rec["submission"]["id"]]
    assert [r.published for r in hist] == [False]


def test_failure_repeated_on_a_later_day_is_published(tmp_path):
    repo = tmp_path / "repo"
    sid = record_of()["submission"]["id"]

    def day(n: int, run_id: str):
        def mutate(r):
            failing(r)
            r["run"]["id"] = run_id
            fin = r["run"]["finished"]  # 2026-12-16T04:13:19Z
            r["run"]["finished"] = fin.replace("12-16", f"12-{16 + n}")
            r["run"]["idempotency_key"] = f"sha256:{n:064x}"

        return mutate

    first = do_place(artifact(tmp_path, subdir="d0", mutate=day(0, "run-day0")), repo)
    second = do_place(artifact(tmp_path, subdir="d1", mutate=day(1, "run-day1")), repo)
    assert first.published is False and second.published is True
    assert (repo / "records" / sid[:2] / sid / "run-day1.json").exists()
    # A second failure on the first day has no earlier day to repeat, so it stays pending.
    third = do_place(artifact(tmp_path, subdir="d0b", mutate=day(0, "run-day0b")), repo)
    assert third.published is False


def test_rerun_sidecar(tmp_path):
    repo = tmp_path / "repo"
    rec = record_of()

    def trigger(kind):
        return lambda r: r["run"].update(trigger=kind)

    res = do_place(artifact(tmp_path, mutate=trigger("rerun")), repo, request=7)
    assert res.problems == []
    meta = record_path(repo, rec).with_name(f"{rec['run']['id']}.meta.json")
    assert json.loads(meta.read_text(encoding="utf-8")) == {"request": 7}
    assert meta in res.paths
    served = load_history(repo)[rec["submission"]["id"]][0]
    assert served.request == "7" and served.trigger == "rerun"
    # A pending run's sidecar sits next to the pending record.
    repo2 = tmp_path / "repo2"

    def hist_fail(r):
        failing(r)
        r["run"]["trigger"] = "rerun"

    res = do_place(artifact(tmp_path, subdir="h", mutate=hist_fail), repo2, request="12")
    meta2 = pending_path(repo2, rec["submission"]["id"], rec["run"]["id"]).with_name(
        f"{rec['run']['id']}.meta.json"
    )
    assert json.loads(meta2.read_text(encoding="utf-8")) == {"request": "12"}
    assert not res.published
    # Other triggers write no sidecar, whatever request is passed; reruns must name one.
    repo3 = tmp_path / "repo3"
    res = do_place(artifact(tmp_path, subdir="s", mutate=trigger("scheduled")), repo3, request=3)
    assert not list(repo3.rglob("*.meta.json")) and res.problems == []
    res = do_place(artifact(tmp_path, subdir="n", mutate=trigger("rerun")), tmp_path / "repo4")
    assert any("request" in p for p in res.problems)
    assert not (tmp_path / "repo4").exists()


def test_sidecar_left_by_an_interrupted_commit_does_not_block_a_retry(tmp_path):
    repo = tmp_path / "repo"
    rec = record_of()
    rpath = record_path(repo, rec)
    rpath.parent.mkdir(parents=True)
    meta = rpath.with_name(f"{rec['run']['id']}.meta.json")
    meta.write_text(json.dumps({"request": 7}), encoding="utf-8")
    art = artifact(tmp_path, mutate=lambda r: r["run"].update(trigger="rerun"))
    assert do_place(art, repo, request=7).problems == []
    assert rpath.exists()
    art = artifact(tmp_path, subdir="x", mutate=lambda r: r["run"].update(trigger="rerun", id="y"))
    meta2 = record_path(repo, {"submission": rec["submission"], "run": {"id": "y"}})
    meta2.with_name("y.meta.json").write_text(json.dumps({"request": 8}), encoding="utf-8")
    assert any("sidecar" in p for p in do_place(art, repo, request=7).problems)


# ------------------------------------------------------------------ status comment


def test_status_comment_no_verdict_words():
    for name in ("fixest", "ols"):
        text = status_comment(record_of(name))
        for word in VERDICT_WORDS:
            assert word not in text.lower(), (word, text)
    # Even with outcomes and a bad status in the record.
    rec = record_of()
    rec["sizes"][0]["outcomes"] = ["both_errored", "could_not_install", "values_not_comparable"]
    rec["sizes"][0]["sides"]["a"]["status"] = "install_failed"
    text = status_comment(rec)
    for word in VERDICT_WORDS:
        assert word not in text.lower(), (word, text)


def test_status_comment_is_the_engines_report():
    rec = record_of()
    text = status_comment(rec)
    assert text.startswith("```text\n" + format_summary(rec) + "\n```\n")
    assert text.endswith("Full record: {site_url}/s/fb5ed7e6d8bf6285/\n")
    assert "0.000001%" in text and "12.4 ± 0.7 ms" in text and "8 of 12" in text
    assert "conf_low" in text and "only returned by B" in text


def test_a_report_cannot_leave_its_code_block():
    rec = record_of()
    rec["submission"]["title"] = "`" * 50
    rec["sides"]["a"]["resolved"] = [{"name": "x\n```\n<script>@everyone</script>", "version": "1"}]
    text = status_comment(rec)
    assert text.count("`") == 6 and text.index("@everyone") < text.rindex("```")


# What once came out as a marker: "<!--" and "-->" removed from the middle leave another.
NESTED = "<!<!---- {} ---->>"


@pytest.mark.parametrize("shape", ["<!-- {} -->", NESTED])
def test_a_title_cannot_forge_a_marker(shape):
    """The scheduler reads markers in every comment of the bot, this one included."""
    dispatch = f"pyq-dispatch key={'a' * 64} trigger=new os=linux request=- date=x run=y"
    forged = ["/pyq-os:linux", "/pyq-results", "pyq-os:a", dispatch, "pyq-final key=k run=r"]
    rec = record_of()
    rec["submission"]["title"] = " ".join(shape.format(m) for m in forged) + " @someone"
    body = comments.MARKER + "\n"
    for os_name in ("linux", "windows", "linux"):  # a second update rereads the first
        body = comments.with_os_results(body, os_name, status_comment(rec))
    assert schedule.posted([{"body": body}]) == [] and schedule.FINAL_PREFIX not in body
    assert body.count("<!--") == 1 + 2 + 2 * 2  # the comment's, the block's and two sections'
    outside = re.sub(r"```text\n.*?\n```", "", body, flags=re.DOTALL)
    assert "@someone" not in outside and body.count("@someone") == 2


def test_a_long_report_is_cut_at_a_line(monkeypatch):
    monkeypatch.setattr(commit, "REPORT_MAX", 500)
    rec = record_of()
    lines = status_comment(rec).splitlines()
    assert lines[0] == "```text" and lines[-3] == "```"
    assert lines[-4] == "… (cut here; the full record has the rest)"
    shown = lines[1:-4]
    assert shown == format_summary(rec).splitlines()[: len(shown)]
    assert 400 < len("\n".join(shown)) <= 500


def test_os_results_replace_the_block_only():
    body = "\n".join(
        [comments.MARKER, comments.RESULTS_OPEN, "old", comments.RESULTS_CLOSE, "",
         comments.rerun_block(["r1"])]
    )  # fmt: skip
    out = comments.with_os_results(body, "linux", "NEW RESULTS")
    assert "NEW RESULTS" in out and "old" not in out
    assert out.count(comments.RESULTS_OPEN) == 1 and comments.rerun_block(["r1"]) in out
    assert out.startswith(comments.MARKER)
    # With no results block yet, one is appended; a second call replaces the system's section.
    bare = comments.with_os_results(comments.MARKER + "\ntext", "linux", "ONE")
    assert comments.RESULTS_OPEN in bare and "text" in bare
    again = comments.with_os_results(bare, "linux", "TWO")
    assert "TWO" in again and "ONE" not in again and again.count(comments.RESULTS_OPEN) == 1


# ------------------------------------------------------------------ fix round 1


def test_forged_manifest_name_is_refused(tmp_path):
    """A manifest whose content does not hash to its name cannot poison that hash."""
    rec = record_of()
    hex_a = rec["envs"]["a"].split(":")[1]
    art = artifact(tmp_path)
    forged = art / "envs" / f"{hex_a}.json"
    manifest = json.loads(forged.read_text(encoding="utf-8"))
    manifest["language_version"] = "0.0.0"
    forged.write_text(json.dumps(manifest), encoding="utf-8")
    repo = tmp_path / "repo"
    res = do_place(art, repo)
    assert any("does not match its hash" in p and hex_a[:12] in p for p in res.problems)
    assert res.paths == [] and not repo.exists()


def test_dotted_ids_cannot_collide_with_sidecars(tmp_path):
    art = artifact(tmp_path)
    for sid, rid in (("fb5ed7e6d8bf6285", "20261216T040222Z-105dea.meta"), ("a.b", "x")):
        res = place(art, tmp_path / "r", submission_id=sid, run_id=rid, cfg=CFG)
        assert res.problems and not res.paths
    assert not (tmp_path / "r").exists()
    rec = record_of()
    rec["run"]["id"] = "20261216T040222Z-105dea.meta"
    assert any("run.id" in p for p in schema.validate_record(rec))


def test_status_comment_survives_hostile_numbers_and_shapes():
    said = "The results could not be summarised.\n"
    rec = record_of()
    rec["sizes"][0]["agreement"]["headline"]["digits"] = "x"
    assert status_comment(rec) == said
    rec = record_of()
    rec["sizes"][0]["agreement"]["values"] = {"compared": 10**5000, "on_a": 1, "on_b": 1}
    assert status_comment(rec) == said  # more digits than Python writes out
    for sizes in ([None, 7], [{"sides": 3, "speed": "x", "agreement": [], "outcomes": 5}], 3):
        rec["sizes"] = sizes
        assert status_comment(rec)
    assert status_comment({"submission": {}}) == said  # not even a record: still no raise


# ------------------------------------------------------------------ regressions


def test_a_committed_key_is_refused_under_any_run_id(tmp_path):
    """Finding 2: a run that outlived the in-flight window may have been dispatched again
    under the same key; only the first record of a key is kept, published or pending."""
    repo = tmp_path / "repo"
    rec = record_of()
    assert do_place(artifact(tmp_path), repo).problems == []
    again = artifact(tmp_path, subdir="again", mutate=lambda r: r["run"].update(id="other-run"))
    res = do_place(again, repo)
    assert any("idempotency key" in p and "already committed" in p for p in res.problems)
    assert res.paths == []
    assert not record_path(
        repo, {"submission": rec["submission"], "run": {"id": "other-run"}}
    ).exists()
    # the same for a key held back in pending/
    repo2 = tmp_path / "repo2"
    assert do_place(artifact(tmp_path, subdir="p", mutate=failing), repo2).published is False
    twin = artifact(tmp_path, subdir="p2", mutate=lambda r: (failing(r), r["run"].update(id="p2")))
    res = do_place(twin, repo2)
    assert any("already committed" in p for p in res.problems) and res.paths == []


def test_base_and_rerun_failures_do_not_reproduce_each_other(tmp_path):
    """Finding 4: the commit job gives the failure policy the run's request, so a failure of
    the base submission and a failure of a /rerun request never count as one repeating."""

    def day(n, rid, trigger="new"):
        def mutate(r):
            failing(r)
            r["run"].update(id=rid, trigger=trigger, idempotency_key=f"key-{rid}")
            r["run"]["finished"] = r["run"]["finished"].replace("12-16", f"12-{16 + n}")

        return mutate

    repo = tmp_path / "repo"
    base0 = do_place(artifact(tmp_path, subdir="b0", mutate=day(0, "base0")), repo)
    hist1 = do_place(
        artifact(tmp_path, subdir="h1", mutate=day(1, "hist1", "rerun")), repo, request="2"
    )
    assert base0.published is False and hist1.published is False  # not a repeat of base0
    other = do_place(
        artifact(tmp_path, subdir="h2", mutate=day(2, "hist2", "rerun")), repo, request="3"
    )
    assert other.published is False  # request 3 does not repeat request 2
    again = do_place(
        artifact(tmp_path, subdir="h3", mutate=day(3, "hist3", "rerun")), repo, request="2"
    )
    assert again.published is True  # request 2 failed the same way on an earlier day
    retry = do_place(artifact(tmp_path, subdir="b4", mutate=day(4, "base4", "retry")), repo)
    assert retry.published is True  # the base submission's own earlier failure (base0)
    # and the other way round: a held-back rerun does not make a base failure a repeat
    repo2 = tmp_path / "repo2"
    do_place(artifact(tmp_path, subdir="x0", mutate=day(0, "x0", "rerun")), repo2, request="1")
    base = do_place(artifact(tmp_path, subdir="x1", mutate=day(1, "x1")), repo2)
    assert base.published is False


@pytest.mark.parametrize("bad", ["x", [1], [None], ["w" * 501], [f"w{i}" for i in range(21)]])
def test_side_warnings_must_be_plausible(bad):
    # warning texts come from the harness's stdout, which the side's own code can write to
    rec = record_of()
    rec["sizes"][0]["sides"]["a"]["warnings"] = bad
    assert any("sides.a.warnings" in p for p in schema.validate_record(rec))


def test_side_warnings_and_their_cap():
    rec = record_of()
    rec["sizes"][0]["sides"]["a"]["warnings"] = ["UserWarning: x", "w" * 500]
    rec["sizes"][0]["sides"]["a"]["warnings_capped"] = True
    assert schema.validate_record(rec) == []  # absent in older records, and that's fine too
    rec["sizes"][0]["sides"]["a"]["warnings_capped"] = "yes"
    assert any("sides.a.warnings_capped" in p for p in schema.validate_record(rec))
