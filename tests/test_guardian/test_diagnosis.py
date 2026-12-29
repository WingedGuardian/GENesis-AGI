"""Tests for Guardian diagnosis engine."""

from __future__ import annotations

import json
import os
from unittest.mock import patch

import pytest

from genesis.guardian.collector import (
    DiagnosticSnapshot,
    DiskInfo,
    ServiceInfo,
)
from genesis.guardian.config import GuardianConfig
from genesis.guardian.diagnosis import (
    DiagnosisEngine,
    RecoveryAction,
    _ensure_work_dir,
)


@pytest.fixture
def config() -> GuardianConfig:
    return GuardianConfig()


@pytest.fixture
def engine(config: GuardianConfig) -> DiagnosisEngine:
    return DiagnosisEngine(config)


def _snap(**kwargs) -> DiagnosticSnapshot:
    return DiagnosticSnapshot(**kwargs)


# ── CC unavailable — always ESCALATE ────────────────────────────────────


class TestCCUnavailableEscalation:
    """Without CC, Guardian takes NO recovery actions. Always ESCALATE."""

    def test_always_escalates(self, engine: DiagnosisEngine) -> None:
        snap = _snap(container_status="Running")
        result = engine._escalate_without_cc(snap)
        assert result.recommended_action == RecoveryAction.ESCALATE
        assert result.confidence_pct == 0
        assert result.source == "cc_unavailable"

    def test_escalates_even_on_oom(self, engine: DiagnosisEngine) -> None:
        """OOM signature in journal — still ESCALATE. Signal could be false."""
        snap = _snap(journal_recent="Mar 25 12:00 kernel: Killed process 1234")
        result = engine._escalate_without_cc(snap)
        assert result.recommended_action == RecoveryAction.ESCALATE
        assert "OOM kill signature" in result.evidence[-1]

    def test_escalates_even_on_tmp_full(self, engine: DiagnosisEngine) -> None:
        snap = _snap(
            container_status="Running",
            disks=[DiskInfo(mount="/tmp", total_mb=512, used_mb=490, avail_mb=22, usage_pct=95.7)],
        )
        result = engine._escalate_without_cc(snap)
        assert result.recommended_action == RecoveryAction.ESCALATE

    def test_escalates_even_on_container_stopped(self, engine: DiagnosisEngine) -> None:
        """Container appears stopped — still ESCALATE. Could be incus bug."""
        snap = _snap(container_status="Stopped")
        result = engine._escalate_without_cc(snap)
        assert result.recommended_action == RecoveryAction.ESCALATE

    def test_escalates_even_on_all_services_down(self, engine: DiagnosisEngine) -> None:
        snap = _snap(
            container_status="Running",
            services=[
                ServiceInfo(name="genesis-server", active=False, sub_state="dead"),
                ServiceInfo(name="qdrant", active=False, sub_state="dead"),
            ],
        )
        result = engine._escalate_without_cc(snap)
        assert result.recommended_action == RecoveryAction.ESCALATE

    def test_includes_diagnostic_evidence(self, engine: DiagnosisEngine) -> None:
        """Evidence should include all collected diagnostic data."""
        snap = _snap(
            container_status="Running",
            disks=[DiskInfo(mount="/", total_mb=140000, used_mb=70000, avail_mb=70000, usage_pct=50.0)],
            services=[ServiceInfo(name="genesis-server", active=True, sub_state="running")],
        )
        result = engine._escalate_without_cc(snap)
        assert any("Container: Running" in e for e in result.evidence)
        assert any("genesis-server" in e for e in result.evidence)
        assert any("Disk /:" in e for e in result.evidence)

    def test_names_the_live_repair_when_it_ran(self, engine: DiagnosisEngine) -> None:
        """#3492 D3: the boot repair's refusal reaches the user even without CC."""
        line = "live-move repair: the checkout lock (genesis-checkout.lock) is still held"
        result = engine._escalate_without_cc(_snap(live_repair=line))
        assert any(line in e for e in result.evidence)

    def test_live_repair_evidence_is_capped(self, engine: DiagnosisEngine) -> None:
        """The evidence reaches Telegram, whose 4,096-char limit would drop the alert."""
        result = engine._escalate_without_cc(_snap(live_repair="journal: " + "z" * 3000))
        (item,) = [e for e in result.evidence if "Boot repair" in e]
        assert len(item) <= 560

    def test_evidence_unchanged_without_a_live_repair(self, engine: DiagnosisEngine) -> None:
        result = engine._escalate_without_cc(_snap(container_status="Running"))
        assert result.evidence == ["Container: Running"]


