"""The static site: built from real acceptance records plus synthetic ones with nulls."""

from __future__ import annotations

import copy
import html
import json
import re
import shutil
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pyq_registry.site import build
from pyquivalent.summary import format_summary

FIX = Path(__file__).parent / "fixtures" / "records"
NOW = datetime(2026, 12, 17, 9, 0, tzinfo=UTC)
SITE_URL = "https://example.test/registry"
BANNED = re.compile(r"\b(pass|passed|passes|fail|failed|fails|equivalent|verified)\b", re.I)
SCRIPT = "<script>alert(1)</script>"


def load(name: str) -> dict:
    return json.loads((FIX / name / "record.json").read_text(encoding="utf-8"))


def put_record(repo: Path, rec: dict, *, snapshot: dict | None = None) -> str:
    sid, run_id = rec["submission"]["id"], rec["run"]["id"]
    path = repo / "records" / sid[:2] / sid / f"{run_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(rec), encoding="utf-8")
    if snapshot is not None:
        (repo / "submissions").mkdir(exist_ok=True)
        (repo / "submissions" / f"{sid}.json").write_text(json.dumps(snapshot), encoding="utf-8")
    return run_id


def put_envs(repo: Path, name: str) -> None:
    for f in (FIX / name / "envs").glob("*.json"):
        dest = repo / "envs" / f.name[:2] / f.name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(f, dest)


def variant(name: str, *, sid: str, run: str, finished: str, **edits) -> dict:
    rec = copy.deepcopy(load(name))
    rec["submission"]["id"] = sid
    rec["run"]["id"] = run
    rec["run"]["finished"] = finished
    for k, v in edits.items():
        rec[k] = v
    return rec


def fixture_repo(r: Path) -> Path:
    for name in ("fixest", "ols"):
        put_record(r, load(name))
        put_envs(r, name)
    return r


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    return fixture_repo(tmp_path / "repo")


def built(repo: Path, tmp_path: Path) -> Path:
    out = tmp_path / "site"
    build(repo, out, site_url=SITE_URL, now=NOW)
    return out


@pytest.fixture(scope="module")
def site(tmp_path_factory) -> Path:
    """The site of the two fixture records, built once for the tests that only read it."""
    tmp = tmp_path_factory.mktemp("default")
    return built(fixture_repo(tmp / "repo"), tmp)


def text(out: Path, rel: str) -> str:
    return (out / rel).read_text(encoding="utf-8")


def all_pages(out: Path) -> list[Path]:
    return [
        p for p in out.rglob("*") if p.is_file() and p.suffix in (".html", ".json", ".js", ".css")
    ]


def test_build_creates_pages(repo: Path, tmp_path: Path) -> None:
    out = tmp_path / "site"
    report = build(repo, out, site_url=SITE_URL, now=NOW)
    fx, ols = load("fixest"), load("ols")
    for rel in (
        "index.html",
        "search-index.json",
        "data/runs.json",
        "howto/index.html",
        "static/style.css",
        "static/search.js",
        f"r/{fx['run']['id']}/index.html",
        f"r/{ols['run']['id']}/index.html",
        f"r/{ols['run']['id']}/record.json",
        f"s/{fx['submission']['id']}/index.html",
        "pairs/fixest--pyfixest/index.html",
        "packages/fixest/index.html",
        "badges/fixest--pyfixest.json",
    ):
        assert (out / rel).is_file(), rel
    assert report.pages == len(list(out.rglob("index.html")))
    assert "Search" in text(out, "index.html")
    run_page = text(out, f"r/{fx['run']['id']}/index.html")
    assert html.escape(format_summary(fx, lines_max=50)) in run_page
    assert "12th Gen Intel" in run_page and "12.4 ± 0.7 ms" in run_page
    assert "8 of 12" in run_page and "only returned by B" in run_page
    assert json.loads(text(out, f"r/{fx['run']['id']}/record.json")) == fx
    # the submission's page opens with the report of its latest run on each system
    sub_page = text(out, f"s/{fx['submission']['id']}/index.html")
    assert "<h2>Result on Windows</h2>" in sub_page
    assert html.escape(format_summary(fx)) in sub_page


