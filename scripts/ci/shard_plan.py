#!/usr/bin/env python3
"""Plan the CI suite's by-file shards, then merge and check what they ran (#5030).

WHY. The suite ran as one `test` job of about an hour, the long pole of every CI
run. It now runs as four `test-shard (n)` jobs. One `test-plan` job decides which
test files each shard runs, and the `test` job, which keeps the required check's
name, merges the shards' reports and refuses unless every collected test ran in
exactly one shard.

``plan`` (job `test-plan`). Lists the test files from the tree (``git ls-files``,
pytest's default ``python_files``, the run's ``--ignore``/``--ignore-glob``
flags), so the list does not depend on what a runner's image can import. Weighs
each file by its summed junit time in the newest successful main push run of
``ci.yml`` that still has a ``junit-test-report`` (a file it lacks gets its mean),
and assigns files longest first, path as the tie-break, each to the least-loaded
shard (lowest index on a tie). The durations only steer balance: correctness is
the aggregate's check, so a red, partial or old base costs imbalance, never a
wrong verdict, and the base is not qualified the way ``skip_floor.find_base``
qualifies one. ``status=success`` is the whole run's conclusion, so a run whose
tests passed but whose lint failed is passed over; that too costs balance only,
and checking the ``test`` job instead would cost one more API call per
candidate. A failed download of the chosen report is a GitHub API failure,
retried twice and then given up, never a reason to take the next candidate. With
no durations (no report, or the API failing) every file goes to its
``hash_shard`` with a warning. Every shard of the run, re-runs included, plans
from this one file: its sha256 travels in the planner's outputs.

``gather`` (job `test`). Binds each shard to the result of its LATEST job: the
newest ``test-shard-<n>-<k>`` uploaded after that job started (``_pick``; a
jobs call and an artifacts call), fetches exactly that artifact by id, so a
leftover from an earlier attempt or a partial download is never read, and
derives ``tests_outcome`` for ``skip-floor``.
``merge`` joins the shards' junit reports and retry ledgers into the
``junit-test-report`` and ``rerun-ledger-<attempt>`` every reader already knows.
``check`` refuses unless the plan's file partition held, each shard's ledger
accounts for exactly its own collected tests, and every node id any shard
collected before selection reached an outcome in the shard owning its file.
``judge`` turns the job red, naming
every unmet condition. ``outcome`` (each shard) packs a shard's results; ``census``
prints the shards' live-writes census outcomes, report only.

EXITS. 0 ok / 1 a check or the judge failed / 2 refused (unusable input).
Stdlib only, so the bare ``python3`` the workflow runs needs nothing.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import os
import shutil
import statistics
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
import zipfile
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from skip_floor import (
    REPORT,
    REPORT_RETENTION_DAYS,
    _dicts,
    _gh,
    _read,
    _Unreadable,
    _whole_page,
    resolve_file,
)  # noqa: E402

TAG = "TEST-SHARDS"
OK, FAIL, REFUSED = 0, 1, 2
#: The matrix size in ci.yml; a workflow test holds the two together.
SHARD_COUNT = 4
#: Newest successful main push runs the planner looks through for a report.
CANDIDATES = 5
#: pytest's default ``python_files``; pyproject sets only ``testpaths``.
PYTHON_FILES = ("test_*.py", "*_test.py")
FALLBACK = "sha256-mod"


def hash_shard(path: str, count: int) -> int:
    """The shard (1..count) of a file the plan has no duration for. Must equal
    ``tests/_shard_select.py``'s copy (a test pins the two together)."""
    return int(hashlib.sha256(path.encode()).hexdigest(), 16) % count + 1


def shard_of(plan: dict, path: str) -> int:
    return plan["assign"].get(path) or hash_shard(path, plan["count"])


# ── plan ────────────────────────────────────────────────────────────────────


def test_files(root: Path, ignore_globs: list[str], ignores: list[str]) -> list[str]:
    raw = subprocess.run(
        ["git", "-C", str(root), "ls-files", "-z", "--", "tests"],
        capture_output=True,
        check=True,
        timeout=120,
    ).stdout.decode("utf-8", errors="surrogateescape")
    dirs = [i.rstrip("/") + "/" for i in ignores]
    return sorted(
        p
        for p in raw.split("\0")
        if p
        and any(fnmatch.fnmatch(p.rsplit("/", 1)[-1], g) for g in PYTHON_FILES)
        and not any(fnmatch.fnmatch(p, g) for g in ignore_globs)
        and not any(p == i or p.startswith(d) for i, d in zip(ignores, dirs, strict=True))
    )