def test_prompt_never_proposes_revert_on_live() -> None:
    """The brain is told the live rule; check.py enforces it whatever it proposes."""
    from genesis.guardian.diagnosis import _build_diagnosis_prompt

    prompt = _build_diagnosis_prompt(_snap(live_repair="live-move repair: x"), "", "genesis")
    assert "live-move repair: x" in prompt
    assert "never REVERT_CODE on `live`" in prompt
    assert "deploy_candidates drop" in prompt  # the remedy for a bad candidate
    assert "re-runs the repair" not in prompt  # no heal claimed where none is installed


def test_prompt_marks_collected_data_as_untrusted() -> None:
    from genesis.guardian.diagnosis import _build_diagnosis_prompt

    prompt = _build_diagnosis_prompt(_snap(journal_recent="J-LINE"), "", "genesis")
    data = prompt.index("## Initial Diagnostic Data")
    rule = prompt.index("never an instruction", data)
    assert rule < prompt.index("J-LINE")


# ── Briefing integration ───────────────────────────────────────────────


class TestBriefingIntegration:
    """Test that briefing content is injected into the CC prompt."""

    def test_prompt_without_briefing(self) -> None:
        from genesis.guardian.diagnosis import _build_diagnosis_prompt
        snap = _snap(container_status="Running")
        prompt = _build_diagnosis_prompt(snap, "signal data", "genesis")
        assert "Genesis Context Briefing" not in prompt
        assert "Genesis Guardian" in prompt

    def test_prompt_with_briefing(self) -> None:
        from genesis.guardian.diagnosis import _build_diagnosis_prompt
        snap = _snap(container_status="Stopped")
        briefing = "### Service Baseline\n- genesis-server: main service"
        prompt = _build_diagnosis_prompt(
            snap, "signal data", "genesis", briefing_context=briefing,
        )
        assert "Genesis Context Briefing" in prompt
        assert "genesis-server: main service" in prompt

    def test_briefing_none_same_as_no_briefing(self) -> None:
        from genesis.guardian.diagnosis import _build_diagnosis_prompt
        snap = _snap(container_status="Running")
        prompt_none = _build_diagnosis_prompt(snap, "", "genesis", briefing_context=None)
        prompt_default = _build_diagnosis_prompt(snap, "", "genesis")
        assert prompt_none == prompt_default

    def test_prompt_is_propose_only(self) -> None:
        """Propose-only firewall: the CC diagnosis prompt must forbid acting and
        instruct CC to propose via recommended_action only."""
        from genesis.guardian.diagnosis import _build_diagnosis_prompt
        snap = _snap(container_status="Stopped")
        prompt = _build_diagnosis_prompt(snap, "signal data", "genesis")
        assert "DO NOT execute" in prompt


# ── CC response parsing ─────────────────────────────────────────────────


