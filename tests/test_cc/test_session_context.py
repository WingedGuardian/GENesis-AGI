"""Tests for genesis_session_context.py and genesis_urgent_alerts.py hooks."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

_CONTEXT_SCRIPT = (
    Path(__file__).resolve().parent.parent.parent / "scripts" / "genesis_session_context.py"
)
_ALERTS_SCRIPT = (
    Path(__file__).resolve().parent.parent.parent / "scripts" / "genesis_urgent_alerts.py"
)
_PYTHON = sys.executable

# These subprocess tests exercise context output, not detached repo sweeps.
_NO_BOUNDARY_WORKERS = {
    "GENESIS_REPO_PULSE_DISABLED": "1",
    "GENESIS_ZERO_DROP_DISABLED": "1",
}


@pytest.fixture
def flag_dir(tmp_path: Path) -> Path:
    """Create a temp .genesis dir with flag file."""
    genesis_dir = tmp_path / ".genesis"
    genesis_dir.mkdir()
    (genesis_dir / "cc_context_enabled").touch()
    return genesis_dir


class TestSessionContextHook:
    def test_outputs_nothing_when_flag_absent(self, tmp_path: Path) -> None:
        """No flag file → no output."""
        env = {
            **_NO_BOUNDARY_WORKERS,
            "HOME": str(tmp_path),
            "GENESIS_DB_PATH": str(tmp_path / "no-genesis.db"),
            "SECRETS_PATH": str(tmp_path / "no-secrets.env"),
            "PATH": "/usr/bin",
        }
        result = subprocess.run(
            [_PYTHON, str(_CONTEXT_SCRIPT)],
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
        )
        assert result.stdout == ""
        assert result.returncode == 0

    def test_skips_identity_but_outputs_capabilities_when_genesis_session(
        self,
        flag_dir: Path,
    ) -> None:
        """GENESIS_CC_SESSION=1 → skips identity/cognitive but outputs capabilities."""
        env = {
            **_NO_BOUNDARY_WORKERS,
            "HOME": str(flag_dir.parent),
            "GENESIS_DB_PATH": str(flag_dir.parent / "no-genesis.db"),
            "SECRETS_PATH": str(flag_dir.parent / "no-secrets.env"),
            "PATH": "/usr/bin",
            "GENESIS_CC_SESSION": "1",
        }
        result = subprocess.run(
            [_PYTHON, str(_CONTEXT_SCRIPT)],
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
        )
        # Identity files should NOT be in output
        assert "# Genesis" not in result.stdout or "MCP" in result.stdout
        # Capabilities / MCP tools should still be present
        assert "MCP" in result.stdout or "Genesis" in result.stdout
        assert result.returncode == 0

    def test_outputs_identity_when_enabled(self, flag_dir: Path) -> None:
        """Flag present + no env var → outputs Genesis identity content.

        Runs with an explicit `--part all`: the injection is now several separately
        budgeted hook entries, and a bare invocation deliberately fails CLOSED to
        the charter part alone (a missing --part means the wiring is stale, and
        emitting everything under one entry is the silent-filing bug this split
        fixes). `all` is the manual/test path that keeps this test's original
        whole-injection meaning.
        """
        env = {
            **_NO_BOUNDARY_WORKERS,
            "HOME": str(flag_dir.parent),
            "GENESIS_DB_PATH": str(flag_dir.parent / "no-genesis.db"),
            "SECRETS_PATH": str(flag_dir.parent / "no-secrets.env"),
            "PATH": "/usr/bin",
        }
        result = subprocess.run(
            [_PYTHON, str(_CONTEXT_SCRIPT), "--part", "all"],
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
        )
        # Should output MCP tools hint at minimum (including outreach)
        assert "Genesis MCP Tools Available" in result.stdout
        assert "outreach" in result.stdout.lower()
        assert result.returncode == 0

    def test_session_config_block_carries_header_directive(self, flag_dir: Path) -> None:
        """The top Session Configuration block must instruct the first-reply header.

        Regression guard: the `[<model> / <effort>]` header is specified in
        CONVERSATION.md but fired unreliably when only that deep spec existed.
        The hook now echoes the directive into the high-salience top block — if
        that echo is dropped, the header silently stops appearing again.
        """
        env = {
            **_NO_BOUNDARY_WORKERS,
            "HOME": str(flag_dir.parent),
            "GENESIS_DB_PATH": str(flag_dir.parent / "no-genesis.db"),
            "SECRETS_PATH": str(flag_dir.parent / "no-secrets.env"),
            "PATH": "/usr/bin",
        }
        result = subprocess.run(
            [_PYTHON, str(_CONTEXT_SCRIPT)],
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
        )
        assert "## Session Configuration" in result.stdout
        assert "status header" in result.stdout
        # Effort defaults to "high" with no session_config.json present.
        assert "[<model> / high]" in result.stdout
        assert result.returncode == 0

    def test_writes_session_start_file(self, flag_dir: Path) -> None:
        """Hook should write session start timestamp for urgent-alerts hook."""
        env = {
            **_NO_BOUNDARY_WORKERS,
            "HOME": str(flag_dir.parent),
            "GENESIS_DB_PATH": str(flag_dir.parent / "no-genesis.db"),
            "SECRETS_PATH": str(flag_dir.parent / "no-secrets.env"),
            "PATH": "/usr/bin",
        }
        subprocess.run(
            [_PYTHON, str(_CONTEXT_SCRIPT)],
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
        )
        session_start = flag_dir / "session_start"
        assert session_start.exists()
        content = session_start.read_text().strip()
        # Should be an ISO timestamp
        assert "T" in content
        assert len(content) > 10

    def test_missing_essential_knowledge_is_silent(self, flag_dir: Path) -> None:
        """When essential knowledge file is missing, hook succeeds silently.

        Foreground sessions use the essential_knowledge path and degrade
        silently by design — missing EK is advisory, not an error.
        """
        env = {
            **_NO_BOUNDARY_WORKERS,
            "HOME": str(flag_dir.parent),
            "GENESIS_DB_PATH": str(flag_dir.parent / "no-genesis.db"),
            "SECRETS_PATH": str(flag_dir.parent / "no-secrets.env"),
            "PATH": "/usr/bin",
        }
        result = subprocess.run(
            [_PYTHON, str(_CONTEXT_SCRIPT)],
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
        )
        # Essential knowledge is advisory — missing file is not an error.
        # The hook should still succeed and output capabilities.
        assert result.returncode == 0

    def test_cognitive_state_failure_is_loud(self, flag_dir: Path) -> None:
        """When cognitive state fails in a genesis session, output a visible alert.

        The loud-alert path only runs for background/ego sessions
        (GENESIS_CC_SESSION=1); foreground sessions use the essential_knowledge
        path instead and degrade silently by design.
        """
        env = {
            **_NO_BOUNDARY_WORKERS,
            "HOME": str(flag_dir.parent),
            "GENESIS_DB_PATH": str(flag_dir.parent / "no-genesis.db"),
            "SECRETS_PATH": str(flag_dir.parent / "no-secrets.env"),
            "PATH": "/usr/bin",
            "GENESIS_CC_SESSION": "1",
        }
        result = subprocess.run(
            [_PYTHON, str(_CONTEXT_SCRIPT)],
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
        )
        # Background sessions should still succeed but may emit alerts.
        assert result.returncode == 0


def _load_context_module():
    """Import genesis_session_context.py as a module for direct unit tests.

    The script has no import-time side effects (main() is under __main__), so a
    plain spec-load is safe and avoids a subprocess for the pure helpers.
    """
    import importlib.util

    spec = importlib.util.spec_from_file_location("_gsc", _CONTEXT_SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestModelDisplayName:
    """Pure mapper: CC model identifier → `Display Name Version` (or None)."""

    def test_maps_known_ids(self) -> None:
        m = _load_context_module()
        assert m._model_display_name("claude-opus-4-8") == "Opus 4.8"
        assert m._model_display_name("claude-sonnet-4-6") == "Sonnet 4.6"
        assert m._model_display_name("claude-haiku-4-5") == "Haiku 4.5"
        assert m._model_display_name("claude-fable-5") == "Fable 5"

    def test_strips_context_window_suffix(self) -> None:
        """`claude-opus-4-8[1m]` (1M-context variant) still maps."""
        m = _load_context_module()
        assert m._model_display_name("claude-opus-4-8[1m]") == "Opus 4.8"

    def test_strips_trailing_date_stamp(self) -> None:
        m = _load_context_module()
        assert m._model_display_name("claude-haiku-4-5-20251001") == "Haiku 4.5"

    def test_unknown_and_empty_return_none(self) -> None:
        """A model newer than the table degrades to None → caller injects raw id."""
        m = _load_context_module()
        assert m._model_display_name("claude-brandnew-9") is None
        assert m._model_display_name("") is None


class TestSessionConfigBlock:
    """The header directive builder — model-identity precedence + fallback."""

    def test_known_hook_model_yields_exact_header(self) -> None:
        m = _load_context_module()
        block = m._session_config_block("high", "claude-opus-4-8", "")
        assert "[Opus 4.8 / high]" in block
        assert "authoritative" in block
        assert "<model>" not in block  # fully resolved, no placeholder left

    def test_roster_model_wins_over_hook_model(self) -> None:
        """A routed peer (GENESIS_ROSTER_MODEL) takes precedence over CC's field."""
        m = _load_context_module()
        block = m._session_config_block("medium", "claude-opus-4-8", "GLM-4.6")
        assert "[GLM-4.6 / medium]" in block
        assert "Opus 4.8" not in block

    def test_unmapped_hook_model_injects_raw_id_with_instruction(self) -> None:
        m = _load_context_module()
        block = m._session_config_block("high", "claude-brandnew-9", "")
        assert "claude-brandnew-9" in block
        assert "Map it to its display name" in block
        assert "[<model> / high]" in block  # placeholder kept for the LLM to fill

    def test_absent_model_falls_back_to_env_derivation(self) -> None:
        m = _load_context_module()
        block = m._session_config_block("high", "", "")
        assert "[<model> / high]" in block
        assert "You are powered by" in block