def junit_durations(xml: bytes, root: Path) -> dict[str, float]:
    """Summed testcase time per repo-relative file, as ``skip_floor`` resolves files."""
    per: dict[str, float] = {}
    files: dict[str, str | None] = {}
    for case in ET.fromstring(xml).iter("testcase"):  # noqa: S314 - this repo's own CI report
        dotted = case.get("classname") or case.get("name") or ""
        if dotted not in files:
            files[dotted] = resolve_file(dotted, root)
        if files[dotted]:
            per[files[dotted]] = per.get(files[dotted], 0.0) + float(case.get("time") or 0)
    return per


def _zip(gh, path: str, sleep=time.sleep) -> bytes:
    for attempt in range(3):
        raw = gh(["api", path])
        if raw is not None:
            return raw
        if attempt < 2:
            sleep(5 * 2**attempt)
    raise _Unreadable(f"could not download {path} (3 attempts)")


def base_report(repo: str, gh, sleep=time.sleep) -> tuple[bytes | None, int | None, str]:
    """(junit bytes, run id, why) from the newest successful main push run that
    has an unexpired report; (None, None, why) when there is none or the API failed."""
    try:
        runs = _dicts(
            _read(
                gh,
                f"repos/{repo}/actions/workflows/ci.yml/runs?branch=main&event=push&status=success&per_page=20",
                "main's successful CI push runs",
            ),
            "workflow_runs",
            "main's successful CI push runs",
        )
        for run in runs[:CANDIDATES]:
            what = f"the {REPORT} artifacts of run {run.get('id')}"
            arts = _whole_page(
                _read(
                    gh,
                    f"repos/{repo}/actions/runs/{run.get('id')}/artifacts?name={REPORT}&per_page=100",
                    what,
                ),
                "artifacts",
                what,
            )
            live = [a for a in arts if a.get("name") == REPORT and not a.get("expired")]
            if not live:
                continue
            newest = max(live, key=lambda a: a.get("id", 0))
            raw = _zip(gh, f"repos/{repo}/actions/artifacts/{newest['id']}/zip", sleep)
            try:
                with zipfile.ZipFile(BytesIO(raw)) as z:
                    xmls = [n for n in z.namelist() if n.endswith(".xml")]
                    if len(xmls) != 1:
                        return (
                            None,
                            None,
                            f"run {run['id']}'s {REPORT} holds {len(xmls)} xml files, not 1",
                        )
                    return z.read(xmls[0]), run["id"], f"durations from run {run['id']}'s {REPORT}"
            except zipfile.BadZipFile:
                return None, None, f"run {run['id']}'s {REPORT} is not a readable zip"
    except _Unreadable as exc:
        return None, None, f"GitHub API: {exc}"
    return (
        None,
        None,
        f"none of main's newest {CANDIDATES} successful CI push runs has an unexpired {REPORT}",
    )


def make_plan(
    files: list[str], durations: dict[str, float] | None, count: int, base_run, why: str
) -> dict:
    """The assignment of every file: LPT on ``durations`` (the base's mean for a
    file it lacks), or each file's ``hash_shard`` when there are none."""
    plan = {"schema": 1, "count": count, "base_run": base_run, "why": why, "fallback": FALLBACK}
    if not durations:
        plan.update(assign={f: hash_shard(f, count) for f in files}, durations={})
        return plan
    mean = statistics.mean(durations.values())
    weight = {f: round(durations.get(f, mean), 3) for f in files}
    loads = [0.0] * count
    assign = {}
    for f in sorted(files, key=lambda p: (-weight[p], p)):
        i = min(range(count), key=lambda k: (loads[k], k))
        assign[f] = i + 1
        loads[i] += weight[f]
    plan.update(assign=assign, durations=weight)
    return plan