def test_no_external_assets(site: Path) -> None:
    for p in site.rglob("*.html"):
        page = re.sub(r"<a [^>]*>", "", p.read_text(encoding="utf-8"))  # links are no assets
        refs = re.findall(r'(?:src|href)="([^"]+)"', page)
        assert not [r for r in refs if re.match(r"(?:https?:)?//", r)], p


def hostile(repo: Path) -> dict:
    rec = variant(
        "fixest", sid="777", run="20261217T000000Z-aaaaaa", finished="2026-12-17T00:00:00Z"
    )
    snap = copy.deepcopy(rec["submission"]["normalized"])
    snap["title"] = f"T {SCRIPT}"
    snap["description"] = f"D {SCRIPT}"
    snap["a"]["packages"] = [f"{SCRIPT}pkg"]
    snap["a"]["code"] = f"x <- 1 # {SCRIPT}"
    snap["id"] = "777"
    rec["submission"]["title"] = snap["title"]
    rec["sides"]["a"]["packages"] = snap["a"]["packages"]
    rec["sides"]["a"]["resolved"] = [
        {"name": f"{SCRIPT}pkg", "version": f"1{SCRIPT}", "source": "x", "sha": None}
    ]
    rec["sizes"][0]["extracts"]["worst_rows"][0]["rows"][0]["key"] = [SCRIPT]
    rec["sizes"][0]["extracts"]["a"]["result"]["rows"][0][0] = SCRIPT
    rec["sizes"][0]["outcomes"] = [SCRIPT]
    put_record(repo, rec, snapshot=snap)
    return rec


def test_escaping_and_no_verdict_words(repo: Path, tmp_path: Path) -> None:
    rec = hostile(repo)
    out = built(repo, tmp_path)
    sink = [p for p in out.rglob("*.html")]
    assert sink
    for p in sink:
        assert "<script>alert" not in p.read_text(encoding="utf-8"), p
    for p in all_pages(out):
        body = p.read_text(encoding="utf-8")
        assert not BANNED.search(body), (p, BANNED.search(body))
    sub = text(out, "s/777/index.html")
    assert "T &lt;script&gt;alert(1)&lt;/script&gt;" in sub
    assert "D &lt;script&gt;" in sub
    run_page = text(out, f"r/{rec['run']['id']}/index.html")
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in run_page
    # the package name is a path component: it must be sanitised
    for p in (out / "packages").iterdir():
        assert re.fullmatch(r"[A-Za-z0-9._-]+", p.name)
    # JSON stays data: it is not HTML but must round-trip
    assert json.loads(text(out, "search-index.json"))


def test_nulls_render(repo: Path, tmp_path: Path) -> None:
    rec = variant(
        "fixest", sid="888", run="20261217T010000Z-bbbbbb", finished="2026-12-17T01:00:00Z"
    )
    size = rec["sizes"][0]
    size["agreement"].update(headline=None, tables=[])  # only text or p-values compared
    size["extracts"]["worst_rows"] = []
    size2 = rec["sizes"][1]
    size2["agreement"]["headline"] = None
    size2["agreement"]["values"].update(compared=0, identical=0)
    size2["speed"] = None
    rec["sizes"].append(
        {**copy.deepcopy(size2), "size": 1000000, "agreement": None, "alignment": None,
         "outcomes": ["could_not_install"], "extracts": None, "input_check": None}
    )  # fmt: skip
    rec["machine"]["cpu_model"] = None
    put_record(repo, rec)
    out = built(repo, tmp_path)
    page = text(out, "r/20261217T010000Z-bbbbbb/index.html")
    assert "text or p-values only" in page and "not compared" in page
    assert "not measured" in page and "could not install" in page
    pair = text(out, "pairs/fixest--pyfixest/index.html")
    row = [r for r in pair.split("<tr") if "20261217T010000Z-bbbbbb" in r]
    assert row and all('class="mark">—<' in r for r in row)
    assert 'class="mark">✓<' in pair  # real runs still marked at the default threshold of 8
    runs = json.loads(text(out, "data/runs.json"))
    r = next(x for x in runs if x["run_id"] == "20261217T010000Z-bbbbbb")
    assert r["cpu_model"] is None and r["sizes"][0]["digits"] is None
    assert r["sizes"][1]["per_call_ns"] == {"a": None, "b": None}
    assert r["sizes"][1]["differ_by_at_most"] == "not compared"
    assert r["sizes"][2]["compared"] is None and r["sizes"][2]["not_comparable"] is True
    assert r["sizes"][2]["outcomes"] == ["could_not_install"]
    badge = json.loads(text(out, "badges/fixest--pyfixest.json"))
    assert badge["message"] == (
        "2/5 sizes ≥ 8 digits · 3 without digits · 2 with values not comparable"
        " · across 2 submissions · 2026-12-17"
    )