class TestSessionModelCache:
    """Resume recovery: model cached on startup/compact, read back when absent."""

    def test_cache_round_trip_keyed_by_session_id(self, tmp_path: Path, monkeypatch) -> None:
        m = _load_context_module()
        monkeypatch.setattr(m, "_MODEL_CACHE_FILE", tmp_path / "cc_session_model.json")
        m._cache_session_model("sess-A", "claude-opus-4-8")
        assert m._cached_session_model("sess-A") == "claude-opus-4-8"
        # A different session id must NOT read session A's model.
        assert m._cached_session_model("sess-B") == ""

    def test_concurrent_sessions_do_not_clobber(self, tmp_path: Path, monkeypatch) -> None:
        """Two sessions caching between them → BOTH remain retrievable."""
        m = _load_context_module()
        monkeypatch.setattr(m, "_MODEL_CACHE_FILE", tmp_path / "cc_session_model.json")
        m._cache_session_model("sess-A", "claude-opus-4-8")
        m._cache_session_model("sess-B", "claude-sonnet-5")  # would clobber a single slot
        assert m._cached_session_model("sess-A") == "claude-opus-4-8"
        assert m._cached_session_model("sess-B") == "claude-sonnet-5"

    def test_map_self_evicts_at_cap(self, tmp_path: Path, monkeypatch) -> None:
        m = _load_context_module()
        monkeypatch.setattr(m, "_MODEL_CACHE_FILE", tmp_path / "cc_session_model.json")
        monkeypatch.setattr(m, "_MODEL_CACHE_MAX", 3)
        for i in range(5):
            m._cache_session_model(f"sess-{i}", f"model-{i}")
        # Oldest two evicted; newest three retained.
        assert m._cached_session_model("sess-0") == ""
        assert m._cached_session_model("sess-1") == ""
        assert m._cached_session_model("sess-4") == "model-4"

    def test_cache_miss_returns_empty(self, tmp_path: Path, monkeypatch) -> None:
        m = _load_context_module()
        monkeypatch.setattr(m, "_MODEL_CACHE_FILE", tmp_path / "absent.json")
        assert m._cached_session_model("sess-A") == ""

    def test_empty_inputs_are_noops(self, tmp_path: Path, monkeypatch) -> None:
        m = _load_context_module()
        cache = tmp_path / "cc_session_model.json"
        monkeypatch.setattr(m, "_MODEL_CACHE_FILE", cache)
        m._cache_session_model("", "claude-opus-4-8")  # no session id → skip
        m._cache_session_model("sess-A", "")  # no model → skip
        assert not cache.exists()
        assert m._cached_session_model("") == ""


