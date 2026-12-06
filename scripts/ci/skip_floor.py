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
refused; in another commit's message it is ignored with a notice. A changed
``conftest.py`` above the file is named as the likely cause but explains nothing:
``tests/conftest.py`` sits above the whole suite, so letting it explain would
switch the check off for every PR that edits it (the rule ``collected_floor.py``
measured and keeps). Ids no longer skipped are reported only.

BASE. The base must be a PREVIOUS RUN's report: pytest evaluates skipif and xfail
marks at setup, so collecting the base tree yields no skip ids.
``find-base --start`` walks first-parent ancestors of the commit the change lands
on, newest first, up to 50, and takes the first ``CI`` push run on main whose
``test`` job concluded ``success`` and which uploaded ``junit-test-report``. The
floor runs in its own job, so a base's ``test`` verdict never includes the floor's
own. When that run also uploaded a retry ledger (every run since #5024), its
``missing`` must be 0: a run that lost a test result cannot seed the comparison.
With ``--require-green-floor`` (main push runs) and for ``--workflow-file``, a run
whose own skip floor did not pass is not a base either.
``find-base --workflow-file`` instead takes the newest earlier run of that workflow
on main whose ``--step`` finished (passed or failed: a failing test does not change
what skipped) and whose head is an ancestor of this one; the weekly 3.14 run uses
it. Finding no base, or failing to read GitHub's API, is a warning and a pass, said
in the summary: the skip axis was not compared (owner ruling, 2026-12-06).

IDS. ``classname::name``, or ``name`` alone for a collection skip, whose classname
is empty and whose name is the dotted module. The file is the dotted path with
trailing parts stripped until ``x/y.py`` exists. MEASURED 2026-11-25 on main run
45738719549: 608 skip ids (599 skip, 5 xfail, 4 collection skips), 608 resolved. A
retried test appears twice in junit; the LAST element decides.

EXITS. 0 ok (an accepted ``Skip-added`` included) / 1 unexplained new skip /
2 refused (an unreadable report, or an unexplained skip whose PR body could not be
read). Stdlib only, so the bare ``python3`` the workflow runs needs nothing.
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
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from collected_floor import _readable_body, _Summary, read_changed, under_changed_conftest  # noqa: E402

TAG = "SKIP-FLOOR"
OK, FAIL, REFUSED = 0, 1, 2
# A leading list marker is allowed: PR bodies are often written as bullets.
_SKIP_ADDED_RE = re.compile(r"^\s*(?:[-*+]\s+)?skip-added\s*:\s*(\S.*)$", re.IGNORECASE)
MAX_ANCESTORS = 50
MAX_PREVIOUS_RUNS = 30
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
    """The repo-relative test file a dotted junit path names, or None."""
    parts = dotted.split(".")
    for n in range(len(parts), 0, -1):
        rel = "/".join(parts[:n]) + ".py"
        if (root / rel).is_file():
            return rel
    return None


def skip_added_lines(body: str) -> list[str] | bool:
    """What follows each visible ``Skip-added:``, or False if unscannable."""
    visible = _readable_body(body)
    if visible is None:
        return False
    return [m.group(1).strip() for m in map(_SKIP_ADDED_RE.match, visible.split("\n")) if m]


def junit_id(target: str) -> str:
    """A pytest node id (``tests/x.py::TestX::test_y``) in the junit form the
    reports use (``tests.x.TestX::test_y``); anything else unchanged."""
    path, sep, rest = target.partition(".py::")
    if not sep or not rest:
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


class _Unreadable(Exception):
    """A GitHub API read failed: said as such, never as "not qualified"."""


def _read(gh, path: str, what: str) -> dict:
    data = _json(gh(["api", path]))
    if not isinstance(data, dict):
        raise _Unreadable(f"could not read {what}")
    return data


def _ledger_missing(repo: str, artifacts: list[dict], gh) -> int | None | str:
    """The newest retry ledger's ``missing``; None when the run has no ledger."""
    ledgers = [a for a in artifacts if str(a.get("name", "")).startswith("rerun-ledger")]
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


def _artifacts(repo: str, run_id: int, gh) -> list[dict]:
    path = f"repos/{repo}/actions/runs/{run_id}/artifacts?per_page=100"
    return _read(gh, path, f"the artifacts of run {run_id}").get("artifacts", [])


def run_report(repo: str, run_id: int, out: Path, gh=_gh) -> tuple[str, bool] | None:
    """This run's own report, uploaded by its test job: None, or (why not, whether
    the cause was an API read that failed)."""
    try:
        why = _download_report(repo, _artifacts(repo, run_id, gh), out, gh)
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


def _floor_failed(jobs: list[dict], job: str, step: str | None) -> bool:
    """True when the run's own skip floor ran and did not pass. A run whose floor
    went red never seeds the next comparison: its new skip would sit in the base
    and stop counting as new, so the red would clear itself one run later with
    nobody having explained it. A run with no floor (before #5025) qualifies.
    Main push runs and the weekly 3.14 run apply this; a PR run does not (owner
    ruling, 2026-12-06): the red stays on main, flagged at every merge, and
    a PR is judged only on its own change rather than on another merge's skip."""
    if step is None:
        floor = next((j for j in jobs if j.get("name") == FLOOR_JOB), None)
        return floor is not None and floor.get("conclusion") != "success"
    for j in jobs:
        if j.get("name") == job:
            return any(
                s.get("name") == FLOOR_STEP and s.get("conclusion") not in ("success", "skipped")
                for s in j.get("steps", [])
            )
    return False


def _jobs(repo: str, run_id: int, gh) -> list[dict]:
    path = f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100"
    return _read(gh, path, f"the jobs of run {run_id}").get("jobs", [])


def _take(
    repo: str, run: dict, out: Path, gh, job: str, step: str | None, *, green_floor: bool = True
) -> str | None:
    """None when ``run`` qualifies and its report is at ``out``; else why not."""
    jobs = _jobs(repo, run["id"], gh)
    if not _qualifies(jobs, job, step):
        return f"{job} job not green" if step is None else f"{job}'s '{step}' step did not finish"
    if green_floor and _floor_failed(jobs, job, step):
        return "its own skip floor did not pass"
    arts = _artifacts(repo, run["id"], gh)
    missing = _ledger_missing(repo, arts, gh)
    if missing not in (None, 0):
        return f"retry ledger missing={missing}"
    return _download_report(repo, arts, out, gh)


def _say_skipped(skipped: list[str]) -> None:
    for line in skipped:
        _say(f"skipped base candidate {line}")


def find_base(
    repo: str, start: str, out: Path, gh=_gh, *, job: str = "test", green_floor: bool = False
) -> tuple[str, str] | str:
    """(sha, junit path) of the newest qualified CI push run at or before ``start``."""
    log = subprocess.run(
        ["git", "rev-list", "--first-parent", f"--max-count={MAX_ANCESTORS}", start],
        capture_output=True,
        text=True,
        check=False,
    )
    if log.returncode != 0:
        return Refusal(f"cannot list ancestors of {start}")
    skipped: list[str] = []
    try:
        for sha in log.stdout.split():
            path = f"repos/{repo}/actions/runs?head_sha={sha}&event=push&branch=main&per_page=100"
            runs = _read(gh, path, f"the run list for {sha[:12]}").get("workflow_runs", [])
            for run in sorted(runs, key=lambda r: r.get("id", 0), reverse=True):
                if run.get("name") != "CI" or run.get("status") != "completed":
                    continue
                why = _take(repo, run, out, gh, job, None, green_floor=green_floor)
                if why:
                    skipped.append(f"{sha[:12]}: {why}")
                    continue
                _say_skipped(skipped)
                return sha, str(out)
    except _Unreadable as exc:
        _say_skipped(skipped)
        return f"{exc} (GitHub API)"
    _say_skipped(skipped)
    return f"no qualified main run in the {MAX_ANCESTORS} first-parent commits at or before {start[:12]}"


def _is_ancestor(sha: str, head: str) -> bool:
    done = subprocess.run(
        ["git", "merge-base", "--is-ancestor", sha, head], capture_output=True, check=False
    )
    return done.returncode == 0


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
    """(sha, junit path) of the newest earlier qualified run of ``workflow_file``."""
    path = (
        f"repos/{repo}/actions/workflows/{workflow_file}/runs"
        f"?branch=main&status=completed&per_page={MAX_PREVIOUS_RUNS}"
    )
    skipped: list[str] = []
    try:
        runs = _read(gh, path, f"the runs of {workflow_file}").get("workflow_runs", [])
        for run in sorted(runs, key=lambda r: r.get("id", 0), reverse=True):
            sha = str(run.get("head_sha", ""))
            if run.get("id") == exclude_run:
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
        return f"{exc} (GitHub API)"
    _say_skipped(skipped)
    return f"no qualified earlier run among the last {MAX_PREVIOUS_RUNS} of {workflow_file}"


# ── command line ─────────────────────────────────────────────────────────────


def _emit(path: str | None, text: str) -> None:
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    rr = sub.add_parser("run-report", help="download this run's own junit report")
    rr.add_argument("--repo", required=True)
    rr.add_argument("--run-id", type=int, required=True)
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
    cp.add_argument("--changed", help="file: `git diff -z --name-only <base> HEAD`")
    cp.add_argument(
        "--window-messages", help="file: `git log -z --format=%%H%%n%%B` over the window"
    )
    cp.add_argument("--root", default=".", help="the checkout, for resolving test files")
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
        got = run_report(args.repo, args.run_id, Path(args.out), gh=_gh)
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
        else:
            _say(f"base run report at {got[0][:12]}")
            _emit(args.github_output, f"base={got[0]}\njunit={got[1]}\n")
        return OK
    return compare(args)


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
        lines = skip_added_lines(text)
        if lines is False:
            return "could not load the shared PR-body scanner to read Skip-added"
        for line in lines:
            # os.path.isfile, not Path.is_file: a reason past 255 bytes makes the
            # candidate a too-long name, which Path.is_file raises on (3.12).
            def names(t: str) -> bool:
                return t in head or os.path.isfile(root / t)

            parsed = parse_escape(line, names)
            resolvable = bool(parsed) and names(parsed[0])
            if resolvable:
                found.append(_Escape(*parsed, where))
                continue
            why = (
                f"Skip-added line in {where} names no test file or skipped id: {line!r}; "
                "write 'Skip-added: <test file or id>: <reason>', one line per file"
            )
            if strict:
                return why
            print(f"::notice::{TAG}: ignored a {why}")
    return found


def compare(args) -> int:
    head = skip_ids(args.head)
    if isinstance(head, str):
        return _refuse(head)
    if args.no_base or not args.base:
        reason = args.no_base or "no base report given"
        print(f"::warning::{TAG}: {reason}; {len(head)} skip ids NOT compared")
        _write(
            args.summary, f"## Skipped tests: NOT COMPARED\n\n{reason}. {len(head)} skipped here.\n"
        )
        return OK
    base = skip_ids(args.base)
    if isinstance(base, str):
        return _refuse(base)
    if not args.changed:
        return _refuse("--changed is required when a base report is given")
    changed = read_changed(args.changed)
    if isinstance(changed, str):
        return _refuse(changed)
    root = Path(args.root)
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
    summary = _Summary()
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
