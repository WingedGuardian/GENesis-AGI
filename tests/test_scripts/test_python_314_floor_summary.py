"""The weekly 3.14 job must say when its skip floor did not judge anything."""

import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/test-python-314.yml"


def _steps():
    return yaml.safe_load(WORKFLOW.read_text())["jobs"]["test-python-314"]["steps"]


def _step(name="Report an unjudged skip floor"):
    return next(s for s in _steps() if s.get("name") == name)


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        yield from (item for v in value.values() for item in _strings(v))
    elif isinstance(value, list):
        yield from (item for v in value for item in _strings(v))


def test_workflow_step_refs_and_upload_flag():
    steps = _steps()
    step_ids = {s.get("id") for s in steps if s.get("id")}
    for s in steps:
        for text in _strings(s):
            for ref in re.findall(r"steps\.([A-Za-z0-9_-]+)", text):
                assert ref in step_ids, (s.get("name"), ref)
    upload = next(s for s in steps if s.get("name") == "Preserve the test report")
    assert upload["with"]["if-no-files-found"] == "error"
    names = [s.get("name") for s in steps]
    assert names.index("Skip floor") + 1 == names.index("Skip floor seeds a base")
    assert names.index("Report an unjudged skip floor") > names.index("Skip floor seeds a base")
    step = _step()
    assert "!cancelled()" in step["if"]
    assert "steps.floor.outcome != 'success'" in step["if"]
    assert "steps.skip_base.outcome == 'failure'" in step["if"]
    assert step["env"]["FLOOR_SUMMARY_WRITTEN"] == "${{ steps.floor.outputs.summary_written }}"


@pytest.mark.parametrize(
    ("tests", "skip_base", "floor", "expected"),
    [
        ("", "", "", "Skipped tests: NOT JUDGED (the tests did not finish (did not run))"),
        ("skipped", "skipped", "skipped", "Skipped tests: NOT JUDGED (the tests did not finish (skipped))"),
        ("success", "failure", "skipped", "Skipped tests: NOT JUDGED (finding the previous 3.14 report failed)"),
        ("failure", "failure", "skipped", "Skipped tests: NOT JUDGED (finding the previous 3.14 report failed)"),
        ("success", "success", "failure", "Skipped tests: NOT JUDGED (the skip floor step failed before writing a summary)"),
        ("failure", "success", "skipped", "Skipped tests: NOT JUDGED (the skip floor step did not run (skipped))"),
    ],
)
def test_summary_names_why_the_floor_did_not_judge(tmp_path, tests, skip_base, floor, expected):
    step = _step()
    summary = tmp_path / "reporter-summary"
    env = {
        **os.environ,
        "GITHUB_STEP_SUMMARY": str(summary),
        "TESTS_OUTCOME": tests,
        "SKIP_BASE_OUTCOME": skip_base,
        "FLOOR_OUTCOME": floor,
        "FLOOR_SUMMARY_WRITTEN": "",
    }
    run = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", step["run"]], env=env, capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    assert expected in summary.read_text()


def test_summary_skips_writing_when_skip_floor_signaled_summary_written(tmp_path):
    """GitHub Actions gives each step its own GITHUB_STEP_SUMMARY file, so the
    reporter must rely on the floor step's summary_written output rather than
    grepping its own empty summary file."""
    floor_step = _step("Skip floor")
    assert "summary_written=true" in floor_step["run"]

    reporter = _step("Report an unjudged skip floor")
    reporter_summary = tmp_path / "reporter-summary"
    env = {
        **os.environ,
        "GITHUB_STEP_SUMMARY": str(reporter_summary),
        "TESTS_OUTCOME": "success",
        "SKIP_BASE_OUTCOME": "success",
        "FLOOR_OUTCOME": "failure",
        "FLOOR_SUMMARY_WRITTEN": "true",
    }
    run = subprocess.run(["bash", "-e", "-o", "pipefail", "-c", reporter["run"]], env=env, capture_output=True, text=True)
    assert run.returncode == 0, run.stderr
    assert not reporter_summary.exists()
