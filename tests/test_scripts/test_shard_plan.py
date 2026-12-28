"""scripts/ci/shard_plan.py and its wiring in ci.yml: the CI suite's by-file
shards, their planner and the `test` job that merges and checks them (#5030)."""

from __future__ import annotations

import hashlib
import io
import json
import shlex
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts" / "ci"))
import shard_plan as ts  # noqa: E402

from tests import _shard_select  # noqa: E402

REPOSLUG = "o/r"
IGNORES = [
    "--ignore-glob=**/test_*az*.py",
    "--ignore-glob=**/test_*shim*.py",
    "--ignore=tests/test_ui/",
]


def _zip(name: str, data: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr(name, data)
    return buf.getvalue()


class FakeGh:
    """``gh api <path>`` answers from a dict; None (a failed call) otherwise."""

    def __init__(self, answers: dict[str, object]):
        self.answers, self.calls = answers, []

    def __call__(self, args):
        path = args[1]
        self.calls.append(path)
        got = self.answers.get(path)
        return json.dumps(got).encode() if isinstance(got, (dict, list)) else got


# ── plan ────────────────────────────────────────────────────────────────────


@pytest.fixture
def tree(tmp_path):
    root = tmp_path / "repo"
    files = [
        "tests/test_a.py",
        "tests/test_b.py",
        "tests/sub/test_c.py",
        "tests/d_test.py",
        "tests/helper.py",
        "tests/test_oldaz.py",
        "tests/test_myshim.py",
        "tests/test_ui/test_e.py",
        "tests/conftest.py",
        "tests/sub/test_f.py",
        "scripts/test_not_a_test_path.py",
    ]
    for f in files:
        (root / f).parent.mkdir(parents=True, exist_ok=True)
        (root / f).write_text("x = 1\n")
    git = ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "-A"], check=True)
    # Staged, not committed: the planner reads the index (git ls-files), and a
    # commit would inherit the developer's signing configuration.
    return root


def _junit(cases: list[tuple[str, str, float]]) -> bytes:
    body = "".join(f'<testcase classname="{c}" name="{n}" time="{t}"/>' for c, n, t in cases)
    return f'<testsuites><testsuite name="pytest" tests="{len(cases)}">{body}</testsuite></testsuites>'.encode()


BASE = _junit(
    [
        ("tests.test_a", "t1", 30.0),
        ("tests.test_a", "t2", 30.0),
        ("tests.test_b", "t", 10.0),
        ("tests.sub.test_c.TestX", "t", 20.0),
        ("tests.d_test", "t", 5.0),
        ("tests.gone", "t", 99.0),
    ]
)


def _gh_for(report: bytes | None, *, runs=(7, 8), report_run=7, fail_zip=False) -> FakeGh:
    answers = {
        f"repos/{REPOSLUG}/actions/workflows/ci.yml/runs?branch=main&event=push&status=success&per_page=20": {
            "workflow_runs": [{"id": r} for r in runs]
        },
    }
    for r in runs:
        arts = [{"id": 100 + r, "name": ts.REPORT, "expired": False}] if r == report_run else []
        answers[f"repos/{REPOSLUG}/actions/runs/{r}/artifacts?name={ts.REPORT}&per_page=100"] = {
            "total_count": len(arts),
            "artifacts": arts,
        }
    if report is not None and not fail_zip:
        answers[f"repos/{REPOSLUG}/actions/artifacts/{100 + report_run}/zip"] = _zip(
            "junit.xml", report
        )
    return FakeGh(answers)


def _plan(tree, tmp_path, gh, name="plan.json"):
    out = tmp_path / name
    sleeps = []
    args = ts.main.__globals__["argparse"].Namespace(
        repo=REPOSLUG,
        count=4,
        out=str(out),
        root=str(tree),
        ignore_glob=["**/test_*az*.py", "**/test_*shim*.py"],
        ignore=["tests/test_ui/"],
    )
    assert ts.cmd_plan(args, gh=gh, sleep=sleeps.append) == ts.OK
    return out, json.loads(out.read_bytes()), sleeps


def test_the_file_list_honours_python_files_and_the_three_ignores(tree):
    got = ts.test_files(tree, ["**/test_*az*.py", "**/test_*shim*.py"], ["tests/test_ui/"])
    assert got == [
        "tests/d_test.py",
        "tests/sub/test_c.py",
        "tests/sub/test_f.py",
        "tests/test_a.py",
        "tests/test_b.py",
    ]


def test_the_plan_is_byte_identical_for_identical_input_and_lpt_balanced(tree, tmp_path):
    a, plan, _ = _plan(tree, tmp_path, _gh_for(BASE), "a.json")
    b, _, _ = _plan(tree, tmp_path, _gh_for(BASE), "b.json")
    assert a.read_bytes() == b.read_bytes()
    assert plan["base_run"] == 7 and plan["schema"] == 1 and plan["count"] == 4
    # Longest first, each to the least-loaded shard, lowest index on a tie.
    # Weights: test_a 60, test_f the mean 23.75, test_c 20, test_b 10, d_test 5.
    assert plan["assign"] == {
        "tests/test_a.py": 1,
        "tests/sub/test_f.py": 2,
        "tests/sub/test_c.py": 3,
        "tests/test_b.py": 4,
        "tests/d_test.py": 4,
    }
    assert (
        set(plan["assign"])
        == set(plan["durations"])
        == {
            "tests/d_test.py",
            "tests/sub/test_c.py",
            "tests/sub/test_f.py",
            "tests/test_a.py",
            "tests/test_b.py",
        }
    )


def test_a_file_the_base_lacks_weighs_the_bases_mean(tree, tmp_path):
    _, plan, _ = _plan(tree, tmp_path, _gh_for(BASE))
    # Base files that still exist: test_a 60, test_b 10, test_c 20, d_test 5.
    assert plan["durations"]["tests/sub/test_f.py"] == round((60 + 10 + 20 + 5) / 4, 3)
    assert plan["durations"]["tests/test_a.py"] == 60.0


def test_a_failed_report_download_is_retried_then_hashed_never_the_next_candidate(
    tree, tmp_path, capsys
):
    gh = _gh_for(BASE, fail_zip=True)
    _, plan, sleeps = _plan(tree, tmp_path, gh)
    zips = [c for c in gh.calls if c.endswith("/zip")]
    assert zips == [f"repos/{REPOSLUG}/actions/artifacts/107/zip"] * 3 and sleeps == [5, 10]
    assert not any("/runs/8/" in c for c in gh.calls), (
        "a failed download moved to the next candidate"
    )
    assert plan["base_run"] is None and plan["durations"] == {} and plan["fallback"] == "sha256-mod"
    assert plan["assign"] == {f: ts.hash_shard(f, 4) for f in plan["assign"]}
    assert "GitHub API" in plan["why"] and "::warning::" in capsys.readouterr().out


