"""comments: the results of a submission, one table for all its operating systems."""

from __future__ import annotations

import copy
import json
import re

import pytest
from fakes import FIX
from pyq_registry import comments, schedule, state
from pyquivalent.summary import format_summary, format_systems

VERDICT_WORDS = ("pass", "fail", "equivalent", "verified")
LINK = "https://example.org/s/1/"


def record_of(name: str = "fixest") -> dict:
    path = FIX / "records" / name / "record.json"
    return json.loads(path.read_text(encoding="utf-8"))


def results(rec: dict | None = None) -> str:
    return comments.results({"linux": rec or record_of()}, LINK)


def test_one_table_then_each_full_report_folded():
    a, b = record_of(), copy.deepcopy(record_of())
    b["run"]["finished"] = "2026-12-31T10:00:00Z"
    text = comments.results({"windows": b, "linux": a}, LINK)
    table = format_systems({"linux": a, "windows": b})
    assert text.startswith(f"```text\n{table}\n```\n\n<details><summary>Full report on Linux")
    assert text.index("Full report on Linux") < text.index("Full report on Windows")
    assert text.count(format_summary(a)) == 2 and text.count("<details>") == 2
    assert text.endswith(f"\n\nLast run 31 December 2026 · [Full record]({LINK})")


def test_what_has_not_run_and_what_is_tried_again_is_said():
    text = comments.results(
        {"linux": record_of()}, "", waiting=["windows", "macos"], held=["linux"]
    )
    assert "Still to run: windows, macos." in text
    assert "latest run on linux could not install a package or fetch its data" in text
    assert "later day" in text and "Full record" not in text  # nothing is published: no page
    assert "Still to run" not in results() and "later day" not in results()


def test_a_system_that_cannot_be_summarised_hides_no_other():
    text = comments.results({"linux": record_of(), "macos": {"sizes": 3}}, LINK)
    assert text.startswith(f"```text\n{format_systems({'linux': record_of()})}\n```")
    assert "The results on macos could not be summarised." in text
    assert "Full report on Linux" in text and "Full report on macOS" not in text


def test_no_verdict_words():
    rec = record_of()
    rec["sizes"][0]["outcomes"] = ["both_errored", "could_not_install", "values_not_comparable"]
    rec["sizes"][0]["sides"]["a"]["status"] = "install_failed"
    for text in (results(), results(record_of("ols")), results(rec)):
        assert not [w for w in VERDICT_WORDS if w in text.lower()]


def test_a_report_cannot_leave_its_code_block():
    rec = record_of()
    rec["submission"]["title"] = "`" * 50
    rec["sides"]["a"]["resolved"] = [{"name": "x\n```\n<script>@everyone</script>", "version": "1"}]
    outside = re.sub(r"```text\n.*?\n```", "", results(rec), flags=re.DOTALL)
    assert "`" not in outside and "@everyone" not in outside and "<script>" not in outside


NESTED = "<!<!---- {} ---->>"  # removing the "<!--" and "-->" in the middle would leave a marker


@pytest.mark.parametrize("shape", ["<!-- {} -->", NESTED])
def test_a_record_cannot_forge_a_marker(shape):
    """The scheduler reads markers in every comment of the bot, this one included."""
    dispatch = f"pyq-dispatch key={'a' * 64} trigger=new os=linux request=- date=x run=y"
    forged = ["/pyq-results", dispatch, "pyq-final key=k run=r"]
    rec = record_of()
    rec["submission"]["title"] = " ".join(shape.format(m) for m in forged)
    body = comments.MARKER + "\n"
    for _ in range(2):  # a second update rereads the first
        body = comments.with_results(body, results(rec))
    assert schedule.posted([{"body": body}]) == [] and schedule.FINAL_PREFIX not in body
    assert body.count("<!--") == 1 + 2  # the comment's and the block's


def test_a_long_report_is_cut_at_a_line(monkeypatch):
    monkeypatch.setattr(comments, "REPORT_MAX", 500)
    block = results().split("```text\n")[2].split("\n```")[0].splitlines()
    assert block[-1] == "… (cut here; the full record has the rest)"
    assert block[:-1] == format_summary(record_of()).splitlines()[: len(block) - 1]


def test_results_replace_their_block_only():
    old = "\n".join([comments.MARKER, comments.RESULTS_OPEN, "old", comments.RESULTS_CLOSE, "",
                     comments.rerun_block(["r1"])])  # fmt: skip
    out = comments.with_results(old, "NEW")
    assert "NEW" in out and "old" not in out and comments.rerun_block(["r1"]) in out
    assert out.startswith(comments.MARKER) and out.count(comments.RESULTS_OPEN) == 1
    bare = comments.with_results(comments.MARKER + "\ntext", "ONE")  # no block yet
    assert "text" in bare and "ONE" in bare


def test_hostile_numbers_and_shapes_do_not_raise():
    said = "The results on linux could not be summarised."
    rec = record_of()
    rec["sizes"][0]["agreement"]["headline"]["digits"] = "x"
    assert results(rec).startswith(said)
    rec = record_of()
    rec["sizes"][0]["agreement"]["values"] = {"compared": 10**5000, "on_a": 1, "on_b": 1}
    assert results(rec).startswith(said)  # more digits than Python writes out
    for sizes in ([None, 7], [{"sides": 3, "speed": "x", "agreement": [], "outcomes": 5}], 3):
        rec["sizes"] = sizes
        assert results(rec)
    assert results({"submission": {}}).startswith(said)


def test_a_failure_that_may_pass_does_not_replace_a_good_result(tmp_path):
    """An install failure held back for a day stands in for a result only where there is none."""

    def put(folder: str, os: str, rid: str, day: int) -> None:
        rec = record_of()
        rec["submission"]["id"], rec["machine"]["os"], rec["run"]["id"] = "1", os, rid
        rec["run"]["finished"] = f"2026-12-{day}T10:00:00Z"
        path = tmp_path / folder / f"{rid}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(rec), encoding="utf-8")

    put("records/1/1", "linux", "good", 20)
    put("pending/1", "linux", "bad", 21)
    put("pending/1", "macos", "first", 21)
    put("pending/1", "windows", "old", 19)
    put("records/1/1", "windows", "new", 20)
    latest, held = state.latest_records(state.load_history(tmp_path, "1")["1"])
    assert {os: r["run"]["id"] for os, r in latest.items()} == {
        "linux": "good", "macos": "first", "windows": "new"}  # fmt: skip
    assert sorted(held) == ["linux", "macos"]
