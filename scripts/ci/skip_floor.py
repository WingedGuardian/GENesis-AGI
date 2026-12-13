#!/usr/bin/env python3
"""Fail when a test newly skips and the change does not explain it (#5025).

WHY. ``check_skip_ceiling.py --ceiling N`` held the suite's skip count to one
hand-kept number on one line of ``ci.yml``. Every PR that added a skip edited that
line, so two such PRs always conflicted, and a raise could certify a test gone
dormant: the number cannot say WHICH test skipped. This compares skip IDS instead.

WHAT IT DOES. ``compare`` reads the junit report of this run and the report of a
qualified base run, and lists every id skipped or xfailed now that was not before.
A new id is EXPLAINED when the change touched its test file: the diff runs from
the base commit actually used, so commits in between count too. Anything else
fails, unless a visible line ``Skip-added: <test file or id>: <reason>`` names
its file or id, in the PR body or in the message of any commit in the window (a
squash merge carries its PR's body, so a skip another PR explained is not charged
to the next PR whose base predates it). A line excuses only what it names, with a
loud warning. In the PR body a line naming no test file and no skipped id is
refused (a skip only the weekly 3.14 run sees is named by its file); in another
commit's message it is ignored with a notice. A changed
``conftest.py`` above the file is named as the likely cause but explains nothing:
``tests/conftest.py`` sits above the whole suite, so letting it explain would
switch the check off for every PR that edits it (the rule ``collected_floor.py``
measured and keeps). Ids no longer skipped are reported only.

BASE. The base must be a PREVIOUS RUN's report: pytest evaluates skipif and xfail
marks at setup, so collecting the base tree yields no skip ids.
``find-base --start`` lists main's ``CI`` push runs back past the 14-day report
retention, walks the first-parent ancestors of the commit the change lands on,
newest first, and takes the first run whose ``test`` job concluded ``success``
and which uploaded a usable ``junit-test-report`` (parsed, no collection or
internal error). The floor runs in its own job, so a base's ``test`` verdict never
includes the floor's own. Its retry ledger (#5024) must show ``missing`` 0: a run
that lost a test result cannot seed the comparison. A run with a skip floor must
have one, since both workflows armed it before any run had a floor; an older run
without one still qualifies.
With ``--require-green-floor`` (main push runs) and for ``--workflow-file``, a run
with a skip floor is a base only when its ``Skip floor seeds a base`` step
succeeded: the floor compared and passed, or found no base at all. A red,
cancelled or API-failed floor seeds nothing.
``find-base --workflow-file`` instead takes the newest earlier run of that workflow
on main whose ``--step`` finished (passed or failed: a failing test does not change
what skipped) and whose head is an ancestor of this one; the weekly 3.14 run uses
it. Finding no base, or failing to read GitHub's API, is a warning and a pass, said
in the summary: the skip axis was not compared (owner ruling, 2026-12-06). Only
"no qualified base in reach" seeds the next base (the bootstrap: every report in
reach expired, or every run there was disqualified), and only on a positive
signal: ``find-base`` writes ``bootstrap=true`` when its search ran to the end,
and ``compare --no-base`` seeds only with ``--bootstrap``. An API failure, a
malformed API answer, a search cut short by its page cap, or a search step that
failed or wrote nothing does not.

IDS. ``classname::name``, or ``name`` alone for a collection skip, whose classname
is empty and whose name is the dotted module. The file is the dotted path with
trailing parts stripped until ``x/y.py`` exists. MEASURED 2026-11-25 on main run
45738719549: 608 skip ids (599 skip, 5 xfail, 4 collection skips), 608 resolved. A
retried test appears twice in junit; the LAST element decides.

EXITS. 0 ok (an accepted ``Skip-added`` included) / 1 unexplained new skip /
2 refused (an unreadable report, this run's report recording a collection or
internal error, a malformed PR-body ``Skip-added`` line, base or no base, or an
unexplained skip whose PR body could not be read). Stdlib only, so the bare
``python3`` the workflow runs needs nothing.
"""

from __future__ import annotations

import argparse
import io
import json
import os
import re
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from collected_floor import _readable_body, _Summary, read_changed, under_changed_conftest  # noqa: E402

TAG = "SKIP-FLOOR"
OK, FAIL, REFUSED = 0, 1, 2
# A leading list marker is allowed: PR bodies are often written as bullets. An
# empty payload still matches: a blank line is malformed, refused like a typo.
_SKIP_ADDED_RE = re.compile(r"^\s*(?:[-*+]\s+)?skip-added\s*:(.*)$", re.IGNORECASE)
#: ci.yml keeps `junit-test-report` for 14 days. The base search reaches back
#: that far (plus a day), so "no base" means every report really expired.
REPORT_RETENTION_DAYS = 14
#: Pages of 100 runs either base search may list before it calls itself
#: incomplete. MEASURED: 169 completed main push runs over 15 days
#: (2026-11-23 to 12-07), so 2 pages cover the horizon; the weekly 3.14
#: workflow had 6 runs in all.
MAX_RUN_PAGES = 10
REPORT = "junit-test-report"
_GH_TIMEOUT_S = 60


def _say(msg: str) -> None:
    print(f"{TAG}: {msg}")


def _refuse(msg: str) -> int:
    print(f"::error::{TAG}: REFUSING — {msg}")
    return REFUSED


