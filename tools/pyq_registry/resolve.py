"""Resolve git references to commit SHAs before a run.

The runner job calls this as its trusted step, before any submitted code runs: a branch or
tag named in a submission becomes the exact commit it pointed to, so the record says what
ran and the install fetches one fixed tarball. The lookup client is injectable; the default
one asks the GitHub REST API (``GITHUB_TOKEN`` is used only if set, for the rate limit).

Forms handled (anything else is left exactly as given and installed as given):

- Python ``name[extras] @ git+https://github.com/owner/repo[.git][@ref][#fragment]`` becomes
  ``name[extras] @ https://codeload.github.com/owner/repo/tar.gz/<sha>[#fragment]``.
- R ``github::owner/repo[/subdir][@ref]`` and ``git::https://github.com/owner/repo[.git][@ref]``
  (each also with pak's ``name=`` prefix) become ``github::owner/repo[/subdir]@<sha>``. pak's
  own form is kept for R because the engine reads an R package's name from its ref, and a
  ``url::`` tarball ref would lose it (the name would then be inferred again from the code
  and pak would see two refs for one package). The codeload tarball of the commit is still
  listed in ``resolved.json``.

A ref that GitHub does not know is left as given and noted (the install then reports it as a
package that could not be installed). A lookup that fails for another reason (rate limit,
outage) raises ``ResolveError``: an infrastructure failure, retried later.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import replace
from pathlib import Path
from typing import Any, Protocol

from pyquivalent.submission import Side, Submission, load_submission, parse_submission

from .schema import safe_id
from .state import dump_json, read_snapshot

DEFAULT_API = "https://api.github.com"
TIMEOUT = 20
NOISE_ID = "noise"
NOISE_FILE = Path("noise") / "avsa.toml"

_FULL_SHA = re.compile(r"[0-9a-f]{40}")
_OWNER = r"(?P<owner>[A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))"
_REPO = r"(?P<repo>[A-Za-z0-9._-]{1,100}?)"
_REF = r"(?P<ref>[A-Za-z0-9][A-Za-z0-9._/-]{0,199})"
_PY_GIT = re.compile(
    r"(?P<name>[A-Za-z0-9][A-Za-z0-9._-]*(?:\[[A-Za-z0-9._,\s-]*\])?)\s*@\s*"
    rf"git\+https://github\.com/{_OWNER}/{_REPO}(?:\.git)?(?:@{_REF})?(?P<frag>#[^\s]*)?"
)
_R_GITHUB = re.compile(
    rf"(?P<pre>[A-Za-z0-9.]+=)?github::{_OWNER}/{_REPO}(?P<sub>(?:/[A-Za-z0-9._-]+)*)"
    rf"(?:@{_REF})?"
)
_R_GIT = re.compile(
    rf"(?P<pre>[A-Za-z0-9.]+=)?git::https://github\.com/{_OWNER}/{_REPO}(?:\.git)?(?:@{_REF})?"
)


class PinMismatch(ValueError):
    """A record names another commit than the one its snapshot pins."""


class ResolveError(RuntimeError):
    """A lookup failed for a reason other than an unknown ref (rate limit, outage)."""


class Refs(Protocol):
    def sha(self, owner: str, repo: str, ref: str | None) -> str | None:
        """The commit ``ref`` (None: the default branch) points to, or None if unknown."""
        ...


def _safe_ref(ref: str | None) -> bool:
    return ref is None or (".." not in ref and not ref.endswith((".", "/", ".lock")))


def _safe_parts(owner: str, repo: str, sub: str = "") -> bool:
    return repo not in (".", "..") and ".." not in sub and not repo.startswith(".")


def tarball(owner: str, repo: str, sha: str) -> str:
    return f"https://codeload.github.com/{owner}/{repo}/tar.gz/{sha}"


class _Lookup:
    """Caches lookups so that one ref is asked for once."""

    def __init__(self, refs: Refs) -> None:
        self.refs = refs
        self.seen: dict[tuple[str, str, str | None], str | None] = {}

    def __call__(self, owner: str, repo: str, ref: str | None) -> str | None:
        if ref is not None and _FULL_SHA.fullmatch(ref):
            return ref
        k = (owner, repo, ref)
        if k not in self.seen:
            sha = self.refs.sha(owner, repo, ref)
            self.seen[k] = sha if sha is not None and _FULL_SHA.fullmatch(sha) else None
        return self.seen[k]


def _parse(ref: str, language: str) -> re.Match[str] | None:
    """The match of a GitHub git ref this module pins, or None (left as given)."""
    r = ref.strip()
    if language == "python":
        m = _PY_GIT.fullmatch(r)
        sub = ""
    else:
        m = _R_GITHUB.fullmatch(r) or _R_GIT.fullmatch(r)
        sub = (m.groupdict().get("sub") or "") if m else ""
    if not m or not _safe_ref(m["ref"]) or not _safe_parts(m["owner"], m["repo"], sub):
        return None
    return m


def _resolve_ref(ref: str, language: str, lookup: _Lookup) -> tuple[str, dict] | None:
    """The resolved ref and its entry, or None when ``ref`` is not a form handled here."""
    m = _parse(ref, language)
    if m is None:
        return None
    sha = lookup(m["owner"], m["repo"], m["ref"])
    if sha is None:
        return ref, {"sha": None, "tarball": None, "note": "not found on GitHub"}
    url = tarball(m["owner"], m["repo"], sha)
    if language == "python":
        return f"{m['name']} @ {url}{m['frag'] or ''}", {"sha": sha, "tarball": url}
    sub = m.groupdict().get("sub") or ""
    new = f"{m['pre'] or ''}github::{m['owner']}/{m['repo']}{sub}@{sha}"
    return new, {"sha": sha, "tarball": url}


def resolve_side(side: Side, refs: Refs | _Lookup, name: str = "a") -> tuple[Side, list[dict]]:
    """``side`` with its GitHub git refs pinned to commits, and one entry per handled ref."""
    lookup = refs if isinstance(refs, _Lookup) else _Lookup(refs)
    packages: list[str] = []
    entries: list[dict] = []
    for ref in side.packages:
        got = _resolve_ref(ref, side.language, lookup)
        if got is None:
            packages.append(ref)
            continue
        new, info = got
        packages.append(new)
        entries.append({"side": name, "ref": ref, "resolved": new, **info})
    return replace(side, packages=tuple(packages)), entries


def resolve_submission(sub: Submission, refs: Refs) -> tuple[Submission, list[dict]]:
    """The submission with both sides resolved (re-parsed, so ``inferred`` stays right)."""
    lookup = _Lookup(refs)
    a, ea = resolve_side(sub.a, lookup, "a")
    b, eb = resolve_side(sub.b, lookup, "b")
    if not ea and not eb:
        return sub, []
    new = parse_submission(replace(sub, a=a, b=b).to_json())
    return new, ea + eb


_ANY_SHA = re.compile(r"(?<![0-9a-f])[0-9a-f]{40}(?![0-9a-f])")


class _Replay:
    """Answers lookups with the commits a record says were pinned."""

    def __init__(self, table: dict[tuple[str, str, str | None], str]) -> None:
        self.table = table

    def sha(self, owner: str, repo: str, ref: str | None) -> str | None:
        return self.table.get((owner, repo, ref))


def pinned_like(snapshot: Submission, normalized: Any) -> Submission:
    """``snapshot`` resolved with the commits the record's packages name, ref by ref (same
    side, same position). The commit job compares its content hash with the record's: equal
    means the record ran exactly the snapshot, with only its git refs pinned to commits (and
    to the repositories the snapshot names). A commit the snapshot pins itself must be the
    one the record names (``PinMismatch``). Which commit a branch pointed to cannot be
    checked afterwards; the trusted resolve step's hash covers that."""
    table: dict[tuple[str, str, str | None], str] = {}
    for name in ("a", "b"):
        side = getattr(snapshot, name)
        ran = normalized.get(name) if isinstance(normalized, dict) else None
        packages = ran.get("packages") if isinstance(ran, dict) else None
        ran_refs = packages if isinstance(packages, list) else []
        # lengths may differ in a forged record: then the hashes differ, which is the check
        for ref, got in zip(side.packages, ran_refs, strict=False):
            m = _parse(ref, side.language)
            hit = _ANY_SHA.search(got) if isinstance(got, str) and m else None
            pins = bool(m and m["ref"] and _FULL_SHA.fullmatch(m["ref"]))
            if pins and (hit is None or hit.group(0) != m["ref"]):
                raise PinMismatch(f"the record changed a commit the snapshot pins ({ref})")
            if m and hit:
                table[(m["owner"], m["repo"], m["ref"])] = hit.group(0)
    return resolve_submission(snapshot, _Replay(table))[0]


