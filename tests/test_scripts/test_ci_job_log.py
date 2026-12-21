"""Tests for scripts/ci_job_log.py — complete CI log retrieval (#1800)."""

import importlib.util
import json
import sys
from pathlib import Path

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "ci_job_log.py"
_spec = importlib.util.spec_from_file_location("ci_job_log", _SCRIPT)
_mod = importlib.util.module_from_spec(_spec)
sys.modules["ci_job_log"] = _mod
_spec.loader.exec_module(_mod)

JOBS = {"jobs": [{"name": "test", "databaseId": 4242}, {"name": "lint", "databaseId": 4243}]}
SUMMARY = "= 1 failed, 23166 passed, 95 skipped in 1833.82s (0:30:33) ="
FULL_LOG = (
    "some output\ntests/test_x.py::test_a PASSED [ 45%]\n"
    "tests/test_x.py::test_b FAILED [ 99%]\nmore output\n"
    "FAILED tests/test_x.py::test_b - assert 1 == 2\n" + SUMMARY + "\n"
)
TRUNCATED_LOG = "some output\ntests/test_x.py::test_a PASSED [ 45%]\n"


def _fake_gh(log=FULL_LOG, *, run_rc=0, repo_rc=0, api_rc=0, jobs=JOBS):
    def gh(argv):
        if argv[:2] == ["run", "view"]:
            return (run_rc, json.dumps(jobs) if run_rc == 0 else "", "boom" if run_rc else "")
        if argv[:2] == ["repo", "view"]:
            return (repo_rc, "owner/repo\n" if repo_rc == 0 else "", "boom" if repo_rc else "")
        if argv[0] == "api":
            assert "--allow-escape-sequences" in argv, "the raw-body flag is required"
            assert "actions/jobs/4242/logs" in argv[1]
            return (api_rc, log if api_rc == 0 else "", "boom" if api_rc else "")
        raise AssertionError(f"unexpected gh call {argv}")
    return gh


def test_happy_path_writes_log_and_surfaces_summary(tmp_path, capsys):
    out = tmp_path / "log.txt"
    rc = _mod.main(["99", "test", "--out", str(out)], gh=_fake_gh())
    assert rc == 0
    assert out.read_text() == FULL_LOG
    printed = capsys.readouterr().out
    assert SUMMARY in printed
    assert "FAILED tests/test_x.py::test_b" in printed


def test_missing_summary_is_loudly_flagged_as_truncation(tmp_path, capsys):
    out = tmp_path / "log.txt"
    rc = _mod.main(["99", "test", "--out", str(out)], gh=_fake_gh(log=TRUNCATED_LOG))
    assert rc == 1, "a summary-less log is the server-side truncation signature"
    err = capsys.readouterr().err
    assert "truncat" in err.lower() and "summary" in err.lower()


def test_unknown_job_names_the_available_jobs(tmp_path, capsys):
    rc = _mod.main(["99", "nope", "--out", str(tmp_path / "x")], gh=_fake_gh())
    assert rc == 2
    assert "lint" in capsys.readouterr().err


def test_gh_failures_exit_nonzero_with_readable_messages(tmp_path, capsys):
    for kwargs in ({"run_rc": 1}, {"repo_rc": 1}, {"api_rc": 1}):
        rc = _mod.main(["99", "test", "--out", str(tmp_path / "x")], gh=_fake_gh(**kwargs))
        assert rc == 2, kwargs
        assert "ci_job_log:" in capsys.readouterr().err


def test_empty_log_body_is_an_error_not_a_silent_file(tmp_path, capsys):
    rc = _mod.main(["99", "test", "--out", str(tmp_path / "x")], gh=_fake_gh(log=""))
    assert rc == 2
    assert "empty" in capsys.readouterr().err


def test_gh_without_the_escape_flag_falls_back(tmp_path):
    """Older gh builds lack --allow-escape-sequences (this VM's does); the
    helper retries without it rather than dying on the flag itself."""
    calls = []

    def gh(argv):
        calls.append(argv)
        if argv[:2] == ["run", "view"]:
            return (0, json.dumps(JOBS), "")
        if argv[:2] == ["repo", "view"]:
            return (0, "owner/repo\n", "")
        if argv[0] == "api":
            if "--allow-escape-sequences" in argv:
                return (2, "", "unknown flag: --allow-escape-sequences")
            return (0, FULL_LOG, "")
        raise AssertionError(argv)

    rc = _mod.main(["99", "test", "--out", str(tmp_path / "x")], gh=gh)
    assert rc == 0
    apis = [c for c in calls if c[0] == "api"]
    assert len(apis) == 2 and "--allow-escape-sequences" in apis[0] and "--allow-escape-sequences" not in apis[1]