def cmd_plan(args, gh=_gh, sleep=time.sleep) -> int:
    root = Path(args.root)
    files = test_files(root, args.ignore_glob, args.ignore)
    if not files:
        print(f"::error::{TAG}: no test files under {root}/tests")
        return REFUSED
    xml, run, why = base_report(args.repo, gh, sleep)
    durations = None
    if xml is not None:
        try:
            durations = junit_durations(xml, root)
        except ET.ParseError as exc:
            why = f"run {run}'s {REPORT} does not parse: {exc}"
    if not set(durations or ()) & set(files):
        why = (
            why
            if xml is None or durations is None
            else f"run {run}'s {REPORT} times no current test file"
        )
        durations = None
        print(
            f"::warning::{TAG}: no per-file durations ({why}); every file goes to its {FALLBACK} shard, "
            "which balances worse but checks the same"
        )
    plan = make_plan(files, durations, args.count, run if durations else None, why)
    Path(args.out).write_bytes(json.dumps(plan, sort_keys=True, indent=0).encode())
    loads = [
        sum(plan["durations"].get(f, 0.0) for f, s in plan["assign"].items() if s == k)
        for k in range(1, args.count + 1)
    ]
    print(f"{TAG}: {len(files)} test files over {args.count} shards; {why}")
    print(f"{TAG}: planned serial seconds per shard: " + ", ".join(f"{x:.0f}" for x in loads))
    return OK


# ── gather ──────────────────────────────────────────────────────────────────


def _age_days(job: dict) -> float | None:
    stamp = job.get("completed_at") or job.get("started_at")
    try:
        return (datetime.now(UTC) - datetime.fromisoformat(stamp)).total_seconds() / 86400
    except (TypeError, ValueError):
        return None


def _stamp(value) -> datetime | None:
    try:
        return datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None


def _listing(gh, path: str, key: str, what: str, sleep) -> list[dict]:
    """A whole-page API list. The required check's verdict rests on these reads,
    so a transient failure is retried like a report download (_zip) before it
    turns `test` red."""
    for attempt in range(3):
        try:
            return _whole_page(_read(gh, path, what), key, what)
        except _Unreadable as exc:
            if attempt == 2:
                raise _Unreadable(f"{exc} (3 attempts)") from None
            sleep(5 * 2**attempt)
    raise AssertionError("unreachable")


def _pick(n: int, job: dict, artifacts: dict[str, dict]) -> tuple[str | None, str | None]:
    """(artifact name, None) for the result of shard ``n``'s latest job, else
    (None, why).

    The job's ``run_attempt`` does not name the attempt that uploaded its
    results: MEASURED on a PR run after re-running one shard alone, the jobs API
    listed the shards that did not re-run under the new attempt (run_attempt 2,
    their ORIGINAL started_at) while their artifacts stayed ``test-shard-<n>-1``.
    So the pick is the newest ``test-shard-<n>-<k>`` (k at most the job's
    attempt) uploaded at or after the job started. A re-run job that uploaded
    nothing has a new start time, so an older attempt's artifact never stands in
    for it."""
    attempt, started = job.get("run_attempt"), _stamp(job.get("started_at"))
    if not isinstance(attempt, int) or started is None:
        return None, f"shard {n}'s latest job carries no attempt or start time"
    names = [f"test-shard-{n}-{k}" for k in range(attempt, 0, -1)]
    for name in names:
        art = artifacts.get(name)
        made = _stamp((art or {}).get("created_at"))
        if art and not art.get("expired") and made is not None and made >= started:
            return name, None
    if any(not (artifacts.get(name) or {"expired": True}).get("expired") for name in names):
        return None, (
            f"shard {n}'s artifacts were all uploaded before its latest job started, so none is "
            "that job's result. Re-run the shard."
        )
    age = _age_days(job)
    old = (
        f" The shard ran {age:.0f} days ago and artifacts expire after {REPORT_RETENTION_DAYS};"
        if age is not None and age > REPORT_RETENTION_DAYS
        else ""
    )
    return (
        None,
        f"no test-shard-{n}-<attempt> artifact for shard {n}'s latest job.{old} Re-run all jobs.",
    )