def test_a_run_without_a_report_is_passed_over_and_success_is_the_runs_conclusion(tree, tmp_path):
    gh = _gh_for(BASE, runs=(7, 8), report_run=8)
    _, plan, _ = _plan(tree, tmp_path, gh)
    assert plan["base_run"] == 8
    assert (
        "status=success" in gh.calls[0]
        and "event=push" in gh.calls[0]
        and "branch=main" in gh.calls[0]
    )
    # The docstring says why the whole-run conclusion is enough (balance only).
    assert "costs balance only" in ts.__doc__


def test_no_base_at_all_hashes_every_file_with_a_warning(tree, tmp_path, capsys):
    _, plan, _ = _plan(tree, tmp_path, _gh_for(None, report_run=0))
    assert plan["base_run"] is None and plan["durations"] == {}
    assert "has an unexpired" in plan["why"] and "::warning::" in capsys.readouterr().out


def test_the_hash_fallback_is_the_plugins_own():
    for path in ("tests/test_a.py", "tests/sub/test_ü.py", "x"):
        for n in (1, 3, 4):
            assert ts.hash_shard(path, n) == _shard_select.hash_shard(path, n)


# ── gather ──────────────────────────────────────────────────────────────────

#: A run's timeline in minutes: attempt k's jobs start at 100*(k-1) and upload at +5.
#: Anchored a day before the real clock, because shard_plan measures a job's age
#: against the real clock: a fixed date passed the 14-day artifact retention, so
#: the "fresh" run's missing-artifact message gained the expiry note.
# frozen-clock-ok: 13-day margin; the newest timestamp is about 1 day old against
# the 14-day retention threshold, which no test run's length can burn.
T0 = datetime.now(UTC).replace(microsecond=0) - timedelta(days=1)


def _at(minutes: float) -> str:
    return (T0 + timedelta(minutes=minutes)).isoformat().replace("+00:00", "Z")


def _shard(
    root: Path,
    name: str,
    *,
    tests="success",
    junit=True,
    ledger=True,
    outcome=True,
    census="success",
    record=None,
):
    d = root / name
    d.mkdir(parents=True)
    if junit:
        (d / "junit.xml").write_text("<testsuites/>")
    if ledger:
        (d / "rerun-ledger.json").write_text("{}")
    if outcome:
        _, _, shard, attempt = name.split("-")
        out = {
            "tests_outcome": tests,
            "census": census,
            "image": "img 1",
            "shard": shard,
            "attempt": attempt,
        }
        (d / "shard-outcome.json").write_text(json.dumps({**out, **(record or {})}))
    return d


def _jobs(
    attempts=(1, 1, 1, 1), conclusions=("success",) * 4, *, starts=None, extra=(), completed=None
):
    """``starts``: each job's start in minutes; by default its own attempt's start.
    A shard a partial re-run did not re-run keeps its ORIGINAL start under the new
    attempt (MEASURED on a PR run)."""
    starts = starts or [100 * (a - 1) for a in attempts]
    jobs = [
        {
            "name": f"test-shard ({n})",
            "run_attempt": a,
            "conclusion": c,
            "started_at": _at(s),
            "completed_at": completed or _at(s + 15),
        }
        for n, a, c, s in zip((1, 2, 3, 4), attempts, conclusions, starts, strict=True)
    ]
    return {"total_count": len(jobs) + len(extra), "jobs": jobs + list(extra)}


def _artifacts(root: Path, uploaded=None, expired=()):
    """The run's artifact list: every test-shard dir under ``root`` plus ``uploaded``
    ({name: minutes}); by default attempt k's artifact was uploaded at 100*(k-1)+5."""
    names = {p.name for p in root.iterdir() if p.name.startswith("test-shard-")} | set(
        uploaded or {}
    )
    arts = [
        {
            "id": 1000 + i,
            "name": name,
            "expired": name in expired,
            "created_at": _at((uploaded or {}).get(name, 100 * (int(name.split("-")[3]) - 1) + 5)),
        }
        for i, name in enumerate(sorted(names))
    ]
    return {"total_count": len(arts), "artifacts": arts}


def _served(uploads: Path, uploaded=None, expired=()) -> dict:
    """GitHub's side: the run's artifact list and each artifact's zip by id,
    built from the directories under ``uploads``."""
    listing = _artifacts(uploads, uploaded, expired)
    answers = {f"repos/{REPOSLUG}/actions/runs/5/artifacts?per_page=100": listing}
    for art in listing["artifacts"]:
        d = uploads / art["name"]
        if d.is_dir():
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as z:
                for f in sorted(d.iterdir()):
                    z.writestr(f.name, f.read_bytes())
            answers[f"repos/{REPOSLUG}/actions/artifacts/{art['id']}/zip"] = buf.getvalue()
    return answers


def _gather(tmp_path, jobs, answers=None, uploaded=None, expired=()):
    """gather() against the artifacts under tmp_path/uploads, into tmp_path/shards."""
    uploads = tmp_path / "uploads"
    uploads.mkdir(exist_ok=True)
    gh = FakeGh(
        {
            f"repos/{REPOSLUG}/actions/runs/5/jobs?filter=latest&per_page=100": jobs,
            **_served(uploads, uploaded, expired),
            **(answers or {}),
        }
    )
    sleeps = []
    return ts.gather(REPOSLUG, 5, 4, tmp_path / "shards", gh, sleep=sleeps.append), gh


def _dirs(tmp_path, *names, **kwargs):
    for name in names:
        _shard(tmp_path / "uploads", name, **kwargs)


ALL_FIRST = [f"test-shard-{n}-1" for n in range(1, 5)]


@pytest.mark.parametrize(
    ("tweak", "expected", "mergeable"),
    [
        ({}, "success", True),
        ({3: {"tests": "failure"}}, "failure", True),
        ({2: {"outcome": False}}, "incomplete", True),
        ({4: {"tests": "skipped", "junit": False, "ledger": False}}, "incomplete", False),
        ({1: {"junit": False}}, "failure", False),
    ],
    ids=["all-green", "a-failing-shard", "no-outcome-file", "setup-failed", "tests-ran-no-junit"],
)
def test_tests_outcome_truth_table(tmp_path, tweak, expected, mergeable):
    for n in range(1, 5):
        _shard(tmp_path / "uploads", f"test-shard-{n}-1", **tweak.get(n, {}))
    sel, _ = _gather(tmp_path, _jobs())
    assert sel["tests_outcome"] == expected and sel["mergeable"] is mergeable