def test_an_infinite_difference_is_the_largest(repo: Path, tmp_path: Path) -> None:
    rec = variant(
        "fixest", sid="889", run="20261217T020000Z-cccccc", finished="2026-12-17T02:00:00Z"
    )
    rec["sizes"].pop()
    size = rec["sizes"][0]
    size["agreement"]["headline"]["digits"] = "-inf"
    col = size["agreement"]["tables"][0]["columns"][1]
    col["worst"], col["cells"]["infinite_difference"] = "-inf", 1
    worst = next(w for w in size["extracts"]["worst_rows"] if w["column"] == "std_error")
    worst["rows"][0].update(b="inf", digits="-inf")
    put_record(repo, rec)
    out = built(repo, tmp_path)
    page = text(out, "r/20261217T020000Z-cccccc/index.html")
    assert "Inf" in page and "<td>-Inf</td>" in page
    pair = text(out, "pairs/fixest--pyfixest/index.html")
    assert re.search(r'<tr data-digits="-Infinity">.*?<td>Inf</td><td class="mark">✗<', pair)
    run = next(x for x in json.loads(text(out, "data/runs.json")) if x["submission_id"] == "889")
    assert run["sizes"][0]["digits"] == "-inf" and run["sizes"][0]["differ_by_at_most"] == "Inf"
    idx = next(x for x in json.loads(text(out, "search-index.json")) if x["url"] == "s/889/")
    assert idx["latest"] == ["10,000 rows: Inf, 8 of 12 values compared"]
    badge = json.loads(text(out, "badges/fixest--pyfixest.json"))
    assert badge["message"].startswith("2/3 sizes ≥ 8 digits · 3 with values not comparable")


def test_badge_json_schema(site: Path) -> None:
    badge = json.loads(text(site, "badges/fixest--pyfixest.json"))
    assert set(badge) == {"schemaVersion", "label", "message", "color"}
    assert badge["schemaVersion"] == 1 and badge["color"] == "informational"
    assert badge["label"] == "fixest ↔ pyfixest"
    assert badge["message"] == (
        "2/2 sizes ≥ 8 digits · 2 with values not comparable · across 1 submission · 2026-12-16"
    )


def test_pending_hidden(repo: Path, tmp_path: Path) -> None:
    rec = variant(
        "fixest", sid="891", run="20261217T040000Z-eeeeee", finished="2026-12-17T04:00:00Z"
    )
    p = repo / "pending" / "891" / "20261217T040000Z-eeeeee.json"
    p.parent.mkdir(parents=True)
    p.write_text(json.dumps(rec), encoding="utf-8")
    out = built(repo, tmp_path)
    assert not (out / "r" / "20261217T040000Z-eeeeee").exists()


def test_search_index_fields(site: Path) -> None:
    idx = json.loads(text(site, "search-index.json"))
    assert len(idx) == 2
    fx = next(e for e in idx if e["title"] == "fixest vs pyfixest")
    assert set(fx) == {
        "title", "packages", "functions", "url", "latest", "latest_date",
    }  # fmt: skip
    assert {"fixest", "pyfixest", "broom"} <= set(fx["packages"])
    assert "feols" in fx["functions"] and "tidy" in fx["functions"]
    assert fx["url"] == f"s/{load('fixest')['submission']['id']}/"
    assert fx["latest"] == [
        "10,000 rows: 0.000001%, 8 of 12 values compared",
        "100,000 rows: 0.000001%, 8 of 12 values compared",
    ]
    ols = next(e for e in idx if e is not fx)
    assert ols["latest"] == ["1,000 rows: 0.000001%"]  # everything was compared
    assert "e.latest" in text(site, "static/search.js")
    assert fx["latest_date"] == "2026-12-16"