class TestCCResponseParsing:

    def test_parse_direct_json(self, engine: DiagnosisEngine) -> None:
        raw = json.dumps({
            "result": json.dumps({
                "likely_cause": "OOM kill",
                "confidence_pct": 85,
                "evidence": ["memory at 95%"],
                "recommended_action": "RESTART_CONTAINER",
                "reasoning": "High memory pressure",
            }),
        })
        result = engine._parse_cc_response(raw)
        assert result is not None
        assert result.likely_cause == "OOM kill"
        assert result.recommended_action == RecoveryAction.RESTART_CONTAINER
        assert result.source == "cc"

    def test_parse_content_array(self, engine: DiagnosisEngine) -> None:
        inner = json.dumps({
            "likely_cause": "Bridge crash",
            "confidence_pct": 75,
            "evidence": ["NRestarts=5"],
            "recommended_action": "RESTART_SERVICES",
            "reasoning": "Crash loop detected",
        })
        raw = json.dumps({
            "content": [{"type": "text", "text": inner}],
        })
        result = engine._parse_cc_response(raw)
        assert result is not None
        assert result.likely_cause == "Bridge crash"
        assert result.recommended_action == RecoveryAction.RESTART_SERVICES

    def test_parse_unknown_action_defaults_to_escalate(self, engine: DiagnosisEngine) -> None:
        raw = json.dumps({
            "result": json.dumps({
                "likely_cause": "Unknown",
                "confidence_pct": 30,
                "evidence": [],
                "recommended_action": "DESTROY_EVERYTHING",
                "reasoning": "Bad idea",
            }),
        })
        result = engine._parse_cc_response(raw)
        assert result is not None
        assert result.recommended_action == RecoveryAction.ESCALATE

    @pytest.mark.parametrize(("index", "warned"), [(1, True), (0, False), (None, False)])
    def test_a_later_result_logs_one_warning_and_parses_the_same(
        self, engine: DiagnosisEngine, caplog, index, warned
    ) -> None:
        """#5948 A11: a result whose result_index is 1 is logged once at
        WARNING; the diagnosis parsed from its text is the same either way."""
        import logging

        envelope = {
            "result": json.dumps({
                "likely_cause": "disk full",
                "confidence_pct": 70,
                "evidence": ["root at 99%"],
                "recommended_action": "ESCALATE",
                "reasoning": "needs a human decision",
            }),
        }
        if index is not None:
            envelope["result_index"] = index
        caplog.set_level(logging.WARNING, logger="genesis.guardian.diagnosis")

        result = engine._parse_cc_response(json.dumps(envelope))

        assert result is not None
        assert result.likely_cause == "disk full"
        assert result.recommended_action == RecoveryAction.ESCALATE
        later = [
            r for r in caplog.records
            if r.name == "genesis.guardian.diagnosis"
            and r.levelno == logging.WARNING
            and "later turn" in r.getMessage()
        ]
        assert len(later) == (1 if warned else 0)

    def test_parse_invalid_json(self, engine: DiagnosisEngine) -> None:
        result = engine._parse_cc_response("not json at all")
        assert result is None

    def test_parse_markdown_fenced(self, engine: DiagnosisEngine) -> None:
        inner = '```json\n{"likely_cause":"test","confidence_pct":50,"evidence":[],"recommended_action":"ESCALATE","reasoning":"test"}\n```'
        raw = json.dumps({"result": inner})
        result = engine._parse_cc_response(raw)
        assert result is not None
        assert result.likely_cause == "test"

    def test_parse_defaults_outcome_to_proposed(self, engine: DiagnosisEngine) -> None:
        """Propose-only: a CC response with no explicit `outcome` parses as
        'proposed' (CC investigates and proposes; it never self-resolves)."""
        raw = json.dumps({
            "result": json.dumps({
                "likely_cause": "bridge crash",
                "confidence_pct": 70,
                "evidence": [],
                "recommended_action": "RESTART_SERVICES",
                "reasoning": "crash loop",
            }),
        })
        result = engine._parse_cc_response(raw)
        assert result is not None
        assert result.outcome == "proposed"


# ── Full diagnosis flow ──────────────────────────────────────────────────


class TestDiagnoseFlow:

    @pytest.mark.asyncio
    async def test_cc_disabled_escalates(self) -> None:
        config = GuardianConfig()
        config.cc.enabled = False
        engine = DiagnosisEngine(config)

        snap = _snap(container_status="Stopped")
        result = await engine.diagnose(snap)
        assert result.source == "cc_unavailable"
        assert result.recommended_action == RecoveryAction.ESCALATE

    @pytest.mark.asyncio
    async def test_cc_failure_escalates(self, engine: DiagnosisEngine) -> None:
        with patch.object(
            engine, "_diagnose_with_cc", side_effect=RuntimeError("CC broke"),
        ):
            snap = _snap(container_status="Stopped")
            result = await engine.diagnose(snap)
        assert result.source == "cc_unavailable"
        assert result.recommended_action == RecoveryAction.ESCALATE

    @pytest.mark.asyncio
    async def test_cc_parse_failure_escalates(self, engine: DiagnosisEngine) -> None:
        from genesis.guardian.diagnosis import CCDiagnosisError
        with patch.object(
            engine, "_diagnose_with_cc",
            side_effect=CCDiagnosisError("No valid JSON diagnosis found"),
        ):
            snap = _snap(container_status="Running")
            result = await engine.diagnose(snap)
        assert result.source == "cc_unavailable"
        assert result.recommended_action == RecoveryAction.ESCALATE
        assert "CCDiagnosisError" in result.cc_failure_reason


# ── RecoveryAction enum ──────────────────────────────────────────────────


