"""The weekly 3.14 job must say when its skip floor did not judge anything."""

import os
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/test-python-314.yml"


def _step():
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["test-python-314"]["steps"]
    return next(step for step in steps if step.get("name") == "Report an unjudged skip floor")


def test_summary_step_is_guarded_by_the_floor_outcome():
    steps = yaml.safe_load(WORKFLOW.read_text())["jobs"]["test-python-314"]["steps"]
    step_ids = {s.get("id") for s in steps}
    # Every steps.<id> the summary step (or any step) references must exist in
    # this job; actionlint flags references to steps this job never defines.
    for s in steps:
        for ref in (s.get("if") or "").split("steps.")[1:]:
            assert ref.split(".")[0] in step_ids, s.get("name")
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