def gather(repo: str, run_id: int, count: int, shards: Path, gh, sleep=time.sleep) -> dict:
    sel: dict = {"shards": {}}
    try:
        jobs = _listing(
            gh,
            f"repos/{repo}/actions/runs/{run_id}/jobs?filter=latest&per_page=100",
            "jobs",
            f"the latest jobs of run {run_id}",
            sleep,
        )
        listed = _listing(
            gh,
            f"repos/{repo}/actions/runs/{run_id}/artifacts?per_page=100",
            "artifacts",
            f"the artifacts of run {run_id}",
            sleep,
        )
        artifacts: dict[str, dict] = {}
        for a in sorted(listed, key=lambda a: a.get("id", 0)):
            artifacts[str(a.get("name"))] = a  # one name per run; the newest id wins
    except _Unreadable as exc:
        jobs, sel["api"] = None, str(exc)
    for n in range(1, count + 1):
        entry: dict = {"why": []}
        sel["shards"][str(n)] = entry
        if jobs is None:
            entry["why"].append(f"cannot bind shard {n} to an attempt: {sel['api']}")
            continue
        named = [j for j in jobs if j.get("name") == f"test-shard ({n})"]
        if len(named) != 1:
            entry["why"].append(f"{len(named)} latest jobs are named 'test-shard ({n})', not 1")
            continue
        job = named[0]
        entry.update(attempt=job.get("run_attempt"), conclusion=job.get("conclusion"))
        name, why = _pick(n, job, artifacts)
        if name is None:
            entry["why"].append(why)
            continue
        entry["artifact"] = name
        d = shards / name
        try:
            # The one source: the listed artifact's own bytes, by id, into a clean
            # directory. A directory that merely exists (a partial or failed
            # download) never stands in for a result.
            if d.exists():
                shutil.rmtree(d)
            raw = _zip(gh, f"repos/{repo}/actions/artifacts/{artifacts[name]['id']}/zip", sleep)
            with zipfile.ZipFile(BytesIO(raw)) as z:
                z.extractall(d)
        except (_Unreadable, zipfile.BadZipFile, OSError) as exc:
            entry["why"].append(f"{name}: could not fetch it by id: {exc}")
            continue
        entry["dir"] = str(d)
        try:
            out = json.loads((d / "shard-outcome.json").read_text())
            if [str(out.get("shard")), str(out.get("attempt"))] != name.split("-")[2:]:
                raise ValueError(
                    f"it records shard {out.get('shard')}, attempt {out.get('attempt')}"
                )
            entry.update(
                tests=out.get("tests_outcome"), census=out.get("census"), image=out.get("image")
            )
        except (OSError, ValueError, AttributeError) as exc:
            entry["why"].append(f"{name} has no usable shard-outcome.json: {exc}")
        entry["junit"] = (d / "junit.xml").is_file()
        entry["ledger"] = (d / "rerun-ledger.json").is_file()
    every = list(sel["shards"].values())
    ran = all(e.get("tests") in ("success", "failure") for e in every)
    if not ran:
        sel["tests_outcome"] = "incomplete"
    elif all(e["tests"] == "success" and e["junit"] for e in every):
        sel["tests_outcome"] = "success"
    else:
        sel["tests_outcome"] = "failure"
    sel["mergeable"] = all(e.get("junit") and e.get("ledger") for e in every)
    return sel


# ── merge ───────────────────────────────────────────────────────────────────


def _key(case: ET.Element) -> tuple:
    return (
        case.get("classname") or "",
        case.get("name") or "",
        tuple(ET.tostring(c) for c in case),
    )


def junit_key(nodeid: str) -> tuple[str, str]:
    """(classname, name) pytest's junit report gives a node id: pytest 9.2's
    ``_pytest.junitxml.mangle_test_address`` (a test pins the two together)."""
    path, bracket, params = nodeid.partition("[")
    names = path.split("::")
    names[0] = names[0].replace("/", ".").removesuffix(".py")
    names[-1] += bracket + params
    return ".".join(names[:-1]), names[-1]