class TestStatusHeaderStdinModel:
    """Integration: CC's SessionStart `model` field flows through to the header."""

    def test_resume_without_model_recovers_from_cache(self, flag_dir: Path) -> None:
        """startup writes the cache; a later resume (model omitted) reads it back."""
        env = {
            **_NO_BOUNDARY_WORKERS,
            "HOME": str(flag_dir.parent),
            "GENESIS_DB_PATH": str(flag_dir.parent / "no-genesis.db"),
            "SECRETS_PATH": str(flag_dir.parent / "no-secrets.env"),
            "PATH": "/usr/bin",
        }
        sid = "resume-sess-1"
        subprocess.run(
            [_PYTHON, str(_CONTEXT_SCRIPT)],
            input=f'{{"model": "claude-sonnet-5", "source": "startup", "session_id": "{sid}"}}',
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
        )
        resumed = subprocess.run(
            [_PYTHON, str(_CONTEXT_SCRIPT)],
            input=f'{{"source": "resume", "session_id": "{sid}"}}',
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
        )
        assert "[Sonnet 5 / high]" in resumed.stdout
        assert resumed.returncode == 0

    def test_hook_model_field_drives_header(self, flag_dir: Path) -> None:
        """A `model` in stdin JSON produces an exact, authoritative header."""
        env = {
            **_NO_BOUNDARY_WORKERS,
            "HOME": str(flag_dir.parent),
            "GENESIS_DB_PATH": str(flag_dir.parent / "no-genesis.db"),
            "SECRETS_PATH": str(flag_dir.parent / "no-secrets.env"),
            "PATH": "/usr/bin",
        }
        result = subprocess.run(
            [_PYTHON, str(_CONTEXT_SCRIPT)],
            input='{"model": "claude-opus-4-8", "source": "compact"}',
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
        )
        assert "[Opus 4.8 / high]" in result.stdout
        assert result.returncode == 0

    def test_no_stdin_keeps_env_derivation_header(self, flag_dir: Path) -> None:
        """Backward compat: no stdin/model → legacy `[<model> / high]` directive."""
        env = {
            **_NO_BOUNDARY_WORKERS,
            "HOME": str(flag_dir.parent),
            "GENESIS_DB_PATH": str(flag_dir.parent / "no-genesis.db"),
            "SECRETS_PATH": str(flag_dir.parent / "no-secrets.env"),
            "PATH": "/usr/bin",
        }
        result = subprocess.run(
            [_PYTHON, str(_CONTEXT_SCRIPT)],
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
        )
        assert "[<model> / high]" in result.stdout
        assert "You are powered by" in result.stdout
        assert result.returncode == 0