def test_a_partial_rerun_reads_the_untouched_shards_earlier_artifacts(tmp_path):
    """The MEASURED shape (#5730, round 1): shard 4 re-run alone. The jobs API lists
    shards 1-3 under attempt 2 with their ORIGINAL start, and their artifacts stay
    test-shard-<n>-1; only shard 4 uploaded test-shard-4-2."""
    _dirs(tmp_path, *ALL_FIRST[:3], "test-shard-4-1", tests="success")
    _dirs(tmp_path, "test-shard-4-2")
    (tmp_path / "uploads" / "test-shard-4-1" / "shard-outcome.json").write_text(
        json.dumps({"tests_outcome": "failure", "shard": "4", "attempt": "1"})
    )
    sel, gh = _gather(tmp_path, _jobs(attempts=(2, 2, 2, 2), starts=(0, 0, 0, 100)))
    assert [sel["shards"][str(n)]["artifact"] for n in range(1, 5)] == [
        *ALL_FIRST[:3],
        "test-shard-4-2",
    ]
    assert sel["tests_outcome"] == "success" and sel["mergeable"]
    assert ts.judge({}, sel) == []
    # The jobs and artifacts lists, then exactly the four selected artifacts by id.
    assert len(gh.calls) == 6 and sum(c.endswith("/zip") for c in gh.calls) == 4


def test_a_rerun_shard_that_uploaded_nothing_never_falls_back_to_its_old_artifact(tmp_path):
    """Shard 2 really re-ran (attempt 2, a NEW start) and succeeded but uploaded
    nothing: its attempt-1 artifact predates that job and is a stale result."""
    _dirs(tmp_path, *ALL_FIRST)
    sel, _ = _gather(tmp_path, _jobs(attempts=(2, 2, 2, 2), starts=(0, 100, 0, 0)))
    entry = sel["shards"]["2"]
    assert "artifact" not in entry and "dir" not in entry
    assert "uploaded before its latest job started" in entry["why"][0]
    assert sel["tests_outcome"] == "incomplete" and not sel["mergeable"]
    assert any("shard 2" in u for u in ts.judge({}, sel))


def test_the_newest_fresh_artifact_wins_over_an_older_one(tmp_path):
    _dirs(tmp_path, *ALL_FIRST)
    _dirs(tmp_path, "test-shard-2-2")
    (tmp_path / "uploads" / "test-shard-2-1" / "shard-outcome.json").write_text(
        json.dumps({"tests_outcome": "failure", "shard": "2", "attempt": "1"})
    )
    sel, _ = _gather(tmp_path, _jobs(attempts=(1, 2, 1, 1)))
    assert sel["shards"]["2"]["artifact"] == "test-shard-2-2" and sel["tests_outcome"] == "success"


def test_an_artifact_newer_than_the_jobs_attempt_is_never_read(tmp_path):
    _dirs(tmp_path, *ALL_FIRST)
    _dirs(tmp_path, "test-shard-3-2")
    sel, _ = _gather(tmp_path, _jobs())
    assert sel["shards"]["3"]["artifact"] == "test-shard-3-1"


def test_an_artifact_whose_record_names_another_shard_or_attempt_is_refused(tmp_path):
    _dirs(tmp_path, *ALL_FIRST[:2], ALL_FIRST[3])
    _shard(tmp_path / "uploads", "test-shard-3-1", record={"shard": "2"})
    sel, _ = _gather(tmp_path, _jobs())
    assert "records shard 2, attempt 1" in sel["shards"]["3"]["why"][0]
    assert sel["tests_outcome"] == "incomplete"


def test_a_missing_artifact_says_re_run_and_an_old_one_names_expiry(tmp_path):
    _dirs(tmp_path, ALL_FIRST[0], *ALL_FIRST[2:])
    sel, _ = _gather(tmp_path, _jobs())
    assert "no test-shard-2-<attempt> artifact" in sel["shards"]["2"]["why"][0]
    assert (
        "Re-run all jobs" in sel["shards"]["2"]["why"][0]
        and "expire" not in sel["shards"]["2"]["why"][0]
    )
    old = (datetime.now(UTC) - timedelta(days=20)).isoformat()
    sel, _ = _gather(tmp_path, _jobs(completed=old))
    assert "expire after 14" in sel["shards"]["2"]["why"][0]


def test_an_expired_artifact_is_not_read(tmp_path):
    _dirs(tmp_path, *ALL_FIRST)
    sel, _ = _gather(tmp_path, _jobs(), expired={"test-shard-1-1"})
    assert "artifact" not in sel["shards"]["1"] and sel["tests_outcome"] == "incomplete"


def test_a_directory_already_at_the_destination_never_stands_in_for_the_fetch(tmp_path):
    """#5730 round 2: a failed or partial download leaves a directory behind. The
    result is always the selected artifact's own bytes, fetched by id."""
    _dirs(tmp_path, *ALL_FIRST)
    stale = tmp_path / "shards" / "test-shard-2-1"
    stale.mkdir(parents=True)  # what a failed download leaves: an empty directory
    (tmp_path / "shards" / "test-shard-3-1").mkdir()
    (tmp_path / "shards" / "test-shard-3-1" / "junk.txt").write_text("partial")
    sel, gh = _gather(tmp_path, _jobs())
    assert sel["tests_outcome"] == "success" and sel["mergeable"]
    assert (stale / "junit.xml").is_file()
    assert not (tmp_path / "shards" / "test-shard-3-1" / "junk.txt").exists()
    assert sum(c.endswith("/zip") for c in gh.calls) == 4