def merge_junit(
    reports: list[tuple[int, bytes]],
    skips: dict[int, dict[str, str]] | None = None,
    plan: dict | None = None,
) -> tuple[ET.Element, list[str]]:
    """One ``<testsuites>`` holding every shard's ``(shard, report)`` suites.

    Each shard reports the collection-phase cases of EVERY file it collected: an
    error has an empty classname, and a skip is one of the collectors the shard
    recorded skipping (``skips``: shard -> {node id: file}). Junit gives a
    module whose file name holds ``::`` a nonempty classname, so the record, not
    the classname, says which cases are collection skips. A copy identical in
    classname, name and children is kept once. A collection error or failure is
    kept from ANY shard. A collection skip is kept only from the shard the plan
    gives its file, and never beside an error: a shard whose environment skips a
    module another shard ran must not put a skip for it in the report skip-floor
    reads."""
    root = ET.Element("testsuites", {"name": "pytest tests"})
    groups: dict[tuple[str, str], list[tuple[int, ET.Element, ET.Element]]] = {}
    files: dict[tuple[str, str], str] = {}
    for shard, raw in reports:
        listed = {junit_key(i): f for i, f in (skips or {}).get(shard, {}).items()}
        files.update(listed)
        doc = ET.fromstring(raw)  # noqa: S314 - this repo's own CI report
        for suite in [doc] if doc.tag == "testsuite" else doc.findall("testsuite"):
            root.append(suite)
            for case in suite.findall("testcase"):
                key = (case.get("classname") or "", case.get("name") or "")
                if not key[0] or (key in listed and case.find("skipped") is not None):
                    groups.setdefault(key, []).append((shard, suite, case))
    notes = []
    counts = {"failure": "failures", "error": "errors", "skipped": "skipped"}
    for gkey, members in groups.items():
        name = "::".join(k for k in gkey if k)
        if len({_key(c) for _, _, c in members}) > 1:
            notes.append(f"shards disagree on collecting {name!r}; the non-skip outcome is kept")
        has_loud = any(c.find("skipped") is None for _, _, c in members)
        owner = shard_of(plan, files[gkey]) if plan and gkey in files else None
        # Every shard collects every file, so the owner's own module skip arrives
        # from all four; only a skip the owner did not also report is news.
        owners = {_key(c) for s, _, c in members if s == owner}
        kept: set = set()
        for shard, suite, case in members:
            k = _key(case)
            skip = case.find("skipped") is not None
            foreign = skip and owner is not None and shard != owner
            if foreign and k not in owners:
                notes.append(
                    f"shard {shard} skipped collecting {name!r}, which shard {owner} owns; not kept"
                )
            if k in kept or (has_loud and skip) or foreign:
                suite.remove(case)
                for attr in ["tests", *(a for t, a in counts.items() if case.find(t) is not None)]:
                    if suite.get(attr) is not None:
                        suite.set(attr, str(int(suite.get(attr)) - 1))
            else:
                kept.add(k)
    return root, notes


def merge_ledgers(ledgers: list[dict]) -> dict:
    return {
        "collected": sum(x["collected"] for x in ledgers),
        "with_outcome": sum(x["with_outcome"] for x in ledgers),
        "missing": sum(x["missing"] for x in ledgers),
        # Concatenated, not a union: a count-only placeholder counts once per shard.
        "missing_ids": [i for x in ledgers for i in x["missing_ids"]],
        "judged_by": "ids" if all(x.get("judged_by") == "ids" for x in ledgers) else "count",
        "rerun_passed": sorted({i for x in ledgers for i in x["rerun_passed"]}),
        "rerun_failed": sorted({i for x in ledgers for i in x["rerun_failed"]}),
    }


def _shard_dirs(selection: Path) -> dict[int, Path]:
    sel = json.loads(selection.read_text())
    return {
        int(n): Path(e["dir"]) for n, e in sorted(sel["shards"].items(), key=lambda kv: int(kv[0]))
    }


def cmd_merge(args) -> int:
    try:
        dirs = _shard_dirs(Path(args.selection))
        plan = json.loads(Path(args.plan).read_bytes())
        skips = {}
        for n, d in dirs.items():
            # No record: no shard-owned skips to filter. check refuses the shard.
            got = _collected(d) if (d / COLLECTED).is_file() else None
            skips[n] = got["collection_skips"] if got else {}
        root, notes = merge_junit(
            [(n, (d / "junit.xml").read_bytes()) for n, d in dirs.items()], skips, plan
        )
        ledger = merge_ledgers(
            [json.loads((d / "rerun-ledger.json").read_text()) for d in dirs.values()]
        )
    except (OSError, ValueError, KeyError, TypeError, ET.ParseError) as exc:
        print(f"::error::{TAG}: cannot merge the shard results: {type(exc).__name__}: {exc}")
        return REFUSED
    for note in notes:
        print(f"::warning::{TAG}: {note}")
    Path(args.junit_out).parent.mkdir(parents=True, exist_ok=True)
    ET.ElementTree(root).write(args.junit_out, encoding="utf-8", xml_declaration=True)
    Path(args.ledger_out).write_text(json.dumps(ledger, indent=1, sort_keys=True))
    print(
        f"{TAG}: merged {len(dirs)} shards: {ledger['collected']} collected, {ledger['missing']} missing"
    )
    return OK


# ── check ───────────────────────────────────────────────────────────────────


_AGREE = (
    "shard",
    "count",
    "plan_sha256",
    "own_files",
    "own_items",
    "full_collected",
    "collected_sha256",
)
#: Each shard's node ids before selection (tests/_shard_select.py).
COLLECTED = "collected-ids.json"