def test_staleness(repo: Path, tmp_path: Path) -> None:
    newer = variant(
        "fixest", sid="893", run="20261217T060000Z-111111", finished="2026-12-17T06:00:00Z"
    )
    for r in newer["sides"]["b"]["resolved"]:
        if r["name"] == "pyfixest":
            r["version"] = "0.71.0"
    put_record(repo, newer)
    out = built(repo, tmp_path)
    pair = text(out, "pairs/fixest--pyfixest/index.html")
    assert "newer version seen: pyfixest 0.71.0" in pair
    assert "Last checked 2026-12-17" in pair
    # the run that is newest has nothing newer to show
    page = text(out, "s/893/index.html")
    assert "newer version seen" not in page


def test_threshold_markup_and_no_staleness_without_newer(site: Path) -> None:
    pair = text(site, "pairs/fixest--pyfixest/index.html")
    assert '<option value="8" selected>8</option>' in pair
    assert 'data-digits="14.6034"' in pair and "threshold.js" in pair
    assert text(site, "static/threshold.js").count("data-digits") == 1
    assert "newer version seen" not in pair


def test_variation_link(repo: Path, tmp_path: Path) -> None:
    base = load("fixest")
    child = variant(
        "fixest", sid="900", run="20261217T070000Z-222222", finished="2026-12-17T07:00:00Z"
    )
    snap = copy.deepcopy(child["submission"]["normalized"])
    snap["variation_of"] = base["submission"]["id"]
    put_record(repo, child, snapshot=snap)
    out = built(repo, tmp_path)
    assert f"../{base['submission']['id']}/" in text(out, "s/900/index.html")
    assert "../900/" in text(out, f"s/{base['submission']['id']}/index.html")


def test_howto_snippets(site: Path, repo: Path, tmp_path: Path) -> None:
    page = text(site, "howto/index.html")
    assert f"{SITE_URL}/data/runs.json" in page
    assert "jsonlite" in page and "urllib" in page
    out2 = tmp_path / "bare"
    build(repo, out2, site_url="", now=NOW)
    assert "{site_url}/data/runs.json" in text(out2, "howto/index.html")


def test_cli_site(repo: Path, tmp_path: Path) -> None:
    from pyq_registry.__main__ import main

    out = tmp_path / "cli"
    assert main(["site", "--repo", str(repo), "--out", str(out), "--site-url", SITE_URL]) == 0
    assert (out / "index.html").is_file()


def test_escaping_in_page_text(repo: Path, tmp_path: Path) -> None:
    name = "q\"x&y'z"
    esc = "q&quot;x&amp;y&#x27;z"
    rec = variant(
        "fixest", sid="778", run="20261217T000100Z-abcdef", finished="2026-12-17T00:01:00Z"
    )
    snap = copy.deepcopy(rec["submission"]["normalized"])
    snap["a"]["packages"] = [name]
    rec["sides"]["a"]["resolved"] = [{"name": name, "version": "1<b>", "source": "x", "sha": None}]
    rec["sizes"][0]["extracts"]["worst_rows"][0]["rows"][0]["key"] = ["<i>term</i>"]
    put_record(repo, rec, snapshot=snap)
    out = built(repo, tmp_path)
    pair_dirs = [p for p in (out / "pairs").iterdir() if "x" in p.name and "q" in p.name]
    assert len(pair_dirs) == 1 and re.fullmatch(r"[A-Za-z0-9._-]+", pair_dirs[0].name)
    pair = (pair_dirs[0] / "index.html").read_text(encoding="utf-8")
    assert f"<h1>pyfixest ↔ {esc}</h1>" in pair and name not in pair
    pkg_dirs = [p for p in (out / "packages").iterdir() if p.name.startswith("q_x_y_z")]
    assert pkg_dirs and f"<h1>{esc}</h1>" in (pkg_dirs[0] / "index.html").read_text(
        encoding="utf-8"
    )
    run = text(out, "r/20261217T000100Z-abcdef/index.html")
    assert "&lt;i&gt;term&lt;/i&gt;" in run and "<i>term</i>" not in run
    assert "1&lt;b&gt;" in run and "<b>" not in run