@pytest.mark.parametrize(
    ("broken", "tries"), [(None, 3), (b"not a zip", 1)], ids=["download-fails", "not-a-zip"]
)
def test_a_selected_artifact_that_cannot_be_fetched_is_red_and_named(tmp_path, broken, tries):
    _dirs(tmp_path, *ALL_FIRST)
    listing = _artifacts(tmp_path / "uploads")
    bad = next(a["id"] for a in listing["artifacts"] if a["name"] == "test-shard-2-1")
    path = f"repos/{REPOSLUG}/actions/artifacts/{bad}/zip"
    sel, gh = _gather(tmp_path, _jobs(), {path: broken})
    why = sel["shards"]["2"]["why"][0]
    assert "test-shard-2-1: could not fetch it by id" in why, why
    assert "dir" not in sel["shards"]["2"]
    assert sel["tests_outcome"] == "incomplete" and not sel["mergeable"]
    assert any("shard 2: test-shard-2-1: could not fetch it by id" in u for u in ts.judge({}, sel))
    assert gh.calls.count(path) == tries  # a failed download is retried, bad bytes are not


@pytest.mark.parametrize(
    "extra", [[{"name": "test-shard (2)", "run_attempt": 1, "conclusion": "success"}], "drop"]
)
def test_a_duplicated_or_missing_shard_job_is_incomplete(tmp_path, extra):
    _dirs(tmp_path, *ALL_FIRST)
    jobs = _jobs(extra=() if extra == "drop" else extra)
    if extra == "drop":
        jobs["jobs"], jobs["total_count"] = jobs["jobs"][1:], 3
    sel, _ = _gather(tmp_path, jobs)
    assert sel["tests_outcome"] == "incomplete"
    bad = sel["shards"]["1" if extra == "drop" else "2"]["why"][0]
    assert ("0 latest jobs" if extra == "drop" else "2 latest jobs") in bad


def test_an_unreadable_jobs_list_binds_no_shard(tmp_path):
    gh, sleeps = FakeGh({}), []
    sel = ts.gather(REPOSLUG, 5, 4, tmp_path, gh, sleep=sleeps.append)
    assert sel["tests_outcome"] == "incomplete" and not sel["mergeable"]
    assert all("cannot bind" in e["why"][0] for e in sel["shards"].values())
    # Retried before it gives up: a persistent failure is red, never green.
    assert len(gh.calls) == 3 and sleeps == [5, 10]
    assert ts.judge({"gather": "success"}, sel)


class FlakyGh(FakeGh):
    """Fails the first ``failures`` calls, then answers like FakeGh."""

    def __init__(self, answers, failures):
        super().__init__(answers)
        self.failures = failures

    def __call__(self, args):
        if self.failures:
            self.failures -= 1
            self.calls.append(args[1])
            return None
        return super().__call__(args)


def test_a_transient_jobs_read_failure_is_retried_and_binds_every_shard(tmp_path):
    """One failed REST call must not turn the required check red on a run whose
    planner and four shards all passed (review round 1, SHOULD-FIX 1)."""
    _dirs(tmp_path, *ALL_FIRST)
    gh = FlakyGh(
        {
            f"repos/{REPOSLUG}/actions/runs/5/jobs?filter=latest&per_page=100": _jobs(),
            **_served(tmp_path / "uploads"),
        },
        failures=1,
    )
    sleeps = []
    sel = ts.gather(REPOSLUG, 5, 4, tmp_path / "shards", gh, sleep=sleeps.append)
    assert sleeps == [5] and len(gh.calls) == 7  # one failure, two lists, four artifacts
    assert "api" not in sel
    assert sel["tests_outcome"] == "success" and sel["mergeable"]
    assert [sel["shards"][str(n)]["artifact"] for n in range(1, 5)] == ALL_FIRST


# ── merge ───────────────────────────────────────────────────────────────────


def _suite(*cases: str, **counts) -> bytes:
    attrs = " ".join(
        f'{k}="{v}"'
        for k, v in {
            "tests": len(cases),
            "errors": 0,
            "failures": 0,
            "skipped": 0,
            **counts,
        }.items()
    )
    return f'<testsuites name="pytest tests"><testsuite name="pytest" {attrs}>{"".join(cases)}</testsuite></testsuites>'.encode()


SKIP_M = '<testcase classname="" name="tests.test_m" time="0.001"><skipped message="no lib" type="pytest.skip">x</skipped></testcase>'
ERROR_M = '<testcase classname="" name="tests.test_m" time="0.002"><error message="collection failure">boom</error></testcase>'


def test_merge_keeps_every_shards_suite_and_identical_collection_cases_once():
    a = _suite('<testcase classname="tests.test_a" name="t" time="1"/>', SKIP_M, skipped=1)
    b = _suite(
        '<testcase classname="tests.test_b" name="t" time="1"/>',
        SKIP_M.replace("0.001", "0.009"),
        skipped=1,
    )
    root, notes = ts.merge_junit([(1, a), (2, b)])
    suites = root.findall("testsuite")
    assert len(suites) == 2 and notes == []
    names = [c.get("name") for c in root.iter("testcase")]
    assert names.count("tests.test_m") == 1 and names.count("t") == 2
    assert suites[1].get("tests") == "1" and suites[1].get("skipped") == "0"


def test_a_skip_never_hides_another_shards_collection_error():
    root, notes = ts.merge_junit([(1, _suite(SKIP_M, skipped=1)), (2, _suite(ERROR_M, errors=1))])
    kept = [c for c in root.iter("testcase") if c.get("name") == "tests.test_m"]
    assert len(kept) == 1 and kept[0].find("error") is not None
    assert notes and "disagree" in notes[0]


def test_a_retried_test_stays_two_elements():
    retried = '<testcase classname="tests.test_a" name="t" time="1"/>' * 2
    root, _ = ts.merge_junit([(1, _suite(retried)), (2, _suite())])
    assert len(list(root.iter("testcase"))) == 2


#: tests/test_m.py, owned by shard 1, as each shard records the collectors it skipped.
M_PLAN = {"count": 2, "assign": {"tests/test_m.py": 1}}
M_SKIP = {"tests/test_m.py": "tests/test_m.py"}


def _m_cases(root):
    return [c for c in root.iter("testcase") if c.get("name") == "tests.test_m"]


def test_a_collection_skip_from_a_shard_that_does_not_own_the_module_is_dropped():
    """#5730 round 1: shard 1 owns tests/test_m.py and ran it; shard 2's
    environment skipped it at collection. The merged report must not carry a
    skip for a module that ran."""
    ran = _suite('<testcase classname="tests.test_m" name="t" time="1"/>')
    root, notes = ts.merge_junit([(1, ran), (2, _suite(SKIP_M, skipped=1))], {2: M_SKIP}, M_PLAN)
    assert _m_cases(root) == []
    assert any("shard 2 skipped collecting 'tests.test_m', which shard 1 owns" in n for n in notes)
    suite2 = root.findall("testsuite")[1]
    assert suite2.get("tests") == "0" and suite2.get("skipped") == "0"