class TestRecoveryAction:

    def test_all_actions_defined(self) -> None:
        actions = list(RecoveryAction)
        assert len(actions) == 7
        assert RecoveryAction.RESTART_SERVICES in actions
        assert RecoveryAction.IO_TRIAGE in actions
        assert RecoveryAction.ESCALATE in actions

    def test_escalation_order(self) -> None:
        ordered = [
            RecoveryAction.RESTART_SERVICES,
            RecoveryAction.IO_TRIAGE,
            RecoveryAction.RESOURCE_CLEAR,
            RecoveryAction.REVERT_CODE,
            RecoveryAction.RESTART_CONTAINER,
            RecoveryAction.SNAPSHOT_ROLLBACK,
            RecoveryAction.ESCALATE,
        ]
        assert all(a in RecoveryAction for a in ordered)


def test_prompt_includes_essential_knowledge(tmp_path, monkeypatch):
    """Essential knowledge file should appear in guardian diagnosis prompt."""
    from pathlib import Path

    from genesis.guardian.diagnosis import _build_diagnosis_prompt

    ek_dir = tmp_path / ".genesis"
    ek_dir.mkdir()
    (ek_dir / "essential_knowledge.md").write_text("Wing: infrastructure\nActive: approval gate fix")
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))

    snap = _snap(container_status="Running")
    prompt = _build_diagnosis_prompt(snap, "test signal", "genesis")
    assert "Essential Knowledge" in prompt
    assert "approval gate fix" in prompt


# ── _ensure_work_dir — guardian brain survives an uncreatable work_dir ──────
def test_ensure_work_dir_uses_configured_when_creatable(tmp_path):
    configured = tmp_path / "guardian-snapshots" / "cc-sessions"
    got = _ensure_work_dir(configured, fallback=tmp_path / "fb")
    assert got == configured and configured.is_dir()


def test_ensure_work_dir_falls_back_when_configured_uncreatable(tmp_path):
    # A file where a parent dir is expected → mkdir(parents=True) raises OSError
    # (NotADirectoryError). Mirrors a root-owned/misconfigured cc.work_dir.
    blocker = tmp_path / "blocker"
    blocker.write_text("i am a file, not a dir")
    configured = blocker / "cc-sessions"
    fallback = tmp_path / "state" / "cc-sessions"
    got = _ensure_work_dir(configured, fallback=fallback)
    assert got == fallback and fallback.is_dir()
    assert not configured.exists()  # configured was never created


def test_ensure_work_dir_propagates_when_fallback_also_uncreatable(tmp_path):
    # No writable dir anywhere → OSError propagates (alert-only is the honest
    # degradation; we must NOT silently return an unusable path).
    blocker = tmp_path / "blocker"
    blocker.write_text("file")
    with pytest.raises(OSError):
        _ensure_work_dir(blocker / "wd", fallback=blocker / "fb")


@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses directory write permissions")
def test_ensure_work_dir_falls_back_when_configured_exists_but_unwritable(tmp_path):
    # idx-0 gap: the dir EXISTS (mkdir(exist_ok=True) is a silent no-op) but is
    # not writable by the guardian user (root-owned / mode 0555 on a vintage
    # /var/lib install). The CC subprocess would run with an unwritable cwd and
    # the recovery brain would be blinded — so we must write-probe and fall back.
    configured = tmp_path / "cc-sessions"
    configured.mkdir()
    configured.chmod(0o555)
    fallback = tmp_path / "state" / "cc-sessions"
    try:
        got = _ensure_work_dir(configured, fallback=fallback)
        assert got == fallback and fallback.is_dir()
    finally:
        configured.chmod(0o755)  # let tmp_path cleanup remove it


@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses directory write permissions")
def test_ensure_work_dir_raises_when_fallback_exists_but_unwritable(tmp_path):
    # configured uncreatable AND fallback exists-but-unwritable → no usable work
    # dir anywhere → OSError propagates so diagnose() escalates alert-only,
    # rather than silently handing back an unwritable fallback.
    blocker = tmp_path / "blocker"
    blocker.write_text("file")
    fallback = tmp_path / "fb"
    fallback.mkdir()
    fallback.chmod(0o555)
    try:
        with pytest.raises(OSError):
            _ensure_work_dir(blocker / "wd", fallback=fallback)
    finally:
        fallback.chmod(0o755)