def test_rebuild_hides_a_tombstoned_run(repo: Path, tmp_path: Path) -> None:
    out = built(repo, tmp_path)
    run = load("ols")["run"]["id"]
    assert (out / "r" / run / "index.html").is_file()
    (repo / "tombstones").mkdir()
    (repo / "tombstones" / f"{run}.json").write_text("{}", encoding="utf-8")
    build(repo, out, site_url=SITE_URL, now=NOW)
    assert not (out / "r" / run).exists()
    assert not (out / "badges" / "numpy--r.json").exists()
    assert (out / ".pyq-site").is_file()
    assert run not in text(out, "data/runs.json")
    assert run not in "".join(p.read_text(encoding="utf-8") for p in out.rglob("*.html"))
    assert not (out / "pairs" / "numpy--r").exists()


def test_refuses_foreign_directory(repo: Path, tmp_path: Path) -> None:
    out = tmp_path / "precious"
    out.mkdir()
    (out / "notes.txt").write_text("keep", encoding="utf-8")
    with pytest.raises(ValueError, match="previous site build"):
        build(repo, out, site_url=SITE_URL, now=NOW)
    assert (out / "notes.txt").read_text(encoding="utf-8") == "keep"
    empty = tmp_path / "empty"
    empty.mkdir()
    build(repo, empty, site_url=SITE_URL, now=NOW)  # an empty directory is fine


def test_submissions_without_live_run_are_not_exposed(repo: Path, tmp_path: Path) -> None:
    secret = "queued-only-secret-title"
    snap = copy.deepcopy(load("fixest")["submission"]["normalized"])
    snap.update(title=secret, description="queued-only-description", id="950")
    snap["a"]["packages"] = ["queuedpkg"]
    (repo / "submissions").mkdir(exist_ok=True)
    (repo / "submissions" / "950.json").write_text(json.dumps(snap), encoding="utf-8")
    # a submission whose only run is tombstoned
    dead = variant(
        "fixest", sid="951", run="20261217T080000Z-333333", finished="2026-12-17T08:00:00Z"
    )
    dsnap = copy.deepcopy(snap)
    dsnap.update(title="tombstoned-only-title", id="951")
    put_record(repo, dead, snapshot=dsnap)
    (repo / "tombstones").mkdir()
    (repo / "tombstones" / "20261217T080000Z-333333.json").write_text("{}", encoding="utf-8")
    out = built(repo, tmp_path)
    assert not (out / "s" / "950").exists() and not (out / "s" / "951").exists()
    everything = "".join(p.read_text(encoding="utf-8") for p in all_pages(out))
    for needle in (secret, "queued-only-description", "queuedpkg", "tombstoned-only-title"):
        assert needle not in everything
    assert not (out / "packages" / "queuedpkg").exists()


def test_prerelease_is_older_than_its_release() -> None:
    from pyq_registry.site.model import version_key

    assert version_key("0.71.0rc1") < version_key("0.71.0")
    assert not version_key("0.71.0") < version_key("0.71.0rc1")
    assert version_key("9" * 5000) is None  # Python refuses to read so long a number


def test_pinned_submissions_get_no_stale_note(tmp_path: Path) -> None:
    repo = tmp_path / "r"
    newer = variant(
        "fixest", sid="971", run="20261217T110000Z-666666", finished="2026-12-17T11:00:00Z"
    )
    for r in newer["sides"]["b"]["resolved"]:
        if r["name"] == "pyfixest":
            r["version"] = "0.71.0"
    put_record(repo, newer)
    old = load("fixest")
    snap = copy.deepcopy(old["submission"]["normalized"])
    snap["b"]["packages"] = ["pyfixest==0.70.1"]
    put_record(repo, old, snapshot=snap)
    page = text(built(repo, tmp_path), "pairs/fixest--pyfixest/index.html")
    assert "newer version seen" not in page
    sub_page = text(tmp_path / "site", f"s/{old['submission']['id']}/index.html")
    assert "newer version seen" not in sub_page


def test_slugs_do_not_collide() -> None:
    from pyq_registry.site.model import slug

    assert slug("fixest") == "fixest"
    a, b = slug("a/b"), slug("a b")
    assert a != b and re.fullmatch(r"[A-Za-z0-9._-]+", a + b)
    assert slug("..") not in ("", ".", "..")