def test_the_owning_shards_collection_skip_is_kept_once():
    root, notes = ts.merge_junit(
        [(1, _suite(SKIP_M, skipped=1)), (2, _suite(SKIP_M, skipped=1))],
        {1: M_SKIP, 2: M_SKIP},
        M_PLAN,
    )
    # Every shard reports the owner's module skip; that is no news (a real
    # report has several such skips on every run).
    assert notes == []
    kept = _m_cases(root)
    assert len(kept) == 1 and kept[0].find("skipped") is not None


def test_a_collection_error_from_any_shard_is_kept():
    ran = _suite('<testcase classname="tests.test_m" name="t" time="1"/>')
    root, _ = ts.merge_junit([(1, ran), (2, _suite(ERROR_M, errors=1))], {}, M_PLAN)
    assert [c.find("error") is not None for c in _m_cases(root)] == [True]


#: A module whose file name holds "::": junit names its skip classname
#: "tests.test_example", name "b.py" (pytest 9.2), a NONEMPTY classname.
COLON_FILE = "tests/test_example::b.py"
COLON_SKIP = (
    '<testcase classname="tests.test_example" name="b.py" time="0.001">'
    '<skipped message="no lib" type="pytest.skip">x</skipped></testcase>'
)


def test_a_foreign_collection_skip_with_a_nonempty_classname_is_dropped():
    """#5730 round 2: the record, not an empty classname, says which cases are
    collection skips. The owner (by the plan, from the recorded FILE) ran it."""
    plan = {"count": 2, "assign": {COLON_FILE: 1}}
    ran = _suite('<testcase classname="tests.test_example.b.py" name="test_ok" time="1"/>')
    root, notes = ts.merge_junit(
        [(1, ran), (2, _suite(COLON_SKIP, skipped=1))], {2: {COLON_FILE: COLON_FILE}}, plan
    )
    assert not [c for c in root.iter("testcase") if c.find("skipped") is not None]
    assert any("which shard 1 owns" in n for n in notes)
    # An ordinary test skip with the same shape but not recorded stays untouched.
    root, _ = ts.merge_junit([(1, ran), (2, _suite(COLON_SKIP, skipped=1))], {}, plan)
    assert len([c for c in root.iter("testcase") if c.find("skipped") is not None]) == 1


def test_junit_keys_are_pytests_own():
    from _pytest.junitxml import mangle_test_address

    for nodeid in (
        "tests/test_m.py",
        COLON_FILE,
        "tests/test_a.py::TestX::test_y[a/b::c]",
        "tests/sub/test_c.py::test_z",
    ):
        names = mangle_test_address(nodeid)
        assert ts.junit_key(nodeid) == (".".join(names[:-1]), names[-1])


def test_the_merge_cli_takes_owners_from_the_plan_and_the_shards_records(tmp_path, capsys):
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps(M_PLAN))
    dirs = {}
    for n, report in (
        (1, _suite('<testcase classname="tests.test_m" name="t" time="1"/>')),
        (2, _suite(SKIP_M, skipped=1)),
    ):
        d = dirs[n] = tmp_path / f"s{n}"
        d.mkdir()
        (d / "junit.xml").write_bytes(report)
        (d / "rerun-ledger.json").write_text(
            json.dumps(
                {
                    "collected": 0,
                    "with_outcome": 0,
                    "missing": 0,
                    "missing_ids": [],
                    "rerun_passed": [],
                    "rerun_failed": [],
                }
            )
        )
        (d / "collected-ids.json").write_text(
            json.dumps({"ids": {}, "collection_skips": M_SKIP if n == 2 else {}})
        )
    sel = tmp_path / "sel.json"
    sel.write_text(json.dumps({"shards": {str(n): {"dir": str(d)} for n, d in dirs.items()}}))
    out = tmp_path / "out"
    rc = ts.main(
        [
            "merge",
            "--selection",
            str(sel),
            "--plan",
            str(plan),
            "--junit-out",
            str(out / "junit.xml"),
            "--ledger-out",
            str(out / "ledger.json"),
        ]
    )
    assert rc == ts.OK and "which shard 1 owns" in capsys.readouterr().out
    assert _m_cases(ET.parse(out / "junit.xml").getroot()) == []  # noqa: S314


def test_merged_ledger_sums_counts_and_concatenates_missing_ids():
    count_only = "<ids unavailable: count only>"
    a = {
        "collected": 3,
        "with_outcome": 2,
        "missing": 1,
        "missing_ids": [count_only],
        "judged_by": "count",
        "rerun_passed": ["b", "a"],
        "rerun_failed": [],
        "final_ids": ["x"],
    }
    b = {
        "collected": 4,
        "with_outcome": 3,
        "missing": 1,
        "missing_ids": [count_only],
        "judged_by": "ids",
        "rerun_passed": ["a"],
        "rerun_failed": ["c"],
        "final_ids": ["y"],
    }
    got = ts.merge_ledgers([a, b])
    assert got == {
        "collected": 7,
        "with_outcome": 5,
        "missing": 2,
        "missing_ids": [count_only, count_only],
        "judged_by": "count",
        "rerun_passed": ["a", "b"],
        "rerun_failed": ["c"],
    }


# ── check ───────────────────────────────────────────────────────────────────


PLAN = {"count": 2, "base_run": 7, "assign": {"tests/test_a.py": 1, "tests/test_b.py": 2}}
SHA = "a" * 64


def _ran(
    root: Path,
    n: int,
    files: dict[str, list[str]],
    *,
    workers=("gw0", "gw1"),
    image="img 1",
    full=6,
    missing=0,
    collected=None,
    final=None,
    seen=(),
    files_of=None,
    **manifest_overrides,
) -> Path:
    """A shard that ran ``files``; ``seen`` adds ids it collected and deselected."""
    d = root / f"s{n}"
    d.mkdir(parents=True, exist_ok=True)
    ids = [f"{f}::{t}" for f, tests in files.items() for t in tests]
    before = {"ids": {i: i.split("::")[0] for i in {*ids, *seen}}, "collection_skips": {}}
    before["ids"].update(files_of or {})
    (d / "collected-ids.json").write_text(json.dumps(before))
    for w in workers:
        man = {
            "shard": n,
            "count": 2,
            "plan_sha256": SHA,
            "own_files": sorted(files),
            "own_items": len(ids),
            "full_collected": full,
            "image": image,
            "collected_sha256": ts.collected_sha256(before),
            **manifest_overrides.get(w, {}),
        }
        (d / f"manifest-{w}.json").write_text(json.dumps(man))
    (d / "rerun-ledger.json").write_text(
        json.dumps(
            {
                "collected": len(ids) if collected is None else collected,
                "missing": missing,
                "final_ids": ids if final is None else final,
            }
        )
    )
    return d


