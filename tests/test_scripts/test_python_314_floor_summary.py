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
    step = _step()
    assert "!cancelled()" in step["if"]
    assert "steps.floor.outcome != 'success'" in step["if"]
    assert "NOT JUDGED" in step["run"]
    assert '>> "$GITHUB_STEP_SUMMARY"' in step["run"]


@pytest.mark.parametrize(
    ("tests", "base", "expected"),
    [
        ("", "", "the tests did not run"),
        ("success", "", "the base search did not succeed"),
        ("failure", "failure", "the base search did not succeed"),
        ("failure", "success", "the comparison did not succeed"),
        ("skipped", "success", "the tests were skipped"),
    ],
)
def test_summary_names_why_the_floor_did_not_judge(tmp_path, tests, base, expected):
    step = _step()
    summary = tmp_path / "summary"
    env = {**os.environ, "GITHUB_STEP_SUMMARY": str(summary), "TESTS_OUTCOME": tests, "BASE_OUTCOME": base}
    run = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", step["run"]], env=env, capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    assert f"Skipped tests: NOT JUDGED ({expected})" in summary.read_text()