# ------------------------------------------------------------------ what a dispatch runs


def load_snapshot(repo: Path, submission_id: str) -> Submission:
    return read_snapshot(repo / "submissions" / f"{submission_id}.json")[1]


def load_dispatched(repo: Path, submission_id: str, request: str | None) -> Submission:
    """The submission a dispatch runs: the noise check, a ``/rerun`` request or the snapshot.

    Raises ValueError for ids that are not plain names (they become paths)."""
    if not safe_id(submission_id):
        raise ValueError("the submission id is not a plain name")
    if request is not None and not request.isdigit():
        raise ValueError("the rerun request is not a number")
    if submission_id == NOISE_ID:
        return load_submission(repo / NOISE_FILE)
    if request is not None:
        path = repo / "submissions" / f"{submission_id}.reruns" / f"{int(request)}.json"
        return parse_submission(json.loads(path.read_text(encoding="utf-8"))["submission"])
    return load_snapshot(repo, submission_id)


# ------------------------------------------------------------------ the default client


class GitHubRefs:
    """Commit lookups through the GitHub REST API (public repositories)."""

    def __init__(self, api: str = DEFAULT_API, token: str | None = None) -> None:
        self.api = api.rstrip("/")
        self._token = token

    def _get(self, path: str, accept: str) -> bytes | None:
        req = urllib.request.Request(self.api + path)
        req.add_header("User-Agent", "pyquivalent-registry")
        req.add_header("Accept", accept)
        if self._token:
            req.add_unredirected_header("Authorization", f"Bearer {self._token}")
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                return resp.read()
        except urllib.error.HTTPError as e:
            if e.code in (404, 409, 422):  # no such repo or ref (409: an empty repository)
                return None
            raise ResolveError(f"GitHub answered HTTP {e.code} for {path}") from None
        except (urllib.error.URLError, OSError) as e:
            raise ResolveError(
                f"GitHub could not be reached for {path}: {type(e).__name__}"
            ) from None

    def sha(self, owner: str, repo: str, ref: str | None) -> str | None:
        base = f"/repos/{urllib.parse.quote(owner, safe='')}/{urllib.parse.quote(repo, safe='')}"
        if ref is None:
            raw = self._get(base, "application/vnd.github+json")
            if raw is None:
                return None
            try:
                ref = str(json.loads(raw)["default_branch"])
            except (ValueError, KeyError, TypeError):
                raise ResolveError(f"unexpected reply for {base}") from None
        raw = self._get(f"{base}/commits/{urllib.parse.quote(ref, safe='')}",
                        "application/vnd.github.sha")  # fmt: skip
        if raw is None:
            return None
        sha = raw.decode("ascii", "replace").strip()
        if not _FULL_SHA.fullmatch(sha):
            raise ResolveError(f"unexpected reply for {base}/commits")
        return sha


def write_outputs(out: Path, sub: Submission, entries: list[dict], meta: dict[str, Any]) -> None:
    """``submission.json`` (what the engine runs) and ``resolved.json`` (what was resolved)."""
    out.mkdir(parents=True, exist_ok=True)
    doc = {**meta, "content_hash": sub.content_hash(), "refs": entries}
    (out / "submission.json").write_text(dump_json(sub.to_json()), encoding="utf-8", newline="\n")
    (out / "resolved.json").write_text(dump_json(doc), encoding="utf-8", newline="\n")
