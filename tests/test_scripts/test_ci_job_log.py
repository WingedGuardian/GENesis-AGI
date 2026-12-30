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
    job, so the file on disk can be the only copy. The fetch must not destroy
    it — and must not be BLOCKED by it either, or one saved shard would wedge
    the rest of a family: the new body goes to the next free -2 name, the
    write line naming it so nothing is implicit (Devin Review on #5978)."""
    out = tmp_path / "log.txt"
    out.write_text("the only copy of attempt one")
    rc = _mod.main(["99", "test", "--out", str(out)], gh=_fake_gh())
    assert rc == 0
    assert out.read_text() == "the only copy of attempt one"
    assert (tmp_path / "log-2.txt").read_text() == FULL_LOG
    assert "log-2.txt" in capsys.readouterr().out


def test_a_file_appearing_during_the_fetch_is_not_truncated(tmp_path, capsys):
    """The output name is claimed at write time, not by an exists() check
    before the network fetch: an overlapping run with the same --out can
    save its log in between, and a plain write would silently truncate it
    while both runs exit 0 (Codex review on #5978)."""
    out = tmp_path / "log.txt"
    inner = _fake_gh()

    def gh(argv):
        if argv[0] == "api":
            out.write_bytes(b"the other run's log")
        return inner(argv)

    rc = _mod.main(["99", "test", "--out", str(out)], gh=gh)
    assert rc == 0
    assert out.read_bytes() == b"the other run's log"
    assert (tmp_path / "log-2.txt").read_text() == FULL_LOG
    assert f"to {tmp_path / 'log-2.txt'}" in capsys.readouterr().out


def test_a_saved_shard_does_not_block_the_rest_of_the_family(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "ci-job-99-test-shard-1.log").write_text("kept")
    rc = _mod.main(["99", "test-shard"], gh=_shard_gh())
    assert rc == 0
    assert (tmp_path / "ci-job-99-test-shard-1.log").read_text() == "kept"
    assert (tmp_path / "ci-job-99-test-shard-1-2.log").read_text() == SHARD1_LOG
    assert (tmp_path / "ci-job-99-test-shard-2.log").read_text() == SHARD2_LOG


def test_colliding_normalized_names_write_distinct_files(tmp_path, capsys, monkeypatch):
    """'sh (a/b)' and 'sh (a-b)' both normalize toward sh-a-b: two jobs, two
    bodies, and neither may replace the other (Devin Review on #5978)."""
    jobs = {"jobs": [
        {"name": "sh (a/b)", "databaseId": 1},
        {"name": "sh (a-b)", "databaseId": 2},
    ]}
    bodies = {1: _ts("one\n", 1) + _ts("== 1 passed in 1s ==", 2) + "\n",
              2: _ts("two\n", 1) + _ts("== 2 passed in 1s ==", 2) + "\n"}

    def gh(argv):
        if argv[:2] == ["run", "view"]:
            return (0, json.dumps(jobs), "")
        if argv[:2] == ["repo", "view"]:
            return (0, "owner/repo\n", "")
        if argv[0] == "api":
            job_id = int(argv[1].split("jobs/")[1].split("/")[0])
            return (0, bodies[job_id], "")
        raise AssertionError(argv)

    monkeypatch.chdir(tmp_path)
    rc = _mod.main(["99", "sh"], gh=gh)
    assert rc == 0
    logs = sorted(p.read_text() for p in tmp_path.glob("ci-job-99-*.log"))
    assert len(logs) == 2 and any("one" in t for t in logs) and any("two" in t for t in logs), logs


def test_printed_lines_cannot_drive_the_operators_terminal(tmp_path, capsys):
    """A pull request's test output is attacker-controlled; printed verbatim,
    an escape sequence in a FAILED line reaches the operator's terminal.
    Printing escapes control characters; the saved file stays raw."""
    evil = "FAILED tests/x.py::t - \x1b]52;c;aWd0\x07\x1b[8;0;0t boom"
    log = _ts(evil, 1) + "\n" + _ts(SUMMARY, 2) + "\n"
    out = tmp_path / "log.txt"
    rc = _mod.main(["99", "test", "--out", str(out)], gh=_fake_gh(log=log))
    assert rc == 0
    printed = capsys.readouterr().out
    assert "\x1b" not in printed, "raw escape bytes must never reach the terminal"
    assert "\\x1b" in printed, "the escape is named visibly in the output"
    assert evil.split("\x1b")[0] in printed
    assert out.read_text() == log, "the saved file stays raw evidence"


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


def test_no_job_argument_fetches_the_shard_family(tmp_path, capsys, monkeypatch):
    """With no job named, the pytest shards are fetched, not the "test" shim."""
    monkeypatch.chdir(tmp_path)
    rc = _mod.main(["99"], gh=_shard_gh())
    assert rc == 0
    assert (tmp_path / "ci-job-99-test-shard-1.log").read_text() == SHARD1_LOG
    assert (tmp_path / "ci-job-99-test-shard-2.log").read_text() == SHARD2_LOG
    assert not list(tmp_path.glob("ci-job-99-test.log"))


def _fake_multi_gh(bodies):
    """Fake gh for a matrix family; a body of bytes/str is returned, and an
    Exception instance makes that job's api call fail with exit 1."""
    jobs = {"jobs": [
        {"name": f"test-shard ({i + 1})", "databaseId": job_id}
        for i, job_id in enumerate(bodies)
    ]}

    def gh(argv):
        if argv[:2] == ["run", "view"]:
            return (0, json.dumps(jobs), "")
        if argv[:2] == ["repo", "view"]:
            return (0, "owner/repo\n", "")
        if argv[0] == "api":
            job_id = int(argv[1].split("jobs/")[1].split("/")[0])
            body = bodies[job_id]
            if isinstance(body, Exception):
                return (1, "", str(body))
            return (0, body, "")
        raise AssertionError(argv)
    return gh


def test_skipped_only_and_quiet_summaries_count_as_complete(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for index, summary in enumerate([
        "=== 1 skipped in 0.01s ===",
        "1 skipped in 0.01s",
        "2 passed, 1 warning in 0.42s",
        "no tests ran in 0.01s",
        "=== 1 warning, 1 error in 0.10s ===",
        "1 passed, 2 subtests passed in 0.29s",
        "=== 2 failed, 1 subtest failed, 3 subtests skipped in 1.00s ===",
    ]):
        log = _ts("tests/test_x.py::test_a SKIPPED", 1) + "\n" + _ts(summary, 2) + "\n"
        before = set(tmp_path.glob("*.log"))
        rc = _mod.main(["99", "test-shard"], gh=_fake_multi_gh({4251: log, 4252: log}))
        assert rc == 0, (summary, capsys.readouterr().err)
        capsys.readouterr()
        assert len(set(tmp_path.glob("*.log")) - before) == 2, index


def test_colored_summary_and_failure_lines_are_analysed(tmp_path, capsys):
    colored_failed = "\x1b[31mFAILED tests/test_x.py::test_b - boom\x1b[0m"
    colored_summary = "\x1b[32m=== 1 failed, 2 passed in 4.00s ===\x1b[0m"
    log = _ts(colored_failed, 1) + "\n" + _ts(colored_summary, 2) + "\n"
    out = tmp_path / "log.txt"
    rc = _mod.main(["99", "test", "--out", str(out)], gh=_fake_gh(log=log))
    assert rc == 0, capsys.readouterr().err
    printed = capsys.readouterr().out
    assert "FAILED tests/test_x.py::test_b" in printed
    assert "1 failed, 2 passed" in printed
    assert out.read_text() == log


def test_earlier_summary_does_not_hide_truncated_second_pytest_run(tmp_path, capsys):
    header = "============================= test session starts =============================="
    log = (
        _ts(header, 1) + "\n" + _ts("=== 1 passed in 0.10s ===", 2) + "\n"
        + _ts(header, 3) + "\n" + _ts("tests/test_late.py::test_c", 4) + "\n"
    )
    out = tmp_path / "log.txt"
    rc = _mod.main(["99", "test", "--out", str(out)], gh=_fake_gh(log=log))
    assert rc == 1
    assert "'test'" in capsys.readouterr().err


def test_crlf_and_invalid_bytes_are_saved_verbatim(tmp_path, capsys):
    raw = (
        b"2026-12-21T17:36:15.0000001Z some output \xff\r\n"
        b"2026-12-21T17:36:15.0000002Z === 1 passed in 0.20s ===\r\n"
    )
    out = tmp_path / "log.txt"
    rc = _mod.main(["99", "test", "--out", str(out)], gh=_fake_gh(log=raw))
    assert rc == 0, capsys.readouterr().err
    assert out.read_bytes() == raw


def test_gh_returns_raw_stdout_bytes():
    import types

    calls = []

    def fake_run(argv, **kwargs):
        calls.append((argv, kwargs))
        return types.SimpleNamespace(returncode=0, stdout=b"line\r\n\xff", stderr=b"old \xff")

    original = _mod.subprocess.run
    _mod.subprocess.run = fake_run
    try:
        rc, out, err = _mod._gh(["api", "x"])
    finally:
        _mod.subprocess.run = original
    assert rc == 0 and out == b"line\r\n\xff" and "\ufffd" in err
    assert "text" not in calls[0][1]


def test_failed_fetch_does_not_stop_the_matrix_family(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    bodies = {
        4251: _ts("== 10 passed in 1s ==", 1) + "\n",
        4252: RuntimeError("fetch failed"),
        4253: _ts("== 11 passed in 1s ==", 1) + "\n",
    }
    jobs = {"jobs": [
        {"name": "test-shard (1)", "databaseId": 4251},
        {"name": "test-shard (2)", "databaseId": 4252},
        {"name": "test-shard (3)", "databaseId": 4253},
    ]}

    def gh(argv):
        if argv[:2] == ["run", "view"]:
            return (0, json.dumps(jobs), "")
        if argv[:2] == ["repo", "view"]:
            return (0, "owner/repo\n", "")
        if argv[0] == "api":
            job_id = int(argv[1].split("jobs/")[1].split("/")[0])
            body = bodies[job_id]
            if isinstance(body, Exception):
                return (1, "", str(body))
            return (0, body, "")
        raise AssertionError(argv)

    rc = _mod.main(["99", "test-shard"], gh=gh)
    assert rc == 2
    err = capsys.readouterr().err
    assert "test-shard (2)" in err and "fetch failed" in err
    assert (tmp_path / "ci-job-99-test-shard-1.log").exists()
    assert (tmp_path / "ci-job-99-test-shard-2.log").exists() is False
    assert (tmp_path / "ci-job-99-test-shard-3.log").exists()


def test_empty_fetch_does_not_stop_the_matrix_family(tmp_path, capsys, monkeypatch):
    monkeypatch.chdir(tmp_path)
    log = _ts("== 10 passed in 1s ==", 1) + "\n"
    rc = _mod.main(["99", "test-shard"], gh=_fake_multi_gh({4251: log, 4252: "", 4253: log}))
    assert rc == 2
    err = capsys.readouterr().err
    assert "test-shard (2)" in err and "empty" in err
    assert (tmp_path / "ci-job-99-test-shard-1.log").exists()
    assert (tmp_path / "ci-job-99-test-shard-3.log").exists()


def test_bytes_stdout_from_every_gh_call_builds_a_text_log_endpoint(tmp_path, capsys):
    """The real _gh keeps stdout as bytes. Repository metadata must be decoded
    before it is formatted into the jobs-logs route (Devin/Codex/CodeRabbit on #6217)."""
    seen = []
    jobs = {"jobs": [{"name": "test", "databaseId": 4242}]}
    body = FULL_LOG.encode("utf-8")

    def gh(argv):
        if argv[:2] == ["run", "view"]:
            repo = argv[argv.index("-R") + 1]
            assert isinstance(repo, str) and repo == "owner/repo", repo
            return (0, json.dumps(jobs).encode("utf-8"), "")
        if argv[:2] == ["repo", "view"]:
            return (0, b"owner/repo\n", "")
        if argv[0] == "api":
            seen.append(argv[1])
            return (0, body, "")
        raise AssertionError(f"unexpected gh call {argv}")

    out = tmp_path / "log.txt"
    rc = _mod.main(["99", "test", "--out", str(out)], gh=gh)
    assert rc == 0, capsys.readouterr().err
    assert seen == ["repos/owner/repo/actions/jobs/4242/logs"]
    assert out.read_bytes() == body


def test_non_summary_timed_lines_do_not_count_as_pytest_completion(tmp_path, capsys):
    """Retry warnings, traceback lines and FAILED report lines end in timed
    text but are not pytest summaries; unmatched framing is not either
    (Devin/Codex/CodeRabbit on #6217)."""
    for index, line in enumerate([
        "start_polling attempt 1 failed — retrying in 5s",
        "E       RuntimeError: request failed in 0.10s",
        "FAILED tests/test_x.py::test_a - failed in 0.01s",
        "=== 1 passed in 0.10s",
        "==== 1 passed in 0.10s",
    ]):
        log = _ts("some output", 1) + "\n" + _ts(line, 2) + "\n"
        out = tmp_path / f"log-{index}.txt"
        rc = _mod.main(["99", "test", "--out", str(out)], gh=_fake_gh(log=log))
        assert rc == 1, (line, capsys.readouterr().err)
        capsys.readouterr()


def test_osc8_hyperlink_keeps_the_failure_node_id(tmp_path, capsys):
    """An OSC-8 hyperlink ends at ESC-backslash; stripping must remove only the
    delimiters and keep the visible node ID (CodeRabbit on #6217)."""
    link = "\x1b]8;;https://example.invalid\x1b\\tests/test_x.py::test_b\x1b]8;;\x1b\\"
    log = _ts(f"FAILED {link} - boom", 1) + "\n" + _ts(SUMMARY, 2) + "\n"
    assert _mod._strip_ansi(f"FAILED {link} - boom") == "FAILED tests/test_x.py::test_b - boom"
    out = tmp_path / "log.txt"
    rc = _mod.main(["99", "test", "--out", str(out)], gh=_fake_gh(log=log))
    assert rc == 0, capsys.readouterr().err
    printed = capsys.readouterr().out
    assert "tests/test_x.py::test_b" in printed
    assert "\x1b" not in printed
    assert out.read_text() == log


def test_fetch_errors_print_before_a_later_write_failure(tmp_path, capsys, monkeypatch):
    """A fetch failure message must reach stderr before the next job's write can
    raise, not in a deferred loop (CodeRabbit on #6217)."""
    monkeypatch.chdir(tmp_path)
    ok_log = _ts("== 10 passed in 1s ==", 1) + "\n"
    for bad, expected in ((RuntimeError("fetch failed"), "fetch failed"), ("", "empty")):
        calls = {"n": 0}
        original = _mod._write_new

        def failing_write(path, raw, taken, calls=calls, original=original):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("disk full")
            return original(path, raw, taken)

        monkeypatch.setattr(_mod, "_write_new", failing_write)
        gh = _fake_multi_gh({4251: bad, 4252: ok_log})
        try:
            _mod.main(["99", "test-shard"], gh=gh)
        except OSError as exc:
            assert "disk full" in str(exc)
        else:
            raise AssertionError("expected OSError from the write")
        monkeypatch.setattr(_mod, "_write_new", original)
        err = capsys.readouterr().err
        assert "test-shard (1)" in err and expected in err

def test_captured_nested_pytest_banner_does_not_split_outer_session(tmp_path, capsys):
    header = "============================= test session starts =============================="
    log = "\n".join([
        _ts(header, 1),
        _ts("collecting ... collected 1 item", 2),
        _ts("=================================== FAILURES ===================================", 3),
        _ts("_____________________________ test_outer _____________________________", 4),
        _ts("----------------------------- Captured stdout call -----------------------------", 5),
        _ts(header, 6),
        _ts("1 passed in 0.01s", 7),
        _ts("=========================== short test summary info ============================", 8),
        _ts("FAILED tests/test_outer.py::test_outer - assert False", 9),
        _ts(SUMMARY, 10),
    ]) + "\n"
    out = tmp_path / "log.txt"
    rc = _mod.main(["99", "test", "--out", str(out)], gh=_fake_gh(log=log))
    assert rc == 0, capsys.readouterr().err


def test_captured_summary_does_not_mark_a_truncated_outer_run_complete(tmp_path, capsys):
    header = "============================= test session starts =============================="
    log = "\n".join([
        _ts(header, 1),
        _ts("collecting ... collected 1 item", 2),
        _ts("=================================== FAILURES ===================================", 3),
        _ts("_____________________________ test_outer _____________________________", 4),
        _ts("----------------------------- Captured stdout call -----------------------------", 5),
        _ts("1 passed in 0.01s", 6),
    ]) + "\n"
    out = tmp_path / "log.txt"
    rc = _mod.main(["99", "test", "--out", str(out)], gh=_fake_gh(log=log))
    assert rc == 1, "captured output summary must not stand in for the outer summary"


def test_collection_only_sessions_count_as_complete(tmp_path, capsys):
    header = "============================= test session starts =============================="
    for index, collected in enumerate([
        "1 test collected in 0.01s",
        "12 tests collected in 0.02s",
        "no tests collected in 0.01s",
    ]):
        log = (
            _ts(header, 1) + "\n"
            + _ts(collected, 2) + "\n"
            + _ts(header, 3) + "\n"
            + _ts("=== 2 passed in 0.10s ===", 4) + "\n"
        )
        out = tmp_path / f"log-{index}.txt"
        rc = _mod.main(["99", "test", "--out", str(out)], gh=_fake_gh(log=log))
        assert rc == 0, (collected, capsys.readouterr().err)
        capsys.readouterr()
