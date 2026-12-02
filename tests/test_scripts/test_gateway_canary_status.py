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
        "cc_token_changed_at": None,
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


def test_cc_binary_and_token_change_times_are_reported(tmp_path):
    st = _state(tmp_path)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (bindir / "claude").write_text("#!/bin/sh\n")
    (bindir / "claude").chmod(0o755)
    tok = st / "shared" / "guardian"
    tok.mkdir(parents=True)
    (tok / "cc_oauth_token.env").write_text("X=never-read\n")
    out = json.loads(_run(tmp_path, bindir=bindir).stdout)
    for key in ("cc_binary_changed_at", "cc_token_changed_at"):
        assert isinstance(out[key], str) and out[key].endswith("+00:00"), out
    assert "never-read" not in json.dumps(out)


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