def _two(tmp_path, **second):
    return {
        1: _ran(tmp_path, 1, {"tests/test_a.py": ["t1", "t2"]}),
        2: _ran(tmp_path, 2, {"tests/test_b.py": ["t1"], "tests/test_new.py": ["t"]}, **second),
    }


def test_a_proven_partition_passes(tmp_path):
    # test_new.py is not in the plan: it belongs to its hash shard.
    plan = {**PLAN, "assign": {**PLAN["assign"]}}
    if ts.hash_shard("tests/test_new.py", 2) != 2:
        plan["assign"]["tests/test_new.py"] = 2
    dirs = _two(tmp_path)
    man = dirs[1] / "manifest-gw1.json"
    man.write_text(json.dumps({**json.loads(man.read_text()), "collect_seconds": 61.5}))
    bad, diag = ts.check(plan, SHA, dirs)
    assert bad == [] and any("| 1 |" in d for d in diag)
    # Collection time is shown (slowest worker), and never has to agree.
    assert any(d.startswith("| 1 |") and d.endswith("| 61.5 |") for d in diag)
    assert any(d.startswith("| 2 |") and d.endswith("| - |") for d in diag)


@pytest.mark.parametrize(
    ("second", "words"),
    [
        ({"gw1": {"own_items": 1}}, "worker manifests disagree"),  # (a)
        ({"plan_sha256": None}, "not the published"),
        ({"collected": 5}, "ledger collected 5"),  # (d)
        ({"final": ["tests/test_b.py::t1"]}, "1 tests reached an outcome"),  # (e)
        (
            {"final": ["tests/test_b.py::t1", "tests/test_a.py::t1"]},
            "reached an outcome in shards 1 and 2",
        ),  # (e)
        (
            {"final": ["tests/test_b.py::t1", "tests/test_x.py::t"]},
            "not in a file the shard owns",
        ),  # (f)
        ({"missing": 1}, "1 collected tests reached no outcome"),  # (g)
    ],
    ids=["a-workers", "plan-sha", "d-collected", "e-count", "e-two-shards", "f-file", "g-missing"],
)
def test_each_check_refuses(tmp_path, second, words):
    plan = {**PLAN, "assign": {**PLAN["assign"], "tests/test_new.py": 2}}
    kwargs = dict(second)
    if "plan_sha256" in kwargs:
        kwargs = {"gw0": {"plan_sha256": "b" * 64}, "gw1": {"plan_sha256": "b" * 64}}
    bad, _ = ts.check(plan, SHA, _two(tmp_path, **kwargs))
    assert any(words in b for b in bad), bad


def test_a_file_run_in_the_wrong_shard_refuses(tmp_path):  # (c)
    dirs = {
        1: _ran(tmp_path, 1, {"tests/test_a.py": ["t"], "tests/test_b.py": ["t"]}),
        2: _ran(tmp_path, 2, {"tests/test_b.py": ["u"]}),
    }
    bad, _ = ts.check(PLAN, SHA, dirs)
    assert any("ran tests/test_b.py, which the plan gives shard 2" in b for b in bad)
    assert any("tests/test_b.py ran in shards 1 and 2" in b for b in bad)


def test_a_test_its_owner_never_collected_but_another_shard_did_is_red(tmp_path):
    """The shared-forwarder case (#5730 round 1): shard 1 owns tests/test_a.py but
    its environment collects nothing there; shard 2 collects the file's tests and
    deselects them. Both ledgers show missing 0, and yet the tests ran nowhere."""
    dirs = {
        1: _ran(tmp_path, 1, {}),
        2: _ran(
            tmp_path,
            2,
            {"tests/test_b.py": ["t1"]},
            seen=["tests/test_a.py::t1", "tests/test_a.py::t2"],
        ),
    }
    bad, _ = ts.check(PLAN, SHA, dirs)
    assert any(
        b.startswith(
            "tests/test_a.py::t1: collected by shard(s) 2 but reached no outcome in shard 1"
        )
        for b in bad
    )
    assert "2 collected test(s) ran in no shard" in bad


def test_a_test_collected_everywhere_and_run_by_its_owner_passes(tmp_path):
    every = ["tests/test_a.py::t1", "tests/test_a.py::t2", "tests/test_b.py::t1"]
    dirs = {
        1: _ran(tmp_path, 1, {"tests/test_a.py": ["t1", "t2"]}, seen=every),
        2: _ran(tmp_path, 2, {"tests/test_b.py": ["t1"]}, seen=every),
    }
    assert ts.check(PLAN, SHA, dirs)[0] == []


@pytest.mark.parametrize("damage", ["missing", "edited"])
def test_collected_ids_that_do_not_match_the_manifests_refuse(tmp_path, damage):
    dirs = _two(tmp_path)
    ids = dirs[2] / "collected-ids.json"
    if damage == "missing":
        ids.unlink()
    else:
        ids.write_text(json.dumps(["tests/test_b.py::t1"]))
    bad, _ = ts.check({**PLAN, "assign": {**PLAN["assign"], "tests/test_new.py": 2}}, SHA, dirs)
    assert any("shard 2: no usable collected-ids.json" in b for b in bad)


def test_the_collected_ids_digest_is_the_plugins_own():
    record = {
        "ids": {"tests/b.py::t[x]": "tests/b.py"},
        "collection_skips": {"tests/a.py": "tests/a.py"},
    }
    assert ts.collected_sha256(record) == _shard_select.collected_sha256(record)