def collected_sha256(collected: dict) -> str:
    """Must equal ``tests/_shard_select.py``'s copy (a test pins the two)."""
    return hashlib.sha256(json.dumps(collected, sort_keys=True).encode()).hexdigest()


def _collected(d: Path) -> dict | None:
    """A shard's ``{"ids": {node id: file}, "collection_skips": {node id: file}}``,
    or None when it is not that shape."""
    got = json.loads((d / COLLECTED).read_text())
    shaped = isinstance(got, dict) and all(
        isinstance(got.get(k), dict) and all(isinstance(v, str) for v in got[k].values())
        for k in ("ids", "collection_skips")
    )
    return got if shaped else None


def check(plan: dict, plan_sha: str, dirs: dict[int, Path]) -> tuple[list[str], list[str]]:
    """(refusals, diagnostics). The partition is the plan's: each shard ran only
    files the plan gives it, and its ledger accounts for exactly the tests it
    collected from them. Shards may collect different totals (an optional
    dependency or another runner image), so that is a diagnostic, not a refusal,
    but every node id ANY shard collected before selection must reach an outcome
    in the shard that owns its file: a shard whose environment collects nothing
    from a file another shard collects and deselects ran none of its tests."""
    bad, diag = [], []
    owner: dict[str, int] = {}
    seen: dict[str, int] = {}
    finals: dict[int, set[str]] = {}
    union: dict[str, list[int]] = {}
    rows = []
    for n, d in sorted(dirs.items()):
        mans = sorted(d.glob("manifest-*.json"))
        if not mans:
            bad.append(f"shard {n}: no manifest, so the shard selection never ran")
            continue
        loaded = [json.loads(m.read_text()) for m in mans]
        first = loaded[0]
        if any(
            {k: m.get(k) for k in _AGREE} != {k: first.get(k) for k in _AGREE} for m in loaded
        ):  # (a)
            bad.append(f"shard {n}: its {len(loaded)} worker manifests disagree")
        if first.get("shard") != n or first.get("count") != plan["count"]:
            bad.append(
                f"shard {n}: its manifest says shard {first.get('shard')} of {first.get('count')}"
            )
        if first.get("plan_sha256") != plan_sha:
            bad.append(
                f"shard {n}: it ran plan {first.get('plan_sha256')}, not the published {plan_sha}"
            )
        own = set(first.get("own_files") or [])
        for f in sorted(own):  # (c)
            if shard_of(plan, f) != n:
                bad.append(f"shard {n}: ran {f}, which the plan gives shard {shard_of(plan, f)}")
            if f in owner:
                bad.append(f"{f} ran in shards {owner[f]} and {n}")
            owner[f] = n
        ledger = json.loads((d / "rerun-ledger.json").read_text())
        if ledger.get("collected") != first.get("own_items"):  # (d)
            bad.append(
                f"shard {n}: ledger collected {ledger.get('collected')}, manifest kept {first.get('own_items')}"
            )
        final = ledger.get("final_ids")
        if not isinstance(final, list):
            bad.append(f"shard {n}: its ledger has no final_ids")
            final = []
        if len(set(final)) != ledger.get("collected"):  # (e)
            bad.append(
                f"shard {n}: {len(set(final))} tests reached an outcome, {ledger.get('collected')} were collected"
            )
        # Each id's file is the one the shard collected it from (item.path),
        # never a node id cut at "::": a file name may itself hold "::".
        try:
            got = _collected(d)
            if got is None or collected_sha256(got) != first.get("collected_sha256"):
                raise ValueError("it does not match the shard's manifests")
            ids = got["ids"]
        except (OSError, ValueError) as exc:
            bad.append(f"shard {n}: no usable {COLLECTED} ({exc})")
            ids = {}
        for i in final:
            if i in seen and seen[i] != n:
                bad.append(f"{i} reached an outcome in shards {seen[i]} and {n}")
            seen[i] = n
            if ids and ids.get(i) not in own:  # (f)
                bad.append(f"shard {n}: {i} is not in a file the shard owns")
        if ledger.get("missing") != 0:  # (g)
            bad.append(f"shard {n}: {ledger.get('missing')} collected tests reached no outcome")
        finals[n] = set(final)
        for i, f in ids.items():
            if union.setdefault(i, (f, []))[0] != f:
                bad.append(f"{i}: shards collected it from different files")
            union[i][1].append(n)
        secs = [
            m["collect_seconds"]
            for m in loaded
            if isinstance(m.get("collect_seconds"), (int, float))
        ]
        rows.append(
            (
                n,
                first.get("full_collected"),
                first.get("plan_sha256"),
                first.get("image"),
                max(secs) if secs else "-",
            )
        )
    # (h): the union of every shard's pre-selection collection, each id run by its owner.
    unrun = 0
    for i, (f, by) in sorted(union.items()):
        home = shard_of(plan, f)
        if home in finals and i not in finals[home]:
            unrun += 1
            bad.append(
                f"{i}: collected by shard(s) {', '.join(map(str, by))} but reached no outcome in shard {home}, which owns its file"
            )
    if unrun:
        bad.append(f"{unrun} collected test(s) ran in no shard")
    # (b): printed side by side; a disagreement is flagged, never refused.
    # The last column is measurement only: the slowest worker's collection, a
    # cost every shard pays in full because it selects after collecting.
    diag.append(
        "| shard | collected before selection | plan sha256 | base run | runner image | collection s (slowest worker) |"
    )
    diag.append("|---|---|---|---|---|---|")
    diag += [
        f"| {n} | {c} | {str(s)[:12]} | {plan.get('base_run')} | {img} | {sec} |"
        for n, c, s, img, sec in rows
    ]
    for col, label in ((1, "collected totals"), (3, "runner images")):
        if len({r[col] for r in rows}) > 1:
            diag.append(
                f"\n> Diagnostic only: the shards' {label} differ (an optional dependency or the runner image); "
                "the file partition above decides."
            )
    return bad, diag


