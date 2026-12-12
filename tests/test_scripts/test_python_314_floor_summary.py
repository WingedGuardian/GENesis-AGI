"""The weekly 3.14 job must say when its skip floor did not judge anything."""

import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/test-python-314.yml"


def _step():
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["test-python-314"]["steps"]
    return next(step for step in steps if step.get("name") == "Report an unjudged skip floor")


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        yield from (item for v in value.values() for item in _strings(v))
    elif isinstance(value, list):
        yield from (item for v in value for item in _strings(v))


def test_summary_step_is_guarded_by_the_floor_outcome():
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["test-python-314"]["steps"]
    step_ids = {s.get("id") for s in steps if s.get("id")}
    # Every steps.<id> any step references -- in its `if`, `env`, `run`, or
    # `with` -- must exist in this job; actionlint flags references to steps
    # this job never defines, and GitHub evaluates those as empty strings.
    for s in steps:
        for text in _strings(s):
            for ref in re.findall(r"steps\.([A-Za-z0-9_-]+)", text):
                assert ref in step_ids, (s.get("name"), ref)
    step = _step()
    assert "!cancelled()" in step["if"]
    assert "steps.dormancy_guard.outcome != 'success'" in step["if"]
    assert "steps.floor" not in step["if"]
    assert "skip_base" not in str(step)
    assert "NOT JUDGED" in step["run"]
    assert '>> "$GITHUB_STEP_SUMMARY"' in step["run"]


@pytest.mark.parametrize(
    ("tests", "guard", "expected"),
    [
        ("", "", "the tests did not run"),
        ("success", "failure", "the skip ceiling check did not succeed"),
        ("failure", "failure", "the skip ceiling check did not succeed"),
        ("failure", "skipped", "the skip ceiling check was skipped"),
        ("skipped", "skipped", "the tests were skipped"),
    ],
)
def test_summary_names_why_the_floor_did_not_judge(tmp_path, tests, guard, expected):
    step = _step()
    summary = tmp_path / "summary"
    env = {**os.environ, "GITHUB_STEP_SUMMARY": str(summary), "TESTS_OUTCOME": tests, "GUARD_OUTCOME": guard}
    run = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", step["run"]], env=env, capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    assert f"Skipped tests: NOT JUDGED ({expected})" in summary.read_text()


def test_dormancy_guard_ceiling_is_read_from_ci_yml():
    ci = ROOT / ".github/workflows/ci.yml"
    ceiling = subprocess.run(
        ["bash", "-c",
         "sed -n 's/.*check_skip_ceiling\\.py \"\\$GENESIS_JUNIT_REPORT\" --ceiling \\([0-9][0-9]*\\).*/\\1/p' "
         + str(ci)],
        capture_output=True, text=True,
    ).stdout.strip()
    # The main suite's check_skip_ceiling.py call (the one using
    # $GENESIS_JUNIT_REPORT, distinct from the scrapling call) must yield a
    # ceiling, otherwise the dormancy guard always refuses to measure.
    assert ceiling, "dormancy guard could not read the skip ceiling from ci.yml"
    assert ceiling.isdigit(), ceiling


def test_preserve_step_fails_when_the_report_is_missing():
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["test-python-314"]["steps"]
    step = next(s for s in steps if s.get("name") == "Preserve the test report")
    # upload-artifact's default (warn) succeeds when it finds no files, which
    # is how a run can list no artifacts while the upload step stays green.
    assert step["with"]["if-no-files-found"] == "error"


def test_missing_report_is_flagged(tmp_path):
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["test-python-314"]["steps"]
    step = next(s for s in steps if s.get("name") == "Verify the test report exists")
    assert "!cancelled()" in step["if"]
    command = ["bash", "-e", "-o", "pipefail", "-c", step["run"]]

    missing_summary = tmp_path / "missing"
    env = {**os.environ, "GITHUB_STEP_SUMMARY": str(missing_summary)}
    run = subprocess.run(command, env=env, cwd=tmp_path, capture_output=True, text=True)
    assert run.returncode != 0
    assert "Test report missing" in missing_summary.read_text()

    (tmp_path / "junit.xml").write_text("<testsuite />")
    present_summary = tmp_path / "present"
    env = {**os.environ, "GITHUB_STEP_SUMMARY": str(present_summary)}
    run = subprocess.run(command, env=env, cwd=tmp_path, capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    assert "Test report present" in present_summary.read_text()
