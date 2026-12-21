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
SUMMARY = "====== 1 failed, 23166 passed, 95 skipped in 1833.82s (0:30:33) ======"


def _ts(line: str, tick: int = 0) -> str:
    """Every line of a real jobs-logs body carries the runner's timestamp."""
    return f"2026-12-21T17:36:15.{tick:07d}Z {line}"


FULL_LOG = "\n".join(
    [
        _ts("some output", 1),
        _ts("tests/test_x.py::test_a PASSED [ 45%]", 2),
        _ts("tests/test_x.py::test_b FAILED [ 99%]", 3),
        _ts("more output", 4),
        _ts("FAILED tests/test_x.py::test_b - assert 1 == 2", 5),
        _ts(SUMMARY, 6),
    ]
) + "\n"
TRUNCATED_LOG = _ts("some output", 1) + "\n" + _ts("tests/test_x.py::test_a PASSED [ 45%]", 2) + "\n"


def _fake_gh(log=FULL_LOG, *, run_rc=0, repo_rc=0, api_rc=0, jobs=JOBS):
    def gh(argv):
        if argv[:2] == ["run", "view"]:
            return (run_rc, json.dumps(jobs) if run_rc == 0 else "", "boom" if run_rc else "")
        if argv[:2] == ["repo", "view"]:
            return (repo_rc, "owner/repo\n" if repo_rc == 0 else "", "boom" if repo_rc else "")
        if argv[0] == "api":
            assert "--allow-escape-sequences" in argv, "the raw-body flag is required"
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


def test_timestamped_real_log_lines_are_matched(tmp_path, capsys):
    """The timestamp prefix is not optional realism: without stripping it the
    anchored summary and failure patterns can never fire, and a complete log
    reads as truncated (Devin Review on #5978). The fixture above carries the
    prefix on every line, so the happy path IS this regression test — the
    extraction ran on content, not on the prefix."""
    out = tmp_path / "log.txt"
    rc = _mod.main(["99", "test", "--out", str(out)], gh=_fake_gh())
    assert rc == 0, capsys.readouterr().err


def test_missing_summary_is_loudly_flagged_as_truncation(tmp_path, capsys):
    out = tmp_path / "log.txt"
    rc = _mod.main(["99", "test", "--out", str(out)], gh=_fake_gh(log=TRUNCATED_LOG))
    assert rc == 1, "a summary-less log is the server-side truncation signature"
    err = capsys.readouterr().err
    assert "truncat" in err.lower() and "summary" in err.lower()


def test_the_truncation_warning_names_the_runs_jobs(tmp_path, capsys):
    """A bare 'test' in this repo's CI resolves to the short aggregation shim,
    not the pytest shards — the warning must hand the operator the shard
    family name instead of leaving the dead end implicit."""
    out = tmp_path / "log.txt"
    rc = _mod.main(["99", "test", "--out", str(out)], gh=_fake_gh(log=TRUNCATED_LOG))
    assert rc == 1
    err = capsys.readouterr().err
    assert "lint" in err, "the warning lists every job in the run"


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


def test_an_existing_output_file_is_never_overwritten(tmp_path, capsys):
    """After a rerun the earlier attempt's log is no longer served for the
    job, so the file on disk can be the only copy — a default re-run must
    refuse rather than destroy it (Devin Review on #5978)."""
    out = tmp_path / "log.txt"
    out.write_text("the only copy of attempt one")
    rc = _mod.main(["99", "test", "--out", str(out)], gh=_fake_gh())
    assert rc == 2
    assert "refusing to overwrite" in capsys.readouterr().err
    assert out.read_text() == "the only copy of attempt one"


SHARD_JOBS = {
    "jobs": [
        {"name": "test", "databaseId": 4240},
        {"name": "test-shard (1)", "databaseId": 4251},
        {"name": "test-shard (2)", "databaseId": 4252},
    ]
}
SHARD1_LOG = _ts("shard one output", 1) + "\n" + _ts(
    "FAILED tests/test_a.py::test_one - boom", 2
) + "\n" + _ts("== 1 failed, 10 passed in 5s ==", 3) + "\n"
SHARD2_LOG = _ts("shard two output", 1) + "\n" + _ts("== 11 passed in 5s ==", 2) + "\n"


def _shard_gh():
    bodies = {4251: SHARD1_LOG, 4252: SHARD2_LOG, 4240: _ts("aggregate\n", 1)}

    def gh(argv):
        if argv[:2] == ["run", "view"]:
            return (0, json.dumps(SHARD_JOBS), "")
        if argv[:2] == ["repo", "view"]:
            return (0, "owner/repo\n", "")
        if argv[0] == "api":
            job_id = int(argv[1].split("jobs/")[1].split("/")[0])
            return (0, bodies[job_id], "")
        raise AssertionError(f"unexpected gh call {argv}")
    return gh


def test_a_matrix_family_name_fans_out_to_every_instance(tmp_path, capsys, monkeypatch):
    """'test-shard' matches 'test-shard (1)' and 'test-shard (2)' — a sharded
    suite's failures are spread across the shards, so one shard's log is
    never the answer."""
    monkeypatch.chdir(tmp_path)
    rc = _mod.main(["99", "test-shard"], gh=_shard_gh())
    assert rc == 0
    one = tmp_path / "ci-job-99-test-shard-1.log"
    two = tmp_path / "ci-job-99-test-shard-2.log"
    assert one.read_text() == SHARD1_LOG and two.read_text() == SHARD2_LOG
    printed = capsys.readouterr().out
    assert "FAILED tests/test_a.py::test_one" in printed
    assert "test-shard (2)" in printed


def test_matrix_matching_does_not_steal_prefix_collisions(tmp_path, capsys, monkeypatch):
    """'test' must not fan out to 'test-shard (1)': the shard family is a
    different job, not an instance of the aggregation shim."""
    monkeypatch.chdir(tmp_path)
    rc = _mod.main(["99", "test"], gh=_shard_gh())
    assert (tmp_path / "ci-job-99-test.log").exists()
    assert not (tmp_path / "ci-job-99-test-shard-1.log").exists()
    assert rc == 1, "the shim's log has no pytest summary — loudly, not silently"


def test_out_with_a_multi_job_match_is_an_error_not_a_half_write(tmp_path, capsys):
    rc = _mod.main(["99", "test-shard", "--out", str(tmp_path / "x")], gh=_shard_gh())
    assert rc == 2
    assert "2 jobs match" in capsys.readouterr().err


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