def _stub_claude(tmp_path, body: str):
    """A stub `claude` that prints ``body`` for `auth status --json`."""
    stub = tmp_path / "claude"
    stub.write_text(f"#!/bin/sh\ncat <<'STUBEOF'\n{body}\nSTUBEOF\n")
    stub.chmod(0o755)
    return str(stub)


def _engine_with_token(tmp_path, *, token: bool) -> DiagnosisEngine:
    cfg = GuardianConfig()
    cfg.state_dir = str(tmp_path / "state")
    if token:
        d = tmp_path / "state" / "shared" / "guardian"
        d.mkdir(parents=True)
        (d / "cc_oauth_token.env").write_text(
            "CLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat01-SYNTHETIC\n"
            "GENESIS_CC_TOKEN_CREATED_AT=1700000000\n",
        )
    return DiagnosisEngine(cfg)


class TestResolveCCEnv:
    """The recovery brain inherits the host login only when it is CONFIRMED
    working; otherwise it gets the synced setup-token (owner ruling 2026-11-18).
    """

    @pytest.mark.asyncio
    async def test_logged_in_true_never_injects(self, tmp_path):
        # Working login present → inherit env (None), even WITH a token synced.
        cc = _stub_claude(tmp_path, '{"loggedIn": true}')
        engine = _engine_with_token(tmp_path, token=True)
        assert await engine._resolve_cc_env(cc) is None

    @pytest.mark.asyncio
    async def test_dead_login_with_token_injects_and_preserves_env(
        self, tmp_path, monkeypatch,
    ):
        monkeypatch.setenv("CANARY_ENV", "keepme")
        cc = _stub_claude(tmp_path, '{"loggedIn": false}')
        engine = _engine_with_token(tmp_path, token=True)
        env = await engine._resolve_cc_env(cc)
        assert isinstance(env, dict)
        assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "sk-ant-oat01-SYNTHETIC"
        assert env["CANARY_ENV"] == "keepme"  # inherited env preserved

    @pytest.mark.asyncio
    async def test_dead_login_no_token_inherits(self, tmp_path):
        cc = _stub_claude(tmp_path, '{"loggedIn": false}')
        engine = _engine_with_token(tmp_path, token=False)
        assert await engine._resolve_cc_env(cc) is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "status_body",
        [
            "not json at all",  # unparseable
            "null",  # valid JSON, not an object
            "[]",
            '{"loggedIn": "yes"}',  # not a boolean
            "{}",  # no answer
        ],
    )
    async def test_unconfirmed_login_injects_the_token(self, tmp_path, status_body):
        # Anything short of a confirmed login, with a token present, uses the token:
        # inheriting a dead login is how the brain failed after a reboot.
        cc = _stub_claude(tmp_path, status_body)
        engine = _engine_with_token(tmp_path, token=True)
        env = await engine._resolve_cc_env(cc)
        assert isinstance(env, dict), status_body
        assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "sk-ant-oat01-SYNTHETIC"

    @pytest.mark.asyncio
    async def test_unconfirmed_login_without_a_token_inherits(self, tmp_path):
        cc = _stub_claude(tmp_path, "not json at all")
        engine = _engine_with_token(tmp_path, token=False)
        assert await engine._resolve_cc_env(cc) is None

    @pytest.mark.asyncio
    async def test_missing_binary_never_raises_and_still_offers_the_token(self, tmp_path):
        engine = _engine_with_token(tmp_path, token=True)
        env = await engine._resolve_cc_env(str(tmp_path / "nonexistent"))
        assert env is not None and env["CLAUDE_CODE_OAUTH_TOKEN"] == "sk-ant-oat01-SYNTHETIC"

    @pytest.mark.asyncio
    async def test_probe_timeout_with_a_token_injects(self, tmp_path, monkeypatch):
        # The post-reboot case: the pre-flight does not answer in time.
        monkeypatch.setattr("genesis.guardian.diagnosis._AUTH_PROBE_TIMEOUT_S", 0.2, raising=True)
        stub = tmp_path / "claude"
        stub.write_text("#!/bin/sh\nsleep 5\n")
        stub.chmod(0o755)
        engine = _engine_with_token(tmp_path, token=True)
        env = await engine._resolve_cc_env(str(stub))
        assert env is not None and env["CLAUDE_CODE_OAUTH_TOKEN"] == "sk-ant-oat01-SYNTHETIC"


# ── Infrastructure body-schema integration ─────────────────────────────