def test_files_come_from_the_record_never_a_node_id_cut_at_its_first_separator(tmp_path):
    """#5730 round 2: a file name may hold "::". Checks (c), (f) and (h) read the
    file each id was collected from."""
    colon_id = f"{COLON_FILE}::test_ok"
    plan = {
        "count": 2,
        "base_run": 7,
        # Shard 1, not 2: cut at its first "::", the id reads as file
        # "tests/test_example", whose hash shard is 2.
        "assign": {COLON_FILE: 1, "tests/test_a.py": 1, "tests/test_b.py": 2},
    }
    dirs = {
        1: _ran(
            tmp_path,
            1,
            {"tests/test_a.py": ["t1"]},
            seen=[colon_id],
            files_of={colon_id: COLON_FILE},
        ),
        2: _ran(
            tmp_path,
            2,
            {"tests/test_b.py": ["t1"]},
            seen=[colon_id],
            files_of={colon_id: COLON_FILE},
        ),
    }
    bad, _ = ts.check(plan, SHA, dirs)
    # Shard 1 owns the file but never ran its test: named by (h), from the record.
    assert any(
        b.startswith(f"{colon_id}: collected by shard(s) 1, 2 but reached no outcome in shard 1")
        for b in bad
    )
    # Run it in shard 1, its owner: green.
    for w in ("gw0", "gw1"):
        m = dirs[1] / f"manifest-{w}.json"
        man = json.loads(m.read_text())
        man.update(own_files=[COLON_FILE, "tests/test_a.py"], own_items=2)
        m.write_text(json.dumps(man))
    ledger = dirs[1] / "rerun-ledger.json"
    ledger.write_text(
        json.dumps({"collected": 2, "missing": 0, "final_ids": ["tests/test_a.py::t1", colon_id]})
    )
    assert ts.check(plan, SHA, dirs)[0] == []


def test_a_shard_with_no_manifest_refuses(tmp_path):
    dirs = _two(tmp_path)
    for m in sorted(dirs[2].glob("manifest-*.json")):
        m.unlink()
    bad, _ = ts.check({**PLAN, "assign": {**PLAN["assign"], "tests/test_new.py": 2}}, SHA, dirs)
    assert any("no manifest" in b for b in bad)


def test_different_images_or_collected_totals_are_a_diagnostic_never_a_refusal(tmp_path):
    plan = {**PLAN, "assign": {**PLAN["assign"], "tests/test_new.py": 2}}
    dirs = _two(tmp_path, image="img 2", full=5)
    bad, diag = ts.check(plan, SHA, dirs)
    assert bad == []
    text = "\n".join(diag)
    assert "collected totals differ" in text and "runner images differ" in text


def test_check_refuses_a_plan_file_that_is_not_the_published_one(tmp_path, capsys):
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps(PLAN))
    sel = tmp_path / "sel.json"
    sel.write_text(json.dumps({"shards": {}}))
    rc = ts.main(["check", "--plan", str(plan), "--plan-sha256", SHA, "--selection", str(sel)])
    assert rc == ts.FAIL and "not the one the planner published" in capsys.readouterr().out


def test_a_cross_shard_difference_is_also_a_run_page_warning(tmp_path, capsys):
    plan = {**PLAN, "assign": {**PLAN["assign"], "tests/test_new.py": 2}}
    raw = json.dumps(plan).encode()
    sha = hashlib.sha256(raw).hexdigest()
    (tmp_path / "plan.json").write_bytes(raw)
    dirs = _two(tmp_path, image="img 2", full=5)
    for d in dirs.values():
        for m in d.glob("manifest-*.json"):
            m.write_text(json.dumps({**json.loads(m.read_text()), "plan_sha256": sha}))
    sel = tmp_path / "sel.json"
    sel.write_text(json.dumps({"shards": {str(n): {"dir": str(d)} for n, d in dirs.items()}}))
    rc = ts.main(
        [
            "check",
            "--plan",
            str(tmp_path / "plan.json"),
            "--plan-sha256",
            sha,
            "--selection",
            str(sel),
        ]
    )
    out = capsys.readouterr()
    assert rc == ts.OK
    warnings = [line for line in out.err.splitlines() if line.startswith("::warning::")]
    assert (
        len(warnings) == 2
        and "collected totals differ" in warnings[0]
        and "runner images differ" in warnings[1]
    )
    # The summary (stdout) keeps the prose, never a raw workflow command.
    assert "::warning::" not in out.out and "collected totals differ" in out.out


# ── judge, outcome ──────────────────────────────────────────────────────────


GREEN = {
    k: "success"
    for k in ("plan", "shards", "gather", "merge", "report", "ledger", "check", "account")
}


def _sel(outcome="success", conclusions=("success",) * 4):
    return {
        "tests_outcome": outcome,
        "shards": {
            str(n): {"conclusion": c, "why": []}
            for n, c in zip((1, 2, 3, 4), conclusions, strict=True)
        },
    }


def test_judge_passes_only_when_everything_passed():
    assert ts.judge(GREEN, _sel()) == []


@pytest.mark.parametrize("step", sorted(GREEN))
def test_judge_names_every_unmet_step(step):
    unmet = ts.judge({**GREEN, step: "skipped"}, _sel())
    assert len(unmet) == 1 and "skipped" in unmet[0]


def test_judge_is_red_whenever_the_tests_outcome_is_not_success():
    # The cells where skip-floor warns and passes on incomplete data are safe only
    # because `test` is red in every one of them.
    for outcome in ("incomplete", "failure", None):
        assert ts.judge(GREEN, _sel(outcome))
    unmet = ts.judge(GREEN, _sel(conclusions=("success", "failure", "success", "success")))
    assert unmet == ["shard 2's latest job concluded failure"]


def test_the_judge_cli_reads_a_missing_selection_as_red(tmp_path, capsys):
    rc = ts.main(["judge", "--selection", str(tmp_path / "none.json"), "--plan", "failure"])
    out = capsys.readouterr().out
    assert rc == ts.FAIL and "the planner failed" in out and "tests_outcome is None" in out


def test_outcome_packs_the_report_ledger_and_record(tmp_path, monkeypatch):
    monkeypatch.setenv("ImageOS", "ubuntu24")
    monkeypatch.setenv("ImageVersion", "1.0")
    (tmp_path / "junit.xml").write_text("<testsuites/>")
    d = tmp_path / "shard"
    rc = ts.main(
        [
            "outcome",
            "--dir",
            str(d),
            "--shard",
            "3",
            "--attempt",
            "2",
            "--tests",
            "failure",
            "--census",
            "",
            "--junit",
            str(tmp_path / "junit.xml"),
            "--ledger",
            str(tmp_path / "none.json"),
        ]
    )
    assert rc == ts.OK
    assert sorted(p.name for p in d.iterdir()) == ["junit.xml", "shard-outcome.json"]
    assert json.loads((d / "shard-outcome.json").read_text()) == {
        "attempt": "2",
        "census": "",
        "image": "ubuntu24 1.0",
        "shard": "3",
        "tests_outcome": "failure",
    }