def test_malformed_sections_do_not_crash(repo: Path, tmp_path: Path) -> None:
    rec = variant(
        "fixest", sid="980", run="20261217T120000Z-777777", finished="2026-12-17T12:00:00Z"
    )
    rec["sizes"][0]["extracts"] = {
        "a": {"result": {"columns": 5, "rows": [1, [2]]}},
        "worst_rows": 7,
    }
    rec["sizes"][0]["input_check"] = {"differences": [{"side": None, "fields": 3}], "matched": 1}
    rec["sizes"][1]["agreement"]["tables"] = [{"columns": [{"worst": "x"}], "table": []}, 5]
    rec["sizes"].append({"size": 7, "agreement": {"values": {"compared": "x"}}})
    put_record(repo, rec)
    out = tmp_path / "site"
    report = build(repo, out, site_url=SITE_URL, now=NOW)
    assert (out / "r" / "20261217T120000Z-777777" / "index.html").is_file()
    assert any("skipped" in w for w in report.warnings)


def test_pair_uses_first_package_of_each_side_and_ignores_side_order(
    repo: Path, tmp_path: Path
) -> None:
    out = built(repo, tmp_path)
    assert (out / "pairs" / "fixest--pyfixest" / "index.html").is_file()  # broom is a helper
    assert not (out / "pairs" / "broom--pyfixest").exists()
    # the same comparison with the sides swapped lands on the same page
    rec = variant(
        "fixest", sid="990", run="20261217T130000Z-888888", finished="2026-12-17T13:00:00Z"
    )
    snap = copy.deepcopy(rec["submission"]["normalized"])
    snap["a"], snap["b"] = snap["b"], snap["a"]
    put_record(repo, rec, snapshot=snap)
    out2 = tmp_path / "out2"
    build(repo, out2, site_url=SITE_URL, now=NOW)
    assert sorted(p.name for p in (out2 / "pairs").iterdir()) == ["fixest--pyfixest", "numpy--r"]
    page = text(out2, "pairs/fixest--pyfixest/index.html")
    assert "s/990/" in page and "fb5ed7e6d8bf6285" in page


# ------------------------------------------------------------------ regressions


def _with_trigger(rec: dict, trigger: str) -> dict:
    rec["run"]["trigger"] = trigger
    return rec


def test_noise_runs_stay_on_their_own_page(repo: Path, tmp_path: Path) -> None:
    """M1: the weekly A-vs-A runs are listed on noise/ (date, CPU, both sides' times) and
    appear in no pair, package, badge, search entry or latest-runs list."""
    rec = variant("ols", sid="noise", run="20261217T042300-linux-0a0a0a",
                  finished="2026-12-17T04:30:00Z")  # fmt: skip
    _with_trigger(rec, "noise")
    rec["sizes"][0]["speed"] = {
        "a": {"per_call_ns": [6.0e6, 6.1e6, 6.2e6]}, "b": {"per_call_ns": [6.1e6, 6.2e6, 6.3e6]}
    }  # fmt: skip
    put_record(repo, rec)
    out = built(repo, tmp_path)
    noise = text(out, "noise/index.html")
    assert "<td>6.10 ± 0.10 ms</td><td>6.20 ± 0.10 ms</td><td>yes</td>" in noise
    assert "2026-12-17" in noise
    assert "12th Gen Intel" in noise and "../r/20261217T042300-linux-0a0a0a/" in noise
    assert (out / "r" / "20261217T042300-linux-0a0a0a" / "index.html").is_file()
    assert 'href="../../noise/"' in text(out, "r/20261217T042300-linux-0a0a0a/index.html")
    assert not (out / "s" / "noise").exists()
    elsewhere = [p for p in all_pages(out) if p.parts[-2:-1] != ("noise",)
                 and "r" not in p.relative_to(out).parts[:1] and p.name != "runs.json"]  # fmt: skip
    for p in elsewhere:
        assert "0a0a0a" not in p.read_text(encoding="utf-8"), p
    assert not (out / "pairs" / "numpy--numpy").exists()
    assert 'href="noise/"' in text(out, "index.html")