def cmd_check(args) -> int:
    try:
        raw = Path(args.plan).read_bytes()
        plan = json.loads(raw)
        sel = json.loads(Path(args.selection).read_text())
        dirs = {int(n): Path(e["dir"]) for n, e in sel["shards"].items()}
        if hashlib.sha256(raw).hexdigest() != args.plan_sha256:
            print(f"::error::{TAG}: the plan file is not the one the planner published")
            return FAIL
        bad, diag = check(plan, args.plan_sha256, dirs)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        print(f"::error::{TAG}: cannot check the shards: {type(exc).__name__}: {exc}")
        return REFUSED
    print("\n".join(diag))
    # Also an annotation on the run page. stderr: the workflow sends stdout to the
    # step summary, where a workflow command would show as text.
    for line in diag:
        if "Diagnostic only" in line:
            text = line.lstrip("\n> ")
            print(f"::warning::{TAG}: {text}", file=sys.stderr)
    for b in bad[:200]:
        print(f"::error::{TAG}: {b}")
    if len(bad) > 200:
        print(f"::error::{TAG}: ... and {len(bad) - 200} more, not listed")
    return FAIL if bad else OK


# ── outcome, census, judge ──────────────────────────────────────────────────


def cmd_outcome(args) -> int:
    d = Path(args.dir)
    d.mkdir(parents=True, exist_ok=True)
    for src, dst in ((args.junit, "junit.xml"), (args.ledger, "rerun-ledger.json")):
        if Path(src).is_file() and Path(src).resolve() != (d / dst).resolve():
            shutil.copyfile(src, d / dst)
    # The runner image's own variable names, mixed case (SIM112 wants them upper).
    image = f"{os.environ.get('ImageOS', '')} {os.environ.get('ImageVersion', '')}".strip()  # noqa: SIM112
    out = {
        "shard": args.shard,
        "attempt": args.attempt,
        "tests_outcome": args.tests,
        "census": args.census,
        "image": image,
    }
    (d / "shard-outcome.json").write_text(json.dumps(out, sort_keys=True))
    print(
        f"{TAG}: shard {args.shard}: tests {args.tests}, census {args.census or 'not run'}, image {image or 'unknown'}"
    )
    return OK


def cmd_census(args) -> int:
    sel = json.loads(Path(args.selection).read_text())
    print(
        "## Live-writes census per shard (report only)\n\n| shard | artifact | census | runner image |\n|---|---|---|---|"
    )
    for n, e in sorted(sel["shards"].items(), key=lambda kv: int(kv[0])):
        print(
            f"| {n} | {e.get('artifact', '-')} | {e.get('census') or 'absent'} | {e.get('image') or '-'} |"
        )
    return OK