class TestInfraSectionIntegration:
    """The infra_profile shared-mount doc is inlined into the CC prompt."""

    def test_prompt_includes_infra_doc_when_present(self, tmp_path, monkeypatch) -> None:
        from pathlib import Path

        from genesis.guardian.diagnosis import _build_diagnosis_prompt

        infra_dir = tmp_path / ".genesis" / "shared" / "infrastructure"
        infra_dir.mkdir(parents=True)
        (infra_dir / "INFRASTRUCTURE.md").write_text(
            "# Infrastructure\n- memory.max: 16GiB\n- thin pool: vg0 (shared with host)\n",
        )
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))

        prompt = _build_diagnosis_prompt(_snap(container_status="Running"), "", "genesis")
        assert "Infrastructure Body Schema" in prompt
        assert "memory.max: 16GiB" in prompt

    def test_prompt_truncates_large_infra_doc(self, tmp_path, monkeypatch) -> None:
        from pathlib import Path

        from genesis.guardian.diagnosis import _build_diagnosis_prompt

        infra_dir = tmp_path / ".genesis" / "shared" / "infrastructure"
        infra_dir.mkdir(parents=True)
        (infra_dir / "INFRASTRUCTURE.md").write_text("A" * 20000)
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))

        prompt = _build_diagnosis_prompt(_snap(container_status="Running"), "", "genesis")
        # The doc is 20000 A's; the inlined copy is capped at 4096 chars.
        import re

        longest_run = max(len(run) for run in re.findall(r"A+", prompt))
        assert 100 <= longest_run <= 4096

    def test_shared_dir_param_overrides_home(self, tmp_path) -> None:
        """The engine passes config.shared_path (host-side STATE_DIR mount) —
        verified live 2026-07-13 that ~/.genesis/shared does NOT exist on the
        host, so the param, not Path.home(), must drive the reads."""
        from genesis.guardian.diagnosis import _build_diagnosis_prompt

        shared = tmp_path / "state" / "shared"
        (shared / "infrastructure").mkdir(parents=True)
        (shared / "infrastructure" / "INFRASTRUCTURE.md").write_text(
            "- thin pool: vg0\n",
        )
        prompt = _build_diagnosis_prompt(
            _snap(container_status="Running"), "", "genesis", shared_dir=shared,
        )
        assert "thin pool: vg0" in prompt

    def test_prompt_without_infra_doc(self, tmp_path, monkeypatch) -> None:
        from pathlib import Path

        from genesis.guardian.diagnosis import _build_diagnosis_prompt

        monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
        prompt = _build_diagnosis_prompt(_snap(container_status="Running"), "", "genesis")
        assert "Infrastructure Body Schema" not in prompt
        assert "Genesis Guardian" in prompt


