"""E2E: the learned_rules_context SessionStart hook script, run as a subprocess.

Temp HOME (the learned_rules lever overlay and the rendered learned files are
home-anchored). No network, no live services.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

from genesis.identity.learned import HEADER

_REPO = Path(__file__).resolve().parents[2]
_SCRIPT = _REPO / "scripts" / "learned_rules_context.py"
_SRC = _REPO / "src"


def _home(tmp_path: Path, mode: str, *, global_rules: str = "", dev_rules: str = "") -> Path:
    home = tmp_path / "home"
    cfg = home / ".genesis" / "config" / "learned_rules.local.yaml"
    cfg.parent.mkdir(parents=True)
    cfg.write_text(f"mode: {mode}\n")
    learned = home / ".genesis" / "learned"
    learned.mkdir(parents=True)
    for name, rules in (("GLOBAL.md", global_rules), ("DEV.md", dev_rules)):
        (learned / name).write_text(HEADER + rules if rules else "")
    return home


def _run(home: Path, **extra: str) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["HOME"] = str(home)
    env["PYTHONPATH"] = str(_SRC)
    for k in ("GENESIS_HOME", "GENESIS_CC_SESSION", "GENESIS_REPO_ROOT"):
        env.pop(k, None)
    env.update(extra)
    return subprocess.run(
        [sys.executable, str(_SCRIPT)], env=env, capture_output=True, text=True, timeout=60
    )


_GLOBAL = "- Answer the specific ask first. [genesis_chat; 2026-12-01; g1]\n"
_DEV = "- Run the targeted tests before committing. [claude_code; 2026-12-01; d1]\n"


def test_live_emits_global_then_dev_in_their_own_part(tmp_path):
    proc = _run(_home(tmp_path, "live", global_rules=_GLOBAL, dev_rules=_DEV))
    assert proc.returncode == 0, proc.stderr
    out = proc.stdout
    assert "[Learned rules · global: all sessions]" in out
    assert "[Learned rules · dev: sessions in a Genesis checkout]" in out
    assert out.index("Answer the specific ask first.") < out.index("Run the targeted tests")
    assert "never grant approval" in out  # the render header rides with the rules


def test_one_scope_alone_is_emitted_alone(tmp_path):
    proc = _run(_home(tmp_path, "live", dev_rules=_DEV))
    assert "Run the targeted tests" in proc.stdout
    assert "global:" not in proc.stdout


def test_live_with_an_unreadable_file_says_unknown_and_keeps_the_other_scope(tmp_path):
    home = _home(tmp_path, "live", dev_rules=_DEV)
    (home / ".genesis" / "learned" / "GLOBAL.md").write_bytes(b"\xff\xfe not utf-8\n")
    proc = _run(home)
    assert proc.returncode == 0, proc.stderr
    assert "[Learned rules · global]" in proc.stdout and "UNKNOWN" in proc.stdout
    assert "Run the targeted tests" in proc.stdout


def test_shadow_with_an_unreadable_file_stays_silent(tmp_path):
    home = _home(tmp_path, "shadow")
    (home / ".genesis" / "learned" / "GLOBAL.md").write_bytes(b"\xff\xfe not utf-8\n")
    proc = _run(home)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == ""


def test_shadow_prints_nothing_at_all(tmp_path):
    proc = _run(_home(tmp_path, "shadow", global_rules=_GLOBAL, dev_rules=_DEV))
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == ""


def test_live_with_nothing_rendered_prints_nothing_at_all(tmp_path):
    proc = _run(_home(tmp_path, "live"))
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == ""


def test_a_dispatched_session_gets_nothing(tmp_path):
    proc = _run(_home(tmp_path, "live", global_rules=_GLOBAL), GENESIS_CC_SESSION="1")
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout == ""


def _run_in_process(monkeypatch, mode: str):
    import importlib.util

    from genesis.learning import learned_rules_config

    monkeypatch.delenv("GENESIS_CC_SESSION", raising=False)
    monkeypatch.setattr(learned_rules_config, "mode", lambda cfg=None: mode)
    spec = importlib.util.spec_from_file_location("learned_rules_context_under_test", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.main()  # must not raise


def _break_reader(monkeypatch):
    from genesis.identity import learned_read

    def broken(_scope):
        raise RuntimeError("broken")

    monkeypatch.setattr(learned_read, "learned_text", broken)


def test_a_broken_reader_says_so_loudly_and_never_blocks(monkeypatch, capsys):
    _break_reader(monkeypatch)
    _run_in_process(monkeypatch, "live")
    out = capsys.readouterr().out
    assert "could not be read" in out and "UNKNOWN" in out


def test_a_broken_reader_is_silent_while_the_lever_is_not_live(monkeypatch, capsys):
    _break_reader(monkeypatch)
    _run_in_process(monkeypatch, "shadow")
    assert capsys.readouterr().out == ""


def test_a_reader_that_cannot_import_is_silent_while_the_lever_is_not_live(monkeypatch, capsys):
    # A degraded install (a missing dependency, or deploy skew): `None` in sys.modules
    # makes the import raise ImportError.
    monkeypatch.setitem(sys.modules, "genesis.identity.learned_read", None)
    _run_in_process(monkeypatch, "shadow")
    assert capsys.readouterr().out == ""


def test_a_lever_that_cannot_import_reads_as_off(monkeypatch, capsys):
    import importlib.util

    import genesis.learning

    monkeypatch.delenv("GENESIS_CC_SESSION", raising=False)
    monkeypatch.setitem(sys.modules, "genesis.learning.learned_rules_config", None)
    # An earlier test may have imported the module, which caches it as an attribute
    # of the package; `from genesis.learning import ...` would then never fail.
    monkeypatch.delattr(genesis.learning, "learned_rules_config", raising=False)
    spec = importlib.util.spec_from_file_location("learned_rules_context_under_test", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.main()  # must not raise
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "learned_rules_config" in captured.err  # the import really failed


def test_a_reader_that_cannot_import_says_so_when_live(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "genesis.identity.learned_read", None)
    _run_in_process(monkeypatch, "live")
    out = capsys.readouterr().out
    assert "could not be read" in out and "UNKNOWN" in out


def test_the_hook_is_wired_for_every_session_start_event():
    settings = json.loads((_REPO / ".claude" / "settings.json").read_text())
    entries = [
        (group.get("matcher"), hook["command"])
        for group in settings["hooks"]["SessionStart"]
        for hook in group["hooks"]
    ]
    wired = [m for m, c in entries if c.endswith("genesis-hook learned_rules_context.py")]
    assert wired == [None]  # no matcher: it re-injects after a compaction too, like STEERING