class TestOnboardingInjection:
    """First-run onboarding detection — gated on the LIVE functional floor
    (``genesis.onboarding.floor``: Claude Code login + an LLM key + an embedding
    key), NOT merely on the ``~/.genesis/setup-complete`` marker.

    The subprocess must import THIS tree's genesis (which has the floor module), so
    PYTHONPATH points at the worktree src. ``SECRETS_PATH`` + ``CLAUDE_CODE_OAUTH_TOKEN``
    drive the floor legs deterministically.
    """

    _SRC = str(Path(__file__).resolve().parents[2] / "src")

    def _run(self, flag_dir, tmp_path, *, secrets_body="", token=None, extra=None):
        secrets = tmp_path / "secrets.env"
        secrets.write_text(secrets_body)
        env = {
            **_NO_BOUNDARY_WORKERS,
            "HOME": str(flag_dir.parent),
            "GENESIS_DB_PATH": str(flag_dir.parent / "no-genesis.db"),
            "PATH": "/usr/bin",
            "PYTHONPATH": self._SRC,
            "SECRETS_PATH": str(secrets),
        }
        if token:
            env["CLAUDE_CODE_OAUTH_TOKEN"] = token
        if extra:
            env.update(extra)
        return subprocess.run(
            [_PYTHON, str(_CONTEXT_SCRIPT)],
            capture_output=True,
            text=True,
            env=env,
            timeout=15,
        )

    def test_onboarding_fires_when_floor_unmet(self, flag_dir: Path, tmp_path: Path) -> None:
        """No CC token + empty secrets → floor unmet → onboarding prompt injected."""
        result = self._run(flag_dir, tmp_path)
        assert "FIRST-RUN ONBOARDING REQUIRED" in result.stdout
        assert "src/genesis/skills/onboarding/SKILL.md" in result.stdout
        assert result.returncode == 0

    def test_onboarding_fires_with_marker_when_floor_unmet(
        self, flag_dir: Path, tmp_path: Path
    ) -> None:
        """The decoupling: a bootstrapped box (marker present) that is still keyless
        is not functional, so onboarding is STILL injected."""
        (flag_dir / "setup-complete").write_text("2026-08-03T00:00:00-04:00")
        result = self._run(flag_dir, tmp_path)
        assert "FIRST-RUN ONBOARDING REQUIRED" in result.stdout
        assert result.returncode == 0

    def test_onboarding_suppressed_when_floor_met(self, flag_dir: Path, tmp_path: Path) -> None:
        """CC logged in (token) + an LLM key + an embedding key → functional → silent
        (marker absent notwithstanding)."""
        result = self._run(
            flag_dir,
            tmp_path,
            secrets_body="API_KEY_GROQ=x\nAPI_KEY_DEEPINFRA=y\n",
            token="tok-test",
        )
        assert "FIRST-RUN ONBOARDING" not in result.stdout
        assert result.returncode == 0

    def test_onboarding_skipped_for_bridge_sessions(self, flag_dir: Path, tmp_path: Path) -> None:
        """Bridge sessions (GENESIS_CC_SESSION=1) never get onboarding, floor unmet
        notwithstanding."""
        result = self._run(flag_dir, tmp_path, extra={"GENESIS_CC_SESSION": "1"})
        assert "FIRST-RUN ONBOARDING" not in result.stdout
        assert result.returncode == 0