# ── the workflow ────────────────────────────────────────────────────────────


def _wf() -> dict:
    return yaml.safe_load((REPO / ".github/workflows/ci.yml").read_text())["jobs"]


def _named(job: dict) -> dict:
    return {s.get("name") or s.get("uses"): s for s in job["steps"]}


def test_the_planner_alone_holds_its_token_for_the_plan_and_budget_steps():
    plan = _wf()["test-plan"]
    assert plan["permissions"] == {"contents": "read", "actions": "read"}
    with_token = [s.get("name") for s in plan["steps"] if "GH_TOKEN" in (s.get("env") or {})]
    assert with_token == ["API budget, start", "Plan the shards", "API budget, end"]
    steps = _named(plan)
    assert "--count 4" in steps["Plan the shards"]["run"]
    assert steps["actions/checkout@v7"]["with"]["persist-credentials"] is False
    upload = steps["Preserve the plan"]
    assert upload["with"]["if-no-files-found"] == "error" and "continue-on-error" not in upload
    assert plan["outputs"]["plan_artifact"] == "${{ steps.name.outputs.artifact }}"
    assert "shard-plan-$GITHUB_RUN_ATTEMPT" in steps["Name the plan"]["run"]


def test_the_planner_lists_files_under_the_shards_own_selection_flags():
    jobs = _wf()
    plan = shlex.split(_named(jobs["test-plan"])["Plan the shards"]["run"], comments=True)
    tests = shlex.split(_named(jobs["test-shard"])["Run tests"]["run"], comments=True)
    flags = sorted(t for t in tests if t.startswith("--ignore"))
    assert flags == sorted(IGNORES) and sorted(t for t in plan if t.startswith("--ignore")) == flags


def test_each_shard_runs_its_slice_with_no_token():
    shard = _wf()["test-shard"]
    assert shard["needs"] == "test-plan" and "permissions" not in shard and "outputs" not in shard
    assert shard["strategy"] == {
        "fail-fast": False,
        "matrix": {"shard": list(range(1, ts.SHARD_COUNT + 1))},
    }
    assert shard["name"] == "test-shard (${{ matrix.shard }})"
    steps = _named(shard)
    assert steps["actions/checkout@v7"]["with"] == {"fetch-depth": 0, "persist-credentials": False}
    assert not any(
        "GH_TOKEN" in (s.get("env") or {}) or "secrets." in json.dumps(s) for s in shard["steps"]
    )
    run = steps["Run tests"]
    tokens = shlex.split(run["run"], comments=True)
    assert f"--test-shard=$SHARD_INDEX/{ts.SHARD_COUNT}" in tokens
    assert run["env"]["SHARD_INDEX"] == "${{ matrix.shard }}"
    assert "--test-shard-plan=$RUNNER_TEMP/plan/shard-plan.json" in tokens
    assert "--test-shard-manifest=$SHARD_DIR" in tokens
    assert not any("loadscope-reorder" in t for t in tokens), (
        "xdist's own ordering stands (owner, #5030)"
    )
    names = list(steps)
    assert names.index("Fetch the plan") < names.index("Verify the plan") < names.index("Run tests")
    assert "needs.test-plan.outputs.plan_sha256" in json.dumps(steps["Verify the plan"])
    record = steps["Record the shard outcome"]
    assert record["if"] == "${{ !cancelled() }}"
    upload = steps["Preserve the shard results"]
    assert upload["if"] == "${{ !cancelled() }}"
    assert upload["with"]["name"] == "test-shard-${{ matrix.shard }}-${{ github.run_attempt }}"
    assert names.index("Record the shard outcome") < names.index("Preserve the shard results")
    assert not any(
        s.get("uses", "").startswith("actions/upload-artifact")
        and s["with"]["name"] in ("junit-test-report", "rerun-ledger-${{ github.run_attempt }}")
        for s in shard["steps"]
    )


def test_the_aggregate_is_the_required_test_check_and_judges_last():
    jobs = _wf()
    agg = jobs["test"]
    assert "name" not in agg, "the check run must be named exactly `test`"
    assert agg["needs"] == ["test-plan", "test-shard"] and agg["if"] == "${{ !cancelled() }}"
    names = [s.get("name") or s.get("uses") for s in agg["steps"]]
    assert names[-1] == "Judge" and agg["steps"][-1]["if"] == "${{ !cancelled() }}"
    for upload in ("Preserve the test report", "Preserve the retry ledger"):
        assert (
            names.index(upload)
            < names.index("Check every test ran in exactly one shard")
            < names.index("Judge")
        )
        assert "continue-on-error" not in agg["steps"][names.index(upload)]
    steps = _named(agg)
    assert steps["Preserve the test report"]["with"]["name"] == "junit-test-report"
    assert "--count 4" in steps["Gather"]["run"]
    # Owner-only collection skips need the verified plan.
    merge = steps["Merge the reports"]
    assert '--plan "$RUNNER_TEMP/plan/shard-plan.json"' in merge["run"]
    assert "steps.plan.outcome == 'success'" in merge["if"]
    # #5730 round 2: shard results come only from gather's fetch by id; no bulk
    # download whose partial directory could stand in for a result.
    downloads = [
        s for s in agg["steps"] if str(s.get("uses", "")).startswith("actions/download-artifact")
    ]
    assert [(s.get("with") or {}).get("name") for s in downloads] == [
        "${{ needs.test-plan.outputs.plan_artifact }}"
    ]
    assert not any("pattern" in (s.get("with") or {}) for s in downloads)
    judge = steps["Judge"]["env"]
    assert judge["PLAN_RESULT"] == "${{ needs.test-plan.result }}"
    assert judge["SHARDS_RESULT"] == "${{ needs.test-shard.result }}"
    for s in ("Check every test ran in exactly one shard", "Account for retried tests"):
        assert steps[s]["continue-on-error"] is True
    assert {
        "skip-floor": jobs["skip-floor"]["needs"],
        "flaky-report": jobs["flaky-report"]["needs"],
    } == {"skip-floor": "test", "flaky-report": "test"}


def test_a_shard_that_skipped_its_tests_still_records_why():
    """A setup failure leaves tests 'skipped': the record still uploads, so gather
    reads 'incomplete' rather than nothing it could mistake for success."""
    record = _named(_wf()["test-shard"])["Record the shard outcome"]
    assert record["env"]["TESTS_OUTCOME"] == "${{ steps.tests.outcome }}"
    assert '--tests "$TESTS_OUTCOME"' in record["run"]