def test_run_page_shows_the_integrity_note(repo: Path, tmp_path: Path) -> None:
    """M7: the note stamp writes (why a run is shared-user) is on the run page."""
    rec = variant("fixest", sid="995", run="20261217T160000Z-999999",
                  finished="2026-12-17T16:00:00Z")  # fmt: skip
    rec["run"]["integrity"] = "shared-user"
    rec["run"]["integrity_note"] = "single shared user: <b>x</b>"
    put_record(repo, rec)
    page = text(built(repo, tmp_path), "r/20261217T160000Z-999999/index.html")
    assert "<dt>integrity note</dt><dd>single shared user: &lt;b&gt;x&lt;/b&gt;</dd>" in page


def test_run_page_says_when_the_wanted_r_did_not_run(repo: Path, tmp_path: Path) -> None:
    rec = variant("fixest", sid="994", run="20261217T150000Z-999998",
                  finished="2026-12-17T15:00:00Z")  # fmt: skip
    rec["sides"]["a"].update(language_version="4.4.3", resolved_r="4.3", resolved_r_fallback=True)
    rec["sides"]["b"].update(resolved_r="<b>", resolved_r_fallback=False)
    put_record(repo, rec)
    page = text(built(repo, tmp_path), "r/20261217T150000Z-999998/index.html")
    note = "4.4.3 (R 4.3 was wanted, but is not available here)"
    assert f"<dt>language version</dt><dd>{note}</dd>" in page
    assert "R &lt;b&gt;" not in page and "R <b>" not in page  # shown only on a fallback


def test_malformed_extract_times_and_warnings_never_break_the_build(repo: Path, tmp_path: Path):
    # runners upload records, and a side's own code can write to the harness's stdout
    bad_ns = [[10**400], ["x"], [-5], [True], "x", {"a": 1}]
    bad_warnings = ["x", [1], {"a": 1}, [None], [10**400], [True]]
    for i, (ns, warned) in enumerate(zip(bad_ns, bad_warnings, strict=True)):
        rec = variant("fixest", sid=f"98{i}", run=f"20261217T14{i}000Z-99999{i}",
                      finished=f"2026-12-17T14:{i}0:00Z")  # fmt: skip
        rec["sizes"][0]["sides"]["a"]["extract_ns"] = ns
        rec["sizes"][0]["speed"]["a"]["extract_ns"] = ns
        rec["sizes"][0]["sides"]["a"]["warnings"] = warned
        put_record(repo, rec)
    out = built(repo, tmp_path)
    for i in range(len(bad_ns)):
        assert "<h4>Warnings</h4>" not in text(out, f"r/20261217T14{i}000Z-99999{i}/index.html")


def test_finite_rejects_numbers_too_large_for_a_float() -> None:
    from pyq_registry.site.model import finite

    assert finite(10**400) is None and finite(3) == 3.0


def test_pair_follows_the_subject_and_pages_name_the_helpers(repo: Path, tmp_path: Path) -> None:
    rec = variant("fixest", sid="992", run="20261217T120500Z-999996",
                  finished="2026-12-17T12:05:00Z")  # fmt: skip
    snap = copy.deepcopy(rec["submission"]["normalized"])
    snap["a"]["packages"] = ["broom", "fixest"]  # broom first: only the subject keeps the pair
    snap["a"]["subject"] = "fixest"
    rec["submission"]["normalized"] = snap
    put_record(repo, rec, snapshot=snap)
    out = built(repo, tmp_path)
    assert not (out / "pairs" / "broom--pyfixest").exists()
    page = text(out, "s/992/index.html")
    assert "fixest (+ broom) ↔ pyfixest" in page
    assert "<h3>Side A: fixest (+ broom)</h3>" in page
    assert "<h3>Side B: pyfixest</h3>" in page  # its frame library (pandas) is no helper


# ------------------------------------------------------------------ residuals