def skip_ids(junit: str) -> dict[str, str] | str:
    """{id: dotted path} of every skipped or xfailed test, or why it is unusable."""
    try:
        # S314: both reports are pytest's own --junit-xml output from this repo's
        # CI (this run, or a main run's artifact), as in check_skip_ceiling.py;
        # defusedxml is not a declared dependency.
        root = ET.parse(junit).getroot()  # noqa: S314
    except FileNotFoundError:
        return f"no junit report at {junit}"
    except (OSError, ET.ParseError) as exc:
        return f"junit report at {junit} is unreadable: {type(exc).__name__}: {exc}"
    last: dict[str, tuple[str, bool]] = {}
    for case in root.iter("testcase"):
        cls, name = case.get("classname") or "", case.get("name") or ""
        if not name:
            continue
        nodeid = f"{cls}::{name}" if cls else name
        last[nodeid] = (cls or name, case.find("skipped") is not None)
    if not last:
        return f"junit report at {junit} holds no testcases, so it measures nothing"
    return {nodeid: dotted for nodeid, (dotted, skipped) in last.items() if skipped}


def resolve_file(dotted: str, root: Path) -> str | None:
    """The repo-relative test file a dotted junit path names, or None.

    None also when two files fit (``tests/a.py`` holding ``TestX``, beside a
    helper ``tests/a/TestX.py``): the report carries no file, and editing the
    wrong one must not explain the skip. MEASURED 2026-12-07: 0 of 736 skip ids
    on a real run fit two files."""
    parts = dotted.split(".")
    fits = [
        rel
        for n in range(len(parts), 0, -1)
        if os.path.isfile(root / (rel := "/".join(parts[:n]) + ".py"))
    ]
    return fits[0] if len(fits) == 1 else None


def skip_added_lines(body: str, *, max_body: int | None = -1) -> list[str] | bool:
    """What follows each visible ``Skip-added:``, or False if unscannable.

    ``max_body`` is forwarded to the shared scanner: -1 keeps its PR-body cap,
    ``None`` scans whole (a commit message — a squash subject in front of a
    capped PR body must not spend the body's budget)."""
    visible = _readable_body(body, max_body=max_body)
    if visible is None:
        return False
    return [m.group(1).strip() for m in map(_SKIP_ADDED_RE.match, visible.split("\n")) if m]


def junit_id(target: str) -> str:
    """A pytest node id (``tests/x.py::TestX::test_y``) in the junit form the
    reports use (``tests.x.TestX::test_y``); anything else unchanged, including
    a junit id whose parameter holds ``.py::`` (``tests.x::t[a.py::f]``)."""
    if ".py::" not in target.partition("[")[0]:
        return target
    path, _sep, rest = target.partition(".py::")
    if not rest:
        return target
    # A parametrize value may itself hold "::"; split only before its "[".
    name, bracket, params = rest.partition("[")
    parts = name.split("::")
    parts[-1] += bracket + params
    dotted = ".".join([path.replace("/", "."), *parts[:-1]])
    return f"{dotted}::{parts[-1]}"


def parse_escape(text: str, resolves=lambda target: True) -> tuple[str, str] | None:
    """(target, reason) from ``<test file or id>: <reason>``, or None. An id may
    itself hold ``": "`` (a parametrize value), so every split point is tried, left
    to right, and the first target that ``resolves`` wins; with none, the first
    split is returned for the caller to refuse."""
    first = None
    start = 0
    while (cut := text.find(": ", start)) != -1:
        target, reason = text[:cut].strip().strip("`"), text[cut + 2 :].strip()
        start = cut + 1
        if not target or not reason:
            continue
        target = junit_id(target)
        if resolves(target):
            return target, reason
        first = first or (target, reason)
    return first


def window_messages(path: str) -> list[tuple[str, str]] | str:
    """(sha, message) pairs from ``git log -z --format=%H%n%B``, or why unreadable."""
    try:
        raw = Path(path).read_bytes().decode("utf-8", errors="replace")
    except OSError as exc:
        return f"window messages unreadable: {type(exc).__name__}: {exc}"
    pairs = []
    for record in raw.split("\0"):
        if not record:
            continue
        sha, _, message = record.partition("\n")
        pairs.append((sha.strip(), message))
    return pairs


# ── finding reports ─────────────────────────────────────────────────────────