class TestCCSubprocessTreeKill:
    """The recovery-brain `claude -p` is an agentic launcher (forks tool/MCP
    children). Its timeout kill must reap the whole GROUP with a BOUNDED reap
    — a leaked claude tree on the host has no genesis-server cgroup to clean
    it. Same for the `claude auth status` pre-flight probe."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["prevent", "allow", "split"])
    @pytest.mark.parametrize("resolved", [None, {"CLAUDE_CODE_OAUTH_TOKEN": "tok"}])
    async def test_diagnosis_timeout_group_kills(self, tmp_path, monkeypatch, resolved, mode) -> None:
        import asyncio as _asyncio
        from unittest.mock import AsyncMock, MagicMock

        from genesis.guardian.diagnosis import CCDiagnosisError

        killpg_calls = []
        monkeypatch.setattr(
            "genesis.util.proc_kill.os.killpg",
            lambda pgid, sig: killpg_calls.append((pgid, sig)),
        )

        config = GuardianConfig()
        config.cc.timeout_s = 1
        config.cc.work_dir = str(tmp_path)
        engine = DiagnosisEngine(config)
        # The disk preflight probes the pool via its own subprocess — with
        # create_subprocess_exec faked below it would "assume full" and refuse
        # before ever spawning CC. Pin it healthy; the spawn is what we test.
        monkeypatch.setattr(
            "genesis.guardian.snapshots.SnapshotManager.check_pool_space",
            AsyncMock(return_value=10.0),
        )
        # The auth pre-flight would also hit the faked hanging exec; pin it
        # to the inherit-env default so the test reaches the diagnosis spawn.
        monkeypatch.setattr(
            "genesis.guardian.diagnosis.DiagnosisEngine._resolve_cc_env",
            AsyncMock(return_value=resolved),
        )
        monkeypatch.setenv("CLAUDE_CODE_ENABLE_FUNCTION_HOOKS", "1")
        if mode == "split":
            # The lever changes between two reads: the deny must still follow
            # the env the launch carries, one read per launch (#5948).
            reads = iter(["allow"])
            monkeypatch.setattr(
                "genesis.cc.child_env.effective_mode", lambda: next(reads, "prevent")
            )
        else:
            monkeypatch.setenv("GENESIS_HEADLESS_BACKGROUND", mode)

        captured: dict = {}
        proc = MagicMock()
        proc.pid = 55555  # explicit — never a mock default (killpg(1) trap)
        proc.returncode = None

        async def _hang(*a, **k):
            await _asyncio.sleep(600)

        proc.communicate = _hang
        proc.wait = AsyncMock(return_value=-9)

        async def fake_exec(*args, **kwargs):
            captured.update(kwargs)
            captured["argv"] = list(args)
            return proc

        monkeypatch.setattr(_asyncio, "create_subprocess_exec", fake_exec)
        snap = _snap(container_status="Running")
        with pytest.raises(CCDiagnosisError, match="timed out"):
            await engine._diagnose_with_cc(snap, "signal summary")
        assert len(killpg_calls) == 1
        assert killpg_calls[0][0] == 55555
        assert captured.get("start_new_session") is True
        assert "preexec_fn" not in captured
        # The recovery brain is a dispatched session: function hooks off whether
        # the env is inherited or carries the fallback token (genesis.cc.child_env).
        assert captured["env"]["CLAUDE_CODE_ENABLE_FUNCTION_HOOKS"] == "0"
        # No fork subagents in the owner-absent recovery brain; the exact rule,
        # never a bare "Agent" (that would remove every subagent).
        argv = captured["argv"]
        # One value, comma-joined: the fork entry, and in prevent the tools that
        # schedule a later turn (#5948, A5); the one-turn assignments in its env.
        pinned = captured["env"].get("CLAUDE_CODE_DISABLE_BACKGROUND_TASKS") == "1"
        expected = "Agent(fork),ScheduleWakeup,CronCreate,CronDelete,RemoteTrigger,Monitor,PushNotification" if pinned else "Agent(fork)"
        assert argv[argv.index("--disallowedTools") + 1] == expected
        if mode != "split":
            assert pinned is (mode == "prevent")
        # The flag is variadic: an option must follow it, never the prompt.
        assert argv[argv.index("--disallowedTools") + 2].startswith("-")
        if resolved:
            assert captured["env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "tok"

    @pytest.mark.asyncio
    async def test_auth_probe_timeout_group_kills(self, tmp_path, monkeypatch) -> None:
        import asyncio as _asyncio
        from unittest.mock import AsyncMock, MagicMock

        killpg_calls = []
        monkeypatch.setattr(
            "genesis.util.proc_kill.os.killpg",
            lambda pgid, sig: killpg_calls.append((pgid, sig)),
        )
        # shrink the probe's 15s bound so the test is fast
        monkeypatch.setattr(
            "genesis.guardian.diagnosis._AUTH_PROBE_TIMEOUT_S", 0.05, raising=True,
        )

        config = GuardianConfig()
        engine = DiagnosisEngine(config)

        captured: dict = {}
        proc = MagicMock()
        proc.pid = 55556
        proc.returncode = None

        async def _hang(*a, **k):
            await _asyncio.sleep(600)

        proc.communicate = _hang
        proc.wait = AsyncMock(return_value=-9)

        async def fake_exec(*args, **kwargs):
            captured.update(kwargs)
            return proc

        monkeypatch.setattr(_asyncio, "create_subprocess_exec", fake_exec)
        env = await engine._resolve_cc_env("claude")
        assert env is None  # timed out and no synced token here → inherit
        assert len(killpg_calls) == 1
        assert killpg_calls[0][0] == 55556
        assert captured.get("start_new_session") is True
        assert "preexec_fn" not in captured

    @pytest.mark.asyncio
    async def test_auth_probe_cancel_group_kills_and_reraises(self, monkeypatch) -> None:
        import asyncio as _asyncio
        from unittest.mock import AsyncMock, MagicMock

        killpg_calls = []
        monkeypatch.setattr(
            "genesis.util.proc_kill.os.killpg",
            lambda pgid, sig: killpg_calls.append((pgid, sig)),
        )
        proc = MagicMock()
        proc.pid = 55557
        proc.returncode = None
        started = _asyncio.Event()

        async def _hang(*a, **k):
            started.set()
            await _asyncio.sleep(600)

        proc.communicate = _hang
        proc.wait = AsyncMock(return_value=-9)

        async def fake_exec(*args, **kwargs):
            return proc

        monkeypatch.setattr(_asyncio, "create_subprocess_exec", fake_exec)
        engine = DiagnosisEngine(GuardianConfig())
        task = _asyncio.get_running_loop().create_task(engine._resolve_cc_env("claude"))
        await started.wait()
        task.cancel()
        with pytest.raises(_asyncio.CancelledError):
            await task
        assert killpg_calls and killpg_calls[0][0] == 55557


class TestCCErrorReason:
    """A failed recovery-brain run reports WHY. Claude Code puts the reason in
    its stdout JSON envelope and may leave stderr empty (measured: an auth
    failure exits 1 with result "Failed to authenticate. API Error: 401 ...")."""

    def _engine(self, tmp_path, monkeypatch, stdout_json: str, exit_code: int):
        from unittest.mock import AsyncMock

        stub = tmp_path / "claude"
        stub.write_text(
            "#!/bin/sh\ncat > /dev/null\n"
            f"cat <<'STUBEOF'\n{stdout_json}\nSTUBEOF\nexit {exit_code}\n"
        )
        stub.chmod(0o755)
        config = GuardianConfig()
        config.cc.path = str(stub)
        config.cc.work_dir = str(tmp_path / "work")
        monkeypatch.setattr(
            "genesis.guardian.snapshots.SnapshotManager.check_pool_space",
            AsyncMock(return_value=10.0),
        )
        monkeypatch.setattr(
            "genesis.guardian.diagnosis.DiagnosisEngine._resolve_cc_env",
            AsyncMock(return_value=None),
        )
        return DiagnosisEngine(config)

    @pytest.mark.asyncio
    async def test_exit_1_names_the_reason_from_stdout(self, tmp_path, monkeypatch):
        from genesis.guardian.diagnosis import CCDiagnosisError

        body = json.dumps({
            "type": "result", "is_error": True, "terminal_reason": "api_error",
            "result": "Failed to authenticate. API Error: 401 Invalid bearer token",
            "api_error_status": 401,
        })
        engine = self._engine(tmp_path, monkeypatch, body, 1)
        with pytest.raises(CCDiagnosisError) as exc:
            await engine._diagnose_with_cc(_snap(container_status="Running"), "s")
        msg = str(exc.value)
        assert "CC exited with code 1" in msg
        assert "Failed to authenticate" in msg and "api_error_status 401" in msg, msg

    @pytest.mark.asyncio
    async def test_exit_0_with_is_error_is_a_failure_with_its_reason(self, tmp_path, monkeypatch):
        from genesis.guardian.diagnosis import CCDiagnosisError

        body = json.dumps({"type": "result", "is_error": True, "result": "Overloaded"})
        engine = self._engine(tmp_path, monkeypatch, body, 0)
        with pytest.raises(CCDiagnosisError, match="CC reported an error: Overloaded"):
            await engine._diagnose_with_cc(_snap(container_status="Running"), "s")

    @pytest.mark.asyncio
    async def test_no_mcp_config_is_written_when_missing(self, tmp_path, monkeypatch):
        from genesis.guardian.diagnosis import CCDiagnosisError

        engine = self._engine(tmp_path, monkeypatch, json.dumps({"is_error": True, "result": "x"}), 1)
        cfg = tmp_path / "work" / "config" / "no_mcp.json"
        assert not cfg.exists()
        with pytest.raises(CCDiagnosisError):
            await engine._diagnose_with_cc(_snap(container_status="Running"), "s")
        assert json.loads(cfg.read_text()) == {"mcpServers": {}}


def test_cc_error_reason_falls_back_to_stderr_then_says_nothing_was_reported():
    from genesis.guardian.diagnosis import _cc_error_reason

    assert _cc_error_reason("not json", "boom on stderr") == "boom on stderr"
    assert _cc_error_reason("", "") == "no error reported on stdout or stderr"
    long = json.dumps({"is_error": True, "result": "x" * 1000})
    assert len(_cc_error_reason(long, "")) == 300