def test_pair_links_only_point_at_built_pages(repo: Path, tmp_path: Path) -> None:
    """A submission whose only published run is not current (an unknown trigger in a placed
    record) has no current run, so its pair gets no page; nothing may link to it."""
    rec = variant("fixest", sid="996", run="20261217T170000Z-aaaaa1",
                  finished="2026-12-17T17:00:00Z")  # fmt: skip
    _with_trigger(rec, "unknown")
    snap = copy.deepcopy(rec["submission"]["normalized"])
    snap["a"]["packages"] = ["lonelypkg"]
    put_record(repo, rec, snapshot=snap)
    out = built(repo, tmp_path)
    assert not (out / "pairs" / "lonelypkg--pyfixest").exists()
    page = text(out, "s/996/index.html")
    assert "lonelypkg ↔ pyfixest" in page and "pairs/lonelypkg" not in page
    assert "pairs/lonelypkg" not in text(out, "packages/lonelypkg/index.html")
    for p in out.rglob("*.html"):
        for href in re.findall(r'href="([^"]*pairs/[^"]+)"', p.read_text(encoding="utf-8")):
            target = (p.parent / href / "index.html").resolve()
            assert target.is_file(), (p, href)


def test_labels_are_package_names_not_url_fragments() -> None:
    from pyq_registry.site.model import primary_name, side_label

    git = "git::https://github.com/lrberge/fixest.git"
    assert side_label({"language": "r", "packages": [git], "inferred": ["fixest"]}) == "fixest"
    assert side_label({"language": "r", "packages": [git], "subject": "fixest"}) == "fixest"
    sha = "0123456789abcdef0123456789abcdef01234567"
    url = f"https://codeload.github.com/py-econometrics/pyfixest/tar.gz/{sha}"
    tar = {"language": "python", "frame": "pandas", "inferred": ["pyfixest"], "packages": [url]}
    assert side_label(tar) == "pyfixest"
    named = {"language": "python", "frame": "pandas", "packages": [f"pyfixest @ {url}", "numpy"],
             "inferred": [], "subject": "pyfixest"}  # fmt: skip
    assert side_label(named) == "pyfixest (+ numpy)"
    # Python names are case-insensitive (PEP 503): one pair, however they are written
    assert primary_name({"language": "python", "packages": ["PyFixest==0.30.0"]}) == "pyfixest"
    assert primary_name({"language": "r", "packages": ["MASS"]}) == "MASS"


def test_a_python_sides_frame_library_is_not_its_subject() -> None:
    """pandas sorts before pyfixest, but it is the data's format, not the package under
    test; it is the subject only when the side uses nothing else."""
    from pyq_registry.site.model import primary_name, side_label

    fe = {"language": "python", "packages": [], "inferred": ["pandas", "pyfixest"]}
    assert primary_name(fe) == "pyfixest" and side_label(fe) == "pyfixest"
    alone = {"language": "python", "packages": [], "inferred": ["pandas"]}
    assert primary_name(alone) == "pandas"
    pl = {"language": "python", "frame": "polars", "packages": ["polars", "statsmodels"]}
    assert primary_name(pl) == "statsmodels"
    # an R side has no frame library: its first package stays its subject
    assert (
        primary_name({"language": "r", "packages": [], "inferred": ["data.table", "fixest"]})
        == "data.table"
    )


def test_digits_never_read_negative_zero() -> None:
    from pyq_registry.site.model import one_decimal

    assert one_decimal(-0.03) == "0.0" and one_decimal(-0.2) == "-0.2"
    assert one_decimal(14.56) == "14.6"
    assert one_decimal(float("-inf")) == "-Inf"


def test_run_page_lists_the_sides_warnings(repo: Path, tmp_path: Path) -> None:
    rec = variant("fixest", sid="987", run="20261217T143000Z-999992",
                  finished="2026-12-17T14:30:00Z")  # fmt: skip
    s = rec["sizes"][0]
    s["outcomes"] = [*s["outcomes"], "warned"]
    s["sides"]["b"]["warnings"] = ["ConvergenceWarning: <b>no</b> convergence", "second"]
    s["sides"]["b"]["warnings_capped"] = True
    put_record(repo, rec)
    out = built(repo, tmp_path)
    page = text(out, "r/20261217T143000Z-999992/index.html")
    assert "<h4>Warnings</h4>" in page
    assert "<li>B: ConvergenceWarning: &lt;b&gt;no&lt;/b&gt; convergence</li>" in page
    assert "<li>B: second</li>" in page
    assert "B raised more distinct warnings than are kept" in page
    assert "warned" in page  # the outcome
    plain = text(out, "r/" + load("fixest")["run"]["id"] + "/index.html")
    assert "<h4>Warnings</h4>" not in plain