def _gh(args: list[str]) -> bytes | None:
    try:
        done = subprocess.run(
            ["gh", *args], capture_output=True, timeout=_GH_TIMEOUT_S, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return done.stdout if done.returncode == 0 else None


def _json(raw: bytes | None):
    try:
        return json.loads(raw) if raw is not None else None
    except ValueError:
        return None


class Refusal(str):
    """A find-base outcome that refuses: not an API failure and not "no qualified
    base", the two the owner ruled warn-and-pass."""


class ApiMiss(str):
    """No base because a GitHub API read failed. It warns and passes like "no
    qualified base" (owner ruling), but such a run never seeds a later base: its
    skip set was not compared."""


class _Unreadable(Exception):
    """A GitHub API read failed: said as such, never as "not qualified"."""


def _read(gh, path: str, what: str) -> dict:
    data = _json(gh(["api", path]))
    if not isinstance(data, dict):
        raise _Unreadable(f"could not read {what}")
    return data


def _dicts(data: dict, key: str, what: str) -> list[dict]:
    """``data[key]`` as a list of objects. A missing key or another shape is a
    malformed answer, so it reads as an API miss (seeds nothing), never as an
    empty list, which would read as "no base" and seed."""
    items = data.get(key)
    if not isinstance(items, list) or not all(isinstance(i, dict) for i in items):
        raise _Unreadable(f"could not read {what}: no {key} list")
    return items


def _ledger_missing(repo: str, artifacts: list[dict], gh) -> int | None | str:
    """The newest unexpired retry ledger's ``missing``; None when the run has
    none. An expired ledger cannot be downloaded, so reading it would abort the
    whole search; without one, a run with a floor is passed over (``_take``)."""
    ledgers = [
        a
        for a in artifacts
        if str(a.get("name", "")).startswith("rerun-ledger") and not a.get("expired")
    ]
    if not ledgers:
        return None
    newest = max(ledgers, key=lambda a: a.get("id", 0))
    raw = gh(["api", f"repos/{repo}/actions/artifacts/{newest['id']}/zip"])
    if raw is None:
        raise _Unreadable(f"could not download retry ledger {newest['id']}")
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            data = json.loads(z.read(z.namelist()[0]))
        return int(data["missing"])
    except (zipfile.BadZipFile, IndexError, KeyError, ValueError, TypeError):
        return "unreadable"


def _download_report(repo: str, artifacts: list[dict], out: Path, gh) -> str | None:
    """Write the newest unexpired junit report to ``out``; None, or why not."""
    reports = [a for a in artifacts if a.get("name") == REPORT and not a.get("expired")]
    if not reports:
        return f"no {REPORT}"
    newest = max(reports, key=lambda a: a.get("id", 0))
    raw = gh(["api", f"repos/{repo}/actions/artifacts/{newest['id']}/zip"])
    if raw is None:
        raise _Unreadable(f"could not download {REPORT} {newest['id']}")
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            xmls = [n for n in z.namelist() if n.endswith(".xml")]
            if len(xmls) != 1:
                return f"{REPORT} holds {len(xmls)} xml files, not 1"
            out.write_bytes(z.read(xmls[0]))
    except (zipfile.BadZipFile, OSError):
        return f"{REPORT} unreadable"
    return None


def _whole_page(data: dict, key: str, what: str) -> list[dict]:
    """``data[key]`` when it is the whole list. A page that may hide the rest
    would read a missing ledger, job or step as "before the feature"."""
    items = _dicts(data, key, what)
    total = data.get("total_count", len(items))
    if not isinstance(total, int) or total > len(items) or len(items) >= 100:
        raise _Unreadable(f"{what}: more than one page")
    return items


def _artifacts(repo: str, run_id: int, gh) -> list[dict]:
    path = f"repos/{repo}/actions/runs/{run_id}/artifacts?per_page=100"
    what = f"the artifacts of run {run_id}"
    return _whole_page(_read(gh, path, what), "artifacts", what)


def run_report(
    repo: str, run_id: int, artifact_id: str, out: Path, gh=_gh
) -> tuple[str, bool] | None:
    """This run's own report: None, or (why not, whether an API read failed).

    The test job passes the id of the artifact it uploaded, so the report is the
    one from the attempt whose outcome this run judges. A rerun of the test job
    adds a second artifact of the same name; picking by name could read the
    earlier attempt's skips when the rerun wrote none."""
    if not artifact_id:
        return f"no {REPORT} uploaded by the test job on this attempt", False
    try:
        meta = _read(gh, f"repos/{repo}/actions/artifacts/{artifact_id}", f"artifact {artifact_id}")
        if meta.get("name") != REPORT or (meta.get("workflow_run") or {}).get("id") != run_id:
            return f"artifact {artifact_id} is not this run's {REPORT}", False
        why = _download_report(repo, [meta], out, gh)
    except _Unreadable as exc:
        return str(exc), True
    return (why, False) if why else None


def _qualifies(jobs: list[dict], job: str, step: str | None) -> bool:
    for j in jobs:
        if j.get("name") != job:
            continue
        if step is None:
            return j.get("conclusion") == "success"
        return any(
            s.get("name") == step and s.get("conclusion") in ("success", "failure")
            for s in j.get("steps", [])
        )
    return False


#: Where a run records its own floor verdict: CI's job, the 3.14 job's step.
FLOOR_JOB = "skip-floor"
FLOOR_STEP = "Skip floor"
#: The step after the floor that runs only when the floor compared and passed,
#: or found no base at all (the bootstrap). Its success is the run's own record
#: that its skip set may seed the next comparison.
SEED_STEP = "Skip floor seeds a base"


def _step_ok(job: dict, name: str) -> bool:
    return any(
        s.get("name") == name and s.get("conclusion") == "success" for s in job.get("steps", [])
    )


def _unseeded(jobs: list[dict], job: str, step: str | None) -> bool:
    """True when the run has a skip floor that did not record it may seed a base.

    A run whose floor went red, was cancelled before it judged, or warned and
    passed because the API failed has a skip set nobody compared: as a base, its
    new skip would stop counting as new and clear itself one run later with
    nobody having explained it. A run with no floor (before #5025) qualifies, and
    so does one that found no base at all, or the floor could never restart once
    every older report had expired. Main push runs and the weekly 3.14 run apply
    this; a PR run does not (owner ruling, 2026-12-06): the red stays on main,
    flagged at every merge, and a PR is judged only on its own change."""
    if step is None:
        floor = next((j for j in jobs if j.get("name") == FLOOR_JOB), None)
        return floor is not None and not _step_ok(floor, SEED_STEP)
    for j in jobs:
        if j.get("name") == job:
            has_floor = any(s.get("name") == FLOOR_STEP for s in j.get("steps", []))
            return has_floor and not _step_ok(j, SEED_STEP)
    return False


def report_problem(junit: Path) -> str | None:
    """Why a downloaded base report is no usable skip census, or None.

    A report with a collection error (pytest's testcase with no classname and an
    ``<error>``) or an internal error (``classname="pytest" name="internal"``,
    ``_pytest/junitxml.py`` ``pytest_internalerror``) stopped before it ran the
    whole suite, so its skip set is partial. These are the shapes the report can
    show; the positive record of a whole run is the retry ledger (``_take``)."""
    ids = skip_ids(str(junit))
    if isinstance(ids, str):
        return ids
    root = ET.parse(junit).getroot()  # noqa: S314 - parsed above already, same file
    errors = internal = 0
    for case in root.iter("testcase"):
        if case.find("error") is None:
            continue
        if not case.get("classname"):
            errors += 1
        elif case.get("classname") == "pytest" and case.get("name") == "internal":
            internal += 1
    if internal:
        return "records a pytest internal error, so its skip set is partial"
    return f"records {errors} collection error(s), so its skip set is partial" if errors else None


def _has_floor(jobs: list[dict], job: str, step: str | None) -> bool:
    """Whether the run postdates the skip floor: its floor job, or its floor step."""
    if step is None:
        return any(j.get("name") == FLOOR_JOB for j in jobs)
    return any(
        s.get("name") == FLOOR_STEP
        for j in jobs
        if j.get("name") == job
        for s in j.get("steps", [])
    )


def _jobs(repo: str, run_id: int, gh) -> list[dict]:
    path = f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100"
    what = f"the jobs of run {run_id}"
    jobs = _whole_page(_read(gh, path, what), "jobs", what)
    for j in jobs:
        # MEASURED 2026-12-10: every job carries ``steps``, a skipped one an
        # empty list (19 of 19 on a main run, 9 of 9 skipped jobs on PR runs).
        _dicts(j, "steps", f"{what}, job {j.get('name')!r}")
    return jobs


def _take(
    repo: str, run: dict, out: Path, gh, job: str, step: str | None, *, green_floor: bool = True
) -> str | None:
    """None when ``run`` qualifies and its report is at ``out``; else why not."""
    jobs = _jobs(repo, run["id"], gh)
    if not _qualifies(jobs, job, step):
        return f"{job} job not green" if step is None else f"{job}'s '{step}' step did not finish"
    if green_floor and _unseeded(jobs, job, step):
        return "its own skip floor did not compare and pass"
    arts = _artifacts(repo, run["id"], gh)
    missing = _ledger_missing(repo, arts, gh)
    if missing not in (None, 0):
        return f"retry ledger missing={missing}"
    # A run with a floor postdates both workflows arming the ledger, so its
    # absence means the tests never finished writing it: no proof the run is whole.
    if missing is None and _has_floor(jobs, job, step):
        return "no retry ledger, so nothing shows every collected test reached a result"
    why = _download_report(repo, arts, out, gh)
    if why:
        return why
    # A bad report is skipped like any other unqualified run, so an older good
    # one can still be the base; only this run's own report is refused outright.
    problem = report_problem(out)
    return f"its report: {problem}" if problem else None


def _say_skipped(skipped: list[str]) -> None:
    for line in skipped:
        _say(f"skipped base candidate {line}")


def _validate_run(run: dict, what: str) -> None:
    """A run row carrying the fields base selection reads, or an API miss.

    ``id`` orders and excludes runs, ``head_sha`` indexes/ancestry-checks them
    and ``created_at`` bounds and orders them. A row without one (``{}`` passes
    the list check) would be indexed under an empty SHA, never inspected, and
    the search would report a completed "no base" — which seeds — for a listing
    nobody actually read. A valid empty listing still reads as no base."""
    rid, sha, created = run.get("id"), run.get("head_sha"), run.get("created_at")
    if (
        not isinstance(rid, int)
        or isinstance(rid, bool)
        or not isinstance(sha, str)
        or not sha.strip()
        or not isinstance(created, str)
        or not created.strip()
    ):
        raise _Unreadable(f"could not read {what}: malformed run record {run!r}")


def _list_runs(
    repo: str, gh, workflow_file: str, query: str, what: str, horizon: str = ""
) -> tuple[list[dict], bool]:
    """Completed runs of ``workflow_file`` on main, newest first, and whether the
    listing stopped at its page cap before it ended. It ends at a short page, or
    at a page reaching back past ``horizon`` when one is given. Both base searches
    use it, so a search cut short is always an incomplete search (ApiMiss, which
    seeds nothing), never "no base" (which may seed)."""
    found: list[dict] = []
    for page in range(1, MAX_RUN_PAGES + 1):
        path = (
            f"repos/{repo}/actions/workflows/{workflow_file}/runs"
            f"?{query}&status=completed&per_page=100&page={page}"
        )
        runs = _dicts(
            _read(gh, path, f"page {page} of {what}"), "workflow_runs", f"page {page} of {what}"
        )
        for run in runs:
            _validate_run(run, f"page {page} of {what}")
        found += runs
        oldest = min((str(r.get("created_at") or "") for r in runs), default="")
        if len(runs) < 100 or (horizon and oldest < horizon):
            return found, False
    return found, True


def find_base(
    repo: str,
    start: str,
    out: Path,
    gh=_gh,
    *,
    job: str = "test",
    green_floor: bool = False,
    now: datetime | None = None,
) -> tuple[str, str] | str:
    """(sha, junit path) of the newest qualified CI push run at or before ``start``.

    Bounded by report retention, not by a commit count: main's CI push runs are
    listed once, back past the retention window, and the first-parent ancestors
    of ``start`` are walked newest first against that list. So "no qualified
    base" means no run in reach qualified: its report expired, or every run within
    retention was disqualified (a red test job, a floor that did not seed, a ledger
    with missing tests, a bad report). That is the one case that may seed the next
    base, so the floor restarts. A count bound was reached first: 50 commits is about 3.5 days
    of merges, after which a red floor's skip would have seeded uncharged (review
    round 1). A listing cut off by its page cap is an incomplete search: it warns
    and passes like an API failure, and seeds nothing."""
    log = subprocess.run(
        ["git", "rev-list", "--first-parent", start],
        capture_output=True,
        text=True,
        check=False,
    )
    if log.returncode != 0:
        return Refusal(f"cannot list ancestors of {start}")
    when = now or datetime.now(UTC)
    horizon = (when - timedelta(days=REPORT_RETENTION_DAYS + 1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    skipped: list[str] = []
    try:
        runs, truncated = _list_runs(
            repo, gh, "ci.yml", "branch=main&event=push", "main's CI push runs", horizon
        )
        by_sha: dict[str, list[dict]] = {}
        for run in runs:
            by_sha.setdefault(str(run.get("head_sha", "")), []).append(run)
        for sha in log.stdout.split():
            for run in sorted(by_sha.get(sha, []), key=lambda r: r.get("id", 0), reverse=True):
                why = _take(repo, run, out, gh, job, None, green_floor=green_floor)
                if why:
                    skipped.append(f"{sha[:12]}: {why}")
                    continue
                _say_skipped(skipped)
                return sha, str(out)
    except _Unreadable as exc:
        _say_skipped(skipped)
        return ApiMiss(f"{exc} (GitHub API)")
    _say_skipped(skipped)
    if truncated:
        return ApiMiss(
            f"the search for a base stopped after {MAX_RUN_PAGES} pages of main's CI runs, "
            f"short of the {REPORT_RETENTION_DAYS}-day report retention"
        )
    return (
        f"no qualified main run at or before {start[:12]} within the "
        f"{REPORT_RETENTION_DAYS}-day report retention"
    )


def _rev_resolves(ref: str) -> bool:
    try:
        done = subprocess.run(
            ["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        raise _Unreadable(f"git rev-parse could not run: {exc}") from exc
    return done.returncode == 0


def _is_ancestor(sha: str, head: str) -> bool:
    """True/False for ancestor/not, raising ``_Unreadable`` on a git failure.

    ``merge-base --is-ancestor`` exits 1 for a non-ancestor and 128 for a
    missing ref; only 1 (and 0) are answers. A head that does not resolve is
    this search's own plumbing failing, so it raises — mapping it to "not an
    ancestor" skipped every candidate and finished as "no base", which seeds.
    A candidate sha absent from this (full) checkout is simply not in this
    history, so it is not an ancestor and the search moves on."""
    if not _rev_resolves(head):
        raise _Unreadable(f"git merge-base: head {head!r} does not resolve to a commit")
    if not _rev_resolves(sha):
        return False
    try:
        done = subprocess.run(
            ["git", "merge-base", "--is-ancestor", sha, head], capture_output=True, check=False
        )
    except OSError as exc:
        raise _Unreadable(f"git merge-base --is-ancestor could not run: {exc}") from exc
    if done.returncode == 0:
        return True
    if done.returncode == 1:
        return False
    raise _Unreadable(
        f"git merge-base --is-ancestor {sha[:12]} {head} exited {done.returncode}"
    )


def find_previous(
    repo: str,
    workflow_file: str,
    exclude_run: int,
    head: str,
    out: Path,
    gh=_gh,
    *,
    job: str,
    step: str,
) -> tuple[str, str] | str:
    """(sha, junit path) of the newest earlier qualified run of ``workflow_file``.

    Listed by the same helper as ``find_base``: a listing cut off at its page cap
    is an incomplete search (ApiMiss, seeds nothing). Review round 2: this used to
    read one page of 30 and call the rest "no base", which seeds."""
    skipped: list[str] = []
    truncated = False
    try:
        # Only a run created before this one: a later run at the same commit (a
        # dispatch overlapping the schedule) would hand this run its own skips.
        mine = ""
        if exclude_run:
            me = _read(gh, f"repos/{repo}/actions/runs/{exclude_run}", f"run {exclude_run}")
            mine = str(me.get("created_at") or "")
            if not mine:
                raise _Unreadable(f"run {exclude_run} has no creation time")
        runs, truncated = _list_runs(
            repo, gh, workflow_file, "branch=main", f"the runs of {workflow_file}"
        )
        for run in sorted(runs, key=lambda r: r.get("id", 0), reverse=True):
            sha = str(run.get("head_sha", ""))
            if run.get("id") == exclude_run:
                continue
            if mine and not str(run.get("created_at") or "") < mine:
                skipped.append(f"run {run.get('id')}: not created before this run")
                continue
            if not _is_ancestor(sha, head):
                skipped.append(f"run {run.get('id')}: {sha[:12]} is not an ancestor of this run")
                continue
            why = _take(repo, run, out, gh, job, step)
            if why:
                skipped.append(f"run {run.get('id')} at {sha[:12]}: {why}")
                continue
            _say_skipped(skipped)
            return sha, str(out)
    except _Unreadable as exc:
        _say_skipped(skipped)
        return ApiMiss(f"{exc} (GitHub API)")
    _say_skipped(skipped)
    if truncated:
        return ApiMiss(
            f"the search for a base stopped after {MAX_RUN_PAGES} pages of {workflow_file} runs"
        )
    return f"no qualified earlier run of {workflow_file}"


# ── command line ─────────────────────────────────────────────────────────────


def _emit(path: str | None, text: str) -> None:
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text)


def _ledger_allows_seed(path: str) -> bool:
    """Whether this run's own retry ledger shows every collected test finished.

    A readable ledger with ``missing == 0`` only: an interrupted suite can write
    a readable junit with no collection/internal ``<error>`` (an unnamed
    testcase), so the report alone cannot show the run was whole, while the
    ledger — the positive record — can. Ordinary test failures do not raise
    ``missing``; an early stop does. Unreadable counts as not whole: said, and
    the seed marker is withheld (the next base lookup rejects such a run too)."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        missing = data["missing"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"::warning::{TAG}: retry ledger {path} unreadable ({type(exc).__name__}); seeds nothing")
        return False
    if missing != 0:
        print(f"::warning::{TAG}: retry ledger {path} has missing={missing!r}; seeds nothing")
        return False
    return True


def _may_seed(args) -> bool:
    """The seed marker, gated on this run's ledger when one was supplied.

    Without ``--ledger`` (ci.yml's separate skip-floor job holds no local
    ledger) the marker follows the verdict alone, as before."""
    ledger = getattr(args, "ledger", None)
    return ledger is None or _ledger_allows_seed(ledger)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    rr = sub.add_parser("run-report", help="download this run's own junit report")
    rr.add_argument("--repo", required=True)
    rr.add_argument("--run-id", type=int, required=True)
    rr.add_argument("--artifact-id", default="", help="the test job's uploaded report id")
    rr.add_argument("--out", required=True)
    rr.add_argument("--tests-outcome", default="", help="the test job's test step outcome")
    rr.add_argument("--github-output", default=os.environ.get("GITHUB_OUTPUT"))
    fb = sub.add_parser("find-base", help="pick and download the qualified base report")
    fb.add_argument("--repo", required=True)
    fb.add_argument("--out", required=True, help="where to write the base junit.xml")
    walk = fb.add_mutually_exclusive_group(required=True)
    walk.add_argument("--start", help="CI: the commit the change lands on")
    walk.add_argument("--workflow-file", help="a scheduled workflow: its previous run")
    fb.add_argument("--exclude-run", type=int, default=0, help="this run's id")
    fb.add_argument("--head", default="HEAD", help="the previous run must be its ancestor")
    fb.add_argument("--job", default="test")
    fb.add_argument("--step", help="with --workflow-file: this step must have finished")
    fb.add_argument(
        "--require-green-floor",
        action="store_true",
        help="--start: skip runs whose own skip floor went red (main push runs)",
    )
    fb.add_argument("--github-output", default=os.environ.get("GITHUB_OUTPUT"))
    cp = sub.add_parser("compare", help="compare this run's skip ids with the base's")
    cp.add_argument("head", help="the junit report of this run")
    cp.add_argument("--base", help="the qualified base junit report")
    cp.add_argument("--no-base", metavar="REASON", help="no base could be found; warn and pass")
    cp.add_argument(
        "--bootstrap",
        action="store_true",
        help="with --no-base: find-base completed and said bootstrap=true, so this run "
        "may seed the next base; without it, a run with no base seeds nothing",
    )
    cp.add_argument("--github-output", default=os.environ.get("GITHUB_OUTPUT"))
    cp.add_argument("--changed", help="file: `git diff -z --name-only <base> HEAD`")
    cp.add_argument(
        "--window-messages", help="file: `git log -z --format=%%H%%n%%B` over the window"
    )
    cp.add_argument("--root", default=".", help="the checkout, for resolving test files")
    cp.add_argument(
        "--ledger",
        help="this run's retry ledger (weekly 3.14 job, same checkout): seeds=true only "
        "when it is readable with missing == 0",
    )
    body = cp.add_mutually_exclusive_group()
    body.add_argument("--body-file")
    body.add_argument("--body-unreadable", action="store_true")
    body.add_argument("--no-body", action="store_true")
    cp.add_argument("--summary", default=os.environ.get("GITHUB_STEP_SUMMARY"))
    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="backslashreplace")

    if args.cmd == "run-report":
        got = run_report(args.repo, args.run_id, args.artifact_id, Path(args.out), gh=_gh)
        if got is None:
            _emit(args.github_output, f"junit={args.out}\n")
            return OK
        why, api = got
        if not api and args.tests_outcome in ("success", "failure"):
            # The API answered and the report is not there although the tests ran:
            # the wiring broke (a renamed artifact, a moved path). Passing here
            # would leave this required check green on every run, comparing nothing.
            return _refuse(f"the test step finished ({args.tests_outcome}) but this run's {why}")
        print(f"::warning::{TAG}: this run's {REPORT}: {why}; the skip axis is not compared")
        _emit(args.github_output, f"none=this run's {REPORT}: {why}\n")
        return OK
    if args.cmd == "find-base":
        if args.workflow_file:
            if not args.step:
                parser.error("--workflow-file needs --step")
            got = find_previous(
                args.repo,
                args.workflow_file,
                args.exclude_run,
                args.head,
                Path(args.out),
                gh=_gh,
                job=args.job,
                step=args.step,
            )
        else:
            got = find_base(
                args.repo,
                args.start,
                Path(args.out),
                gh=_gh,
                job=args.job,
                green_floor=args.require_green_floor,
            )
        if isinstance(got, Refusal):
            return _refuse(got)
        if isinstance(got, str):
            print(f"::warning::{TAG}: {got}; the skip axis is not compared on this run")
            _emit(args.github_output, f"none={got}\n")
            if not isinstance(got, ApiMiss):
                # The search ran to its end and no run in reach qualified: the one
                # case that may seed (compare --bootstrap). Said positively, so a
                # step that died, or an output nobody wrote, never seeds.
                _emit(args.github_output, "bootstrap=true\n")
        else:
            _say(f"base run report at {got[0][:12]}")
            _emit(args.github_output, f"base={got[0]}\njunit={got[1]}\n")
        return OK
    return compare(args)


def _is_test_file(target: str, root: Path) -> bool:
    """Whether ``target`` is an existing collected test file under ``root``.

    Collected tests live under ``tests/`` (pyproject ``testpaths``) in a
    ``test_*.py`` / ``*_test.py`` module: an existing non-test file (``README.md``,
    a source module) naming it in a ``Skip-added`` line is not a test file, so
    the line names nothing this check can bind."""
    parts = target.split("/")
    if len(parts) < 2 or parts[0] != "tests" or ".." in parts or not target.endswith(".py"):
        return False
    if not (parts[-1].startswith("test_") or parts[-1].endswith("_test.py")):
        return False
    return os.path.isfile(root / target)


class _Escape:
    """One bound ``Skip-added`` line: it excuses only skips in its file or id."""

    def __init__(self, target: str, reason: str, where: str):
        self.target, self.reason, self.where = target, reason, where

    def covers(self, nodeid: str, file: str | None) -> bool:
        return self.target in (nodeid, file)


def _escapes(args, head: dict[str, str], root: Path) -> list[_Escape] | str:
    """Every bound Skip-added line, or why refused (owner ruling, 2026-12-06).

    A line names ``<test file or id>: <reason>`` and excuses only that. In the PR
    body, a line that does not parse, or names no existing test file and no id
    skipped in this run, is refused: an accept-all line is how a mass skip hides
    (#3338). In another commit's message it is skipped with a notice instead:
    that line was written for its own change, and refusing it here would hold
    every later run red for a line nobody can now edit."""
    sources: list[tuple[str, str, bool]] = []
    if args.body_file:
        try:
            sources.append((Path(args.body_file).read_text(encoding="utf-8"), "the PR body", True))
        except (OSError, ValueError) as exc:
            return f"PR body file unreadable: {type(exc).__name__}: {exc}"
    if args.window_messages:
        pairs = window_messages(args.window_messages)
        if isinstance(pairs, str):
            return pairs
        sources += [(message, f"commit {sha[:12]}", False) for sha, message in pairs]
    found: list[_Escape] = []
    for text, where, strict in sources:
        # A commit message is scanned whole: a squash subject in front of a
        # PR body must not spend the body's 65,536-char scanner budget and drop
        # a waiver near its end (the live PR body got the full budget).
        lines = skip_added_lines(text) if strict else skip_added_lines(text, max_body=None)
        if lines is False:
            return "could not load the shared PR-body scanner to read Skip-added"
        for line in lines:
            # os.path.isfile, not Path.is_file: a reason past 255 bytes makes the
            # candidate a too-long name, which Path.is_file raises on (3.12).
            # Owner ruling 2026-12-10: an id must be skipped in this run; a skip
            # only the weekly 3.14 run sees is named by its test FILE, which
            # this run can check and which excuses that file there.
            def names(t: str) -> bool:
                return t in head or _is_test_file(t, root)

            parsed = parse_escape(line, names)
            resolvable = bool(parsed) and names(parsed[0])
            if resolvable:
                found.append(_Escape(*parsed, where))
                continue
            why = (
                f"Skip-added line in {where} names no test file or skipped id: {line!r}; "
                "write 'Skip-added: <test file or id>: <reason>', one line per file "
                "(name the id when the summary says the file was not resolved; name the "
                "file for a skip only the 3.14 run sees)"
            )
            if strict:
                return why
            print(f"::notice::{TAG}: ignored a {why}")
    return found


def _check_body(args, head: dict[str, str], root: Path) -> str | None:
    """Why a supplied PR body's Skip-added lines are refused, when nothing needs
    them; else None.

    A PR body's lines are held to the bound form even then: the documented rule
    is that an unbound body line is refused, and a typo there would otherwise sit
    unnoticed until a skip relied on it. A body or scanner that cannot be read
    changes no verdict here: said, not refused."""
    if not args.body_file:
        return None
    checked = _escapes(args, head, root)
    if isinstance(checked, str):
        if checked.startswith("Skip-added line in"):
            return checked
        print(f"::warning::{TAG}: {checked}; nothing here needs a Skip-added line")
    return None


def compare(args) -> int:
    head = skip_ids(args.head)
    if isinstance(head, str):
        return _refuse(head)
    # A base candidate's bad report is passed over (``_take``); this run's own is
    # refused: a run stopped by a collection error has a partial skip set, which
    # would read its missing skips as removals and could seed a later base.
    problem = report_problem(Path(args.head))
    if problem:
        return _refuse(f"this run's report {problem}")
    root = Path(args.root)
    if args.no_base or not args.base:
        reason = args.no_base or "no base report given"
        # The comparison is skipped, but a malformed body line is still refused:
        # the rule does not depend on whether a base was found.
        bad = _check_body(args, head, root)
        if bad:
            return _refuse(bad)
        print(f"::warning::{TAG}: {reason}; {len(head)} skip ids NOT compared")
        _write(
            args.summary, f"## Skipped tests: NOT COMPARED\n\n{reason}. {len(head)} skipped here.\n"
        )
        if args.bootstrap and _may_seed(args):
            # find-base searched to its end and no run in reach qualified: this
            # run is the bootstrap. Only on that positive signal: an API failure,
            # a failed search step or a lost output must not launder a skip into
            # every later base. And only on a whole run (see --ledger).
            _emit(args.github_output, "seeds=true\n")
        return OK
    base = skip_ids(args.base)
    if isinstance(base, str):
        return _refuse(base)
    if not args.changed:
        return _refuse("--changed is required when a base report is given")
    changed = read_changed(args.changed)
    if isinstance(changed, str):
        return _refuse(changed)
    new = sorted(set(head) - set(base))
    gone = sorted(set(base) - set(head))
    file_of = {i: resolve_file(head[i], root) for i in new}
    explained = [i for i in new if file_of[i] in changed]
    unexplained = [i for i in new if file_of[i] not in changed]
    _say(
        f"base {len(base)} skipped, here {len(head)}: +{len(new)} new ({len(explained)} explained, "
        f"{len(unexplained)} unexplained), -{len(gone)} no longer skipped"
    )
    verdict, accepted = OK, {}
    still: list[str] = []
    if not unexplained:
        bad = _check_body(args, head, root)
        if bad:
            return _refuse(bad)
    if unexplained:
        conftest_dirs = {
            p.rpartition("/")[0] for p in changed if p.rpartition("/")[2] == "conftest.py"
        }
        for i in unexplained:
            where = file_of[i] or "file not resolved"
            near = file_of[i] and under_changed_conftest(file_of[i], conftest_dirs)
            _say(
                f"unexplained new skip: {i} ({where}{'; under a conftest.py this change edits' if near else ''})"
            )
        escapes = _escapes(args, head, root)
        if isinstance(escapes, str):
            return _refuse(escapes)
        for i in unexplained:
            hit = next((e for e in escapes if e.covers(i, file_of[i])), None)
            if hit:
                accepted[i] = hit
        still = [i for i in unexplained if i not in accepted]
        for i, e in accepted.items():
            print(f"::warning::{TAG}: {i} accepted by the Skip-added line in {e.where}: {e.reason}")
        if still and args.body_unreadable:
            return _refuse(
                f"{len(still)} unexplained new skip(s), and the PR body could not be "
                "read to check for a Skip-added line"
            )
        if still:
            verdict = FAIL
            print(
                f"::error::{TAG}: {len(still)} test(s) in files this change did not touch now "
                "skip or xfail. A test that skips for a reason outside its own file is how a test "
                "goes dormant. If deliberate, add a line 'Skip-added: <test file or id>: <reason>' "
                "to the PR body, one per file, and re-run the skip-floor job."
            )
    if gone:
        print(f"::notice::{TAG}: {len(gone)} test(s) no longer skip")
    # Every id the summary lists is also in the log, which has no budget.
    for i in explained:
        _say(f"explained new skip: {i} ({file_of[i]})")
    for i in gone:
        _say(f"no longer skipped: {i}")
    summary = _Summary(full_list="this job's log, which prints every id listed here")
    state = "FAIL" if verdict == FAIL else ("OK, skip accepted" if accepted else "OK")
    summary.add(
        f"## Skipped tests: {state}\n\nBase {len(base)}, here {len(head)}: +{len(new)} new "
        f"({len(explained)} explained, {len(unexplained)} unexplained), -{len(gone)} no longer skipped.\n"
    )
    summary.id_block(
        "Accepted by a Skip-added line",
        [f"{i} ({e.where}: {e.reason})" for i, e in accepted.items()],
    )
    summary.id_block("Unexplained: new skips in files this change did not touch", still)
    summary.id_block("Explained: new skips in files this change touched", explained)
    summary.id_block("No longer skipped", gone)
    _write(args.summary, "".join(summary.parts))
    if verdict == OK and _may_seed(args):
        _emit(args.github_output, "seeds=true\n")
    return verdict


def _write(path: str | None, text: str) -> None:
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8", errors="backslashreplace") as fh:
            fh.write(text)
    except OSError as exc:
        print(f"::warning::{TAG}: could not write the step summary: {exc}")


if __name__ == "__main__":
    sys.exit(main())