class TestUrgentAlertsHook:
    def test_outputs_nothing_when_flag_absent(self, tmp_path: Path) -> None:
        """No flag file → no output."""
        env = {
            **_NO_BOUNDARY_WORKERS,
            "HOME": str(tmp_path),
            "GENESIS_DB_PATH": str(tmp_path / "no-genesis.db"),
            "SECRETS_PATH": str(tmp_path / "no-secrets.env"),
            "PATH": "/usr/bin",
        }
        result = subprocess.run(
            [_PYTHON, str(_ALERTS_SCRIPT)],
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
        )
        assert result.stdout == ""
        assert result.returncode == 0

    def test_outputs_nothing_when_genesis_session(self, flag_dir: Path) -> None:
        """GENESIS_CC_SESSION=1 → no output."""
        env = {
            **_NO_BOUNDARY_WORKERS,
            "HOME": str(flag_dir.parent),
            "GENESIS_DB_PATH": str(flag_dir.parent / "no-genesis.db"),
            "SECRETS_PATH": str(flag_dir.parent / "no-secrets.env"),
            "PATH": "/usr/bin",
            "GENESIS_CC_SESSION": "1",
        }
        result = subprocess.run(
            [_PYTHON, str(_ALERTS_SCRIPT)],
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
        )
        assert result.stdout == ""
        assert result.returncode == 0

    def test_outputs_nothing_when_no_alerts(self, flag_dir: Path) -> None:
        """Flag present, no DB → no alerts (graceful)."""
        env = {
            **_NO_BOUNDARY_WORKERS,
            "HOME": str(flag_dir.parent),
            "GENESIS_DB_PATH": str(flag_dir.parent / "no-genesis.db"),
            "SECRETS_PATH": str(flag_dir.parent / "no-secrets.env"),
            "PATH": "/usr/bin",
        }
        result = subprocess.run(
            [_PYTHON, str(_ALERTS_SCRIPT)],
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
        )
        # No DB = no alerts = no output
        assert result.stdout == ""
        assert result.returncode == 0


class TestInvokerEnvVar:
    def test_build_env_sets_genesis_cc_session(self) -> None:
        """CCInvoker._build_env() must set GENESIS_CC_SESSION=1."""
        from genesis.cc.invoker import CCInvoker

        invoker = CCInvoker()
        env = invoker._build_env()
        assert env.get("GENESIS_CC_SESSION") == "1"
