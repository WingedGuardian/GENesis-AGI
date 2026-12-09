"""Tests for the guardian-gateway.sh ``canary-status`` read-only verb (#4930).

Runs the REAL gateway script against a throwaway ``$HOME`` and state dir. The
verb reads two files the Guardian writes (``cc_canary.json``, and
``deploy_state.json`` for ``deployed_at``) with the system python, never the
guardian venv, and never runs the canary: a stub venv python that would print a
marker proves the venv is not touched. Missing or malformed files read as null,
and the output is always one valid JSON object.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path

_GATEWAY = Path(__file__).resolve().parents[2] / "scripts" / "guardian-gateway.sh"
_CANARY = {
    "last_run_at": "2026-12-01T05:27:00+00:00",
    "ok": True,
    "status": "ok",
    "reason": "ok",
    "alerted": False,
}


def _run(home: Path, state: Path | None = None, *, bindir: Path | None = None, cwd: Path | None = None):
    # A fixed PATH, so a real `claude` on the test machine never leaks in.
    path = (f"{bindir}:" if bindir else "") + "/usr/bin:/bin"
    env = {**os.environ, "HOME": str(home), "SSH_ORIGINAL_COMMAND": "canary-status", "PATH": path}
    env.pop("GUARDIAN_STATE_DIR", None)
    if state is not None:
        env["GUARDIAN_STATE_DIR"] = str(state)
    return subprocess.run(
        ["bash", str(_GATEWAY)], env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL,
        cwd=cwd, timeout=60,
    )


def _state(home: Path) -> Path:
    d = home / ".local" / "state" / "genesis-guardian"
    d.mkdir(parents=True)
    return d


def _venv_trap(home: Path) -> None:
    py = home / ".local" / "share" / "genesis-guardian" / ".venv" / "bin" / "python"
    py.parent.mkdir(parents=True)
    py.write_text("#!/bin/sh\necho VENV_RAN\n")
    py.chmod(0o755)


def test_both_files_present(tmp_path):
    st = _state(tmp_path)
    _venv_trap(tmp_path)
    (st / "cc_canary.json").write_text(json.dumps(_CANARY))
    (st / "deploy_state.json").write_text(
        json.dumps({"deployed_commit": "abc1234", "deployed_at": "2026-12-01T20:47:00+00:00"})
    )
    proc = _run(tmp_path)
    assert proc.returncode == 0, proc.stderr
    assert "VENV_RAN" not in proc.stdout
    out = json.loads(proc.stdout)
    assert out == {
        "ok": True,
        "action": "canary-status",
        "canary": _CANARY,
        "guardian_deployed_at": "2026-12-01T20:47:00+00:00",
        "cc_binary_changed_at": None,
        "cc_binary_id": None,
        "cc_token_changed_at": None,
        "cc_token_present": False,
    }


def test_never_run_and_never_deployed_read_as_null(tmp_path):
    _state(tmp_path)
    out = json.loads(_run(tmp_path).stdout)
    assert out["ok"] is True and out["canary"] is None and out["guardian_deployed_at"] is None


def test_no_state_dir_at_all(tmp_path):
    proc = _run(tmp_path)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["canary"] is None and out["guardian_deployed_at"] is None


def test_malformed_files_read_as_null_and_output_stays_json(tmp_path):
    st = _state(tmp_path)
    (st / "cc_canary.json").write_text("{not json")
    (st / "deploy_state.json").write_text('["a list, not an object"]')
    proc = _run(tmp_path)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["canary"] is None and out["guardian_deployed_at"] is None


def test_a_non_string_deployed_at_reads_as_null(tmp_path):
    st = _state(tmp_path)
    (st / "deploy_state.json").write_text(json.dumps({"deployed_at": 12345}))
    assert json.loads(_run(tmp_path).stdout)["guardian_deployed_at"] is None


def test_only_the_exact_verb_routes(tmp_path):
    _state(tmp_path)
    env = {**os.environ, "HOME": str(tmp_path), "SSH_ORIGINAL_COMMAND": "canary-status extra"}
    env.pop("GUARDIAN_STATE_DIR", None)
    proc = subprocess.run(
        ["bash", str(_GATEWAY)], env=env, capture_output=True, text=True, stdin=subprocess.DEVNULL
    )
    assert proc.returncode != 0 and '"canary"' not in proc.stdout


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).isoformat()


def _binary(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)
    return path


def test_cc_binary_and_token_change_times_are_reported(tmp_path):
    st = _state(tmp_path)
    binary = _binary(tmp_path / "opt" / "claude")
    (st / "cc_canary.json").write_text(json.dumps({**_CANARY, "cc_binary": str(binary)}))
    tok = st / "shared" / "guardian"
    tok.mkdir(parents=True)
    (tok / "cc_oauth_token.env").write_text("X=never-read\n")
    out = json.loads(_run(tmp_path).stdout)
    for key in ("cc_binary_changed_at", "cc_token_changed_at"):
        assert isinstance(out[key], str) and out[key].endswith("+00:00"), out
    assert out["cc_token_present"] is True
    assert "never-read" not in json.dumps(out)


def test_the_binary_is_the_one_the_canary_ran_not_this_paths_claude(tmp_path):
    # A `claude` on the gateway's PATH is not what the canary ran: with no recorded
    # binary the time is unknown, never the PATH binary's (#5278).
    st = _state(tmp_path)
    bindir = tmp_path / "bin"
    _binary(bindir / "claude")
    (st / "cc_canary.json").write_text(json.dumps(_CANARY))
    assert json.loads(_run(tmp_path, bindir=bindir).stdout)["cc_binary_changed_at"] is None


def test_a_vanished_or_relative_recorded_binary_reads_as_null(tmp_path):
    st = _state(tmp_path)
    for recorded in (str(tmp_path / "gone" / "claude"), "claude"):
        (st / "cc_canary.json").write_text(json.dumps({**_CANARY, "cc_binary": recorded}))
        assert json.loads(_run(tmp_path).stdout)["cc_binary_changed_at"] is None


def test_relinking_the_binary_to_an_older_version_counts_as_a_change(tmp_path):
    # Repointing the link to an already-installed version leaves the target's ctime
    # old; the link's own ctime must still move the reported time (#5278).
    st = _state(tmp_path)
    old_version = _binary(tmp_path / "versions" / "1.0")
    time.sleep(1.1)  # every later change is strictly newer than the old version's ctime
    new_version = _binary(tmp_path / "versions" / "2.0")
    link = tmp_path / "bin" / "claude"
    link.parent.mkdir()
    link.symlink_to(new_version)
    (st / "cc_canary.json").write_text(json.dumps({**_CANARY, "cc_binary": str(link)}))
    time.sleep(1.1)
    link.unlink()
    link.symlink_to(old_version)
    after = json.loads(_run(tmp_path).stdout)["cc_binary_changed_at"]
    # The link's own change is what is reported, not the older target's ctime.
    assert after == _iso(os.lstat(link).st_ctime)
    assert after > _iso(os.stat(old_version).st_ctime)


def test_a_link_chain_reports_its_newest_hop(tmp_path):
    st = _state(tmp_path)
    target = _binary(tmp_path / "versions" / "2.0")
    link = tmp_path / "bin" / "claude"
    link.parent.mkdir()
    link.symlink_to(Path("..") / "share" / "claude")  # relative, to a hop made later
    time.sleep(1.1)
    hop = tmp_path / "share" / "claude"
    hop.parent.mkdir()
    hop.symlink_to(target)  # the middle hop is the newest change
    (st / "cc_canary.json").write_text(json.dumps({**_CANARY, "cc_binary": str(link)}))
    reported = json.loads(_run(tmp_path).stdout)["cc_binary_changed_at"]
    assert reported == _iso(os.lstat(hop).st_ctime)
    assert reported > _iso(max(os.lstat(link).st_ctime, os.stat(target).st_ctime))


def test_a_repointed_directory_in_the_path_changes_the_binary_identity(tmp_path):
    # A "current" directory link swapped to an installed version changes no ctime
    # the hop walk reads; the file identity it reports still changes (#5278).
    st = _state(tmp_path)
    for version in ("1.0", "2.0"):
        _binary(tmp_path / "versions" / version / "bin" / "claude")
    current = tmp_path / "versions" / "current"
    current.symlink_to(tmp_path / "versions" / "2.0")
    recorded = current / "bin" / "claude"
    (st / "cc_canary.json").write_text(json.dumps({**_CANARY, "cc_binary": str(recorded)}))
    before = json.loads(_run(tmp_path).stdout)["cc_binary_id"]
    current.unlink()
    current.symlink_to(tmp_path / "versions" / "1.0")
    after = json.loads(_run(tmp_path).stdout)["cc_binary_id"]
    assert before[0].endswith("/2.0/bin/claude") and after[0].endswith("/1.0/bin/claude")
    assert before != after


def test_a_removed_token_reads_as_absent(tmp_path):
    st = _state(tmp_path)
    tok = st / "shared" / "guardian"
    tok.mkdir(parents=True)
    out = json.loads(_run(tmp_path).stdout)
    assert out["cc_token_present"] is False and out["cc_token_changed_at"] is None


def test_a_fifo_state_file_does_not_hang(tmp_path):
    st = _state(tmp_path)
    os.mkfifo(st / "cc_canary.json")
    proc = _run(tmp_path)
    assert proc.returncode == 0 and json.loads(proc.stdout)["canary"] is None


def test_a_non_finite_value_cannot_make_invalid_json(tmp_path):
    st = _state(tmp_path)
    (st / "cc_canary.json").write_text('{"last_run_at": NaN, "ok": true}')
    proc = _run(tmp_path)
    out = json.loads(proc.stdout, parse_constant=lambda c: (_ for _ in ()).throw(ValueError(c)))
    assert out["canary"] is None


def test_a_planted_module_in_the_working_directory_is_not_imported(tmp_path):
    _state(tmp_path)
    work = tmp_path / "cwd"
    work.mkdir()
    (work / "json.py").write_text("print('SHADOWED')\n")
    proc = _run(tmp_path, cwd=work)
    assert "SHADOWED" not in proc.stdout and json.loads(proc.stdout)["ok"] is True


def test_guardian_state_dir_is_honoured(tmp_path):
    custom = tmp_path / "custom-state"
    custom.mkdir()
    (custom / "cc_canary.json").write_text(json.dumps(_CANARY))
    out = json.loads(_run(tmp_path, state=custom).stdout)
    assert out["canary"] == _CANARY