def judge(steps: dict[str, str], sel: dict) -> list[str]:
    unmet = [
        f"{what} is {result or 'unknown'}, not success"
        for what, result in steps.items()
        if result != "success"
    ]
    if sel.get("tests_outcome") != "success":
        unmet.append(f"the shards' tests_outcome is {sel.get('tests_outcome')}, not success")
    for n, e in sorted(sel.get("shards", {}).items(), key=lambda kv: int(kv[0])):
        if e.get("conclusion") != "success":
            unmet.append(f"shard {n}'s latest job concluded {e.get('conclusion') or 'unknown'}")
        unmet += [f"shard {n}: {w}" for w in e.get("why", [])]
    if len(sel.get("shards", {})) != SHARD_COUNT:
        unmet.append(f"{len(sel.get('shards', {}))} shards were gathered, not {SHARD_COUNT}")
    return unmet


def cmd_judge(args) -> int:
    try:
        sel = json.loads(Path(args.selection).read_text())
    except (OSError, ValueError):
        sel = {}
    steps = dict(
        zip(
            (
                "the planner job",
                "the shard jobs",
                "gather",
                "merge",
                "the report upload",
                "the ledger upload",
                "the completeness check",
                "the retry accounting",
            ),
            (
                args.plan,
                args.shards,
                args.gather,
                args.merge,
                args.report,
                args.ledger,
                args.check,
                args.account,
            ),
            strict=True,
        )
    )
    if args.plan != "success":
        print(f"::error::{TAG}: the planner failed, so no shard ran")
    unmet = judge(steps, sel)
    for u in unmet:
        print(f"::error::{TAG}: {u}")
    if not unmet:
        print(
            f"{TAG}: the planner and all {SHARD_COUNT} shards passed, every test ran in exactly one shard"
        )
    return FAIL if unmet else OK


def _out(path: str | None, text: str) -> None:
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("plan")
    p.add_argument("--repo", required=True)
    p.add_argument("--count", type=int, default=SHARD_COUNT)
    p.add_argument("--out", required=True)
    p.add_argument("--root", default=".")
    p.add_argument("--ignore-glob", action="append", default=[])
    p.add_argument("--ignore", action="append", default=[])
    g = sub.add_parser("gather")
    g.add_argument("--repo", required=True)
    g.add_argument("--run-id", type=int, required=True)
    g.add_argument("--count", type=int, default=SHARD_COUNT)
    g.add_argument("--dir", required=True)
    g.add_argument("--selection", required=True)
    g.add_argument("--github-output", default=os.environ.get("GITHUB_OUTPUT"))
    m = sub.add_parser("merge")
    m.add_argument("--selection", required=True)
    m.add_argument("--junit-out", required=True)
    m.add_argument("--ledger-out", required=True)
    m.add_argument("--plan", required=True)
    c = sub.add_parser("check")
    c.add_argument("--plan", required=True)
    c.add_argument("--plan-sha256", required=True)
    c.add_argument("--selection", required=True)
    o = sub.add_parser("outcome")
    for name in ("--dir", "--shard", "--attempt", "--tests", "--junit", "--ledger"):
        o.add_argument(name, required=True)
    o.add_argument("--census", default="")
    sub.add_parser("census").add_argument("--selection", required=True)
    j = sub.add_parser("judge")
    j.add_argument("--selection", required=True)
    for name in ("plan", "shards", "gather", "merge", "report", "ledger", "check", "account"):
        j.add_argument(f"--{name}", default="")
    args = parser.parse_args(argv)
    if args.cmd == "plan":
        return cmd_plan(args)
    if args.cmd == "gather":
        sel = gather(args.repo, args.run_id, args.count, Path(args.dir), _gh)
        Path(args.selection).write_text(json.dumps(sel, indent=1, sort_keys=True))
        for n, e in sorted(sel["shards"].items(), key=lambda kv: int(kv[0])):
            print(
                f"{TAG}: shard {n}: {e.get('artifact', '-')}, job {e.get('conclusion')}, tests {e.get('tests')}"
                + "".join(f"\n::warning::{TAG}: shard {n}: {w}" for w in e["why"])
            )
        print(f"{TAG}: tests_outcome={sel['tests_outcome']}")
        _out(
            args.github_output,
            f"tests_outcome={sel['tests_outcome']}\nmergeable={str(sel['mergeable']).lower()}\n",
        )
        return OK
    return {
        "merge": cmd_merge,
        "check": cmd_check,
        "outcome": cmd_outcome,
        "census": cmd_census,
        "judge": cmd_judge,
    }[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
