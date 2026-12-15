"""Tests for genesis.autonomy.executor.review.TaskReviewer."""

from __future__ import annotations

import asyncio
import json
import signal
from dataclasses import dataclass
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from genesis.autonomy.executor.review import (
    TaskReviewer,
)
from genesis.cc.types import CCOutput

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _no_codex(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prevent real codex exec from running in tests.

    Tests that specifically test the codex path patch this themselves.
    """
    monkeypatch.setattr(
        "genesis.util.codex_cli.shutil.which",
        lambda name: None,
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@dataclass
class FakeRoutingResult:
    success: bool
    content: str | None = None
    error: str | None = None
    cost_usd: float = 0.0


def _make_router(
    response_content: str | None,
    success: bool = True,
) -> AsyncMock:
    """Create a mock router that returns the same response for all call sites."""
    router = AsyncMock()
    router.route_call = AsyncMock(
        return_value=FakeRoutingResult(success=success, content=response_content),
    )
    return router


def _make_multi_router(
    responses: dict[str, tuple[bool, str | None]],
) -> AsyncMock:
    """Router that returns different responses per call site ID.

    ``responses`` maps call-site ID to ``(success, content)`` tuples.
    Unrecognized call sites return a failure.
    """
    async def _route(call_site_id: str, messages: list, **kwargs):
        entry = responses.get(call_site_id)
        if entry is None:
            return FakeRoutingResult(success=False)
        return FakeRoutingResult(success=entry[0], content=entry[1])

    router = AsyncMock()
    router.route_call = AsyncMock(side_effect=_route)
    return router


# ---------------------------------------------------------------------------
# Plan review tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestReviewPlan:
    async def test_passes_clean_plan(self) -> None:
        body = json.dumps({"passed": True, "gaps": [], "recommendations": []})
        reviewer = TaskReviewer(router=_make_router(body))
        result = await reviewer.review_plan("# Plan\nDo things", "Build X")

        assert result.passed is True
        assert result.gaps == []

    async def test_identifies_gaps(self) -> None:
        body = json.dumps({
            "passed": False,
            "gaps": ["Missing success criteria", "No test plan"],
            "recommendations": ["Add tests"],
        })
        reviewer = TaskReviewer(router=_make_router(body))
        result = await reviewer.review_plan("# Plan\nDo things", "Build X")

        assert result.passed is False
        assert len(result.gaps) == 2
        assert "Missing success criteria" in result.gaps

    async def test_routing_failure_passthrough(self) -> None:
        reviewer = TaskReviewer(router=_make_router(None, success=False))
        result = await reviewer.review_plan("# Plan", "task")

        # Should pass through rather than blocking
        assert result.passed is True

    async def test_routing_exception_passthrough(self) -> None:
        router = AsyncMock()
        router.route_call = AsyncMock(side_effect=RuntimeError("network"))
        reviewer = TaskReviewer(router=router)
        result = await reviewer.review_plan("# Plan", "task")

        assert result.passed is True

    async def test_unparseable_response_passes(self) -> None:
        reviewer = TaskReviewer(router=_make_router("This is not JSON at all"))
        result = await reviewer.review_plan("# Plan", "task")

        assert result.passed is True
        # Raw snippet should be in recommendations
        assert len(result.recommendations) == 1
        assert "This is not JSON" in result.recommendations[0]

    async def test_code_fenced_json_parsed(self) -> None:
        body = '```json\n{"passed": false, "gaps": ["gap1"]}\n```'
        reviewer = TaskReviewer(router=_make_router(body))
        result = await reviewer.review_plan("plan", "task")

        assert result.passed is False
        assert result.gaps == ["gap1"]


# ---------------------------------------------------------------------------
# Verify deliverable tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestVerifyDeliverable:
    async def test_passes_both_gates(self) -> None:
        pass_json = json.dumps({"verdict": "pass", "issues": [], "feedback": "OK"})
        reviewer = TaskReviewer(router=_make_router(pass_json))
        result = await reviewer.verify_deliverable(
            "def foo():\n    return 42\n# done",
            "Write a function",
        )

        assert result.passed is True
        assert result.programmatic_issues == []
        assert result.skipped_reason is None

    async def test_fails_programmatic_empty(self) -> None:
        router = _make_router("should not be called")
        reviewer = TaskReviewer(router=router)
        result = await reviewer.verify_deliverable("", "Write something")

        assert result.passed is False
        assert "empty" in result.programmatic_issues[0].lower()
        # LLM should not have been called for review sites
        calls = router.route_call.call_args_list
        for call in calls:
            site = call[0][0]
            assert site not in ("17_executor_review", "20_adversarial_counterargument")

    async def test_fails_programmatic_short_code(self) -> None:
        reviewer = TaskReviewer(router=_make_router("ignored"))
        result = await reviewer.verify_deliverable(
            "x = 1\ny = 2",
            "Write a module",
            task_type="code",
        )

        assert result.passed is False
        assert any("suspiciously short" in i for i in result.programmatic_issues)

    async def test_short_non_code_passes_programmatic(self) -> None:
        """Short deliverable for non-code task types should NOT fail programmatic check."""
        pass_json = json.dumps({"verdict": "pass"})
        reviewer = TaskReviewer(router=_make_router(pass_json))
        result = await reviewer.verify_deliverable(
            "Analysis: yes",
            "Analyze the data",
            task_type="research",
        )

        assert result.passed is True
        assert result.programmatic_issues == []

    async def test_fails_fresh_eyes(self) -> None:
        responses = {
            "17_executor_review": (True, json.dumps({"verdict": "fail", "issues": ["bad"]})),
            "20_adversarial_counterargument": (True, json.dumps({"verdict": "pass"})),
        }
        reviewer = TaskReviewer(router=_make_multi_router(responses))
        result = await reviewer.verify_deliverable(
            "def foo():\n    return 42\n# end",
            "Write a function",
        )

        assert result.passed is False

    async def test_fails_adversarial(self) -> None:
        responses = {
            "17_executor_review": (True, json.dumps({"verdict": "pass"})),
            "20_adversarial_counterargument": (True, json.dumps({"verdict": "fail", "issues": ["flaw"]})),
        }
        reviewer = TaskReviewer(router=_make_multi_router(responses))
        result = await reviewer.verify_deliverable(
            "def foo():\n    return 42\n# end",
            "Write a function",
        )

        assert result.passed is False

    async def test_amendment5_both_fail_skip_warning(self) -> None:
        """Amendment #5: both routing fail -> deliver with warning."""
        responses = {
            "17_executor_review": (False, None),
            "20_adversarial_counterargument": (False, None),
        }
        reviewer = TaskReviewer(router=_make_multi_router(responses))
        result = await reviewer.verify_deliverable(
            "def foo():\n    return 42\n# end",
            "Write a function",
        )

        assert result.passed is True
        assert result.skipped_reason is not None
        assert "cross-vendor" in result.skipped_reason.lower()

    async def test_one_routing_fails_other_succeeds(self) -> None:
        responses = {
            "17_executor_review": (False, None),
            "20_adversarial_counterargument": (True, json.dumps({"verdict": "pass"})),
        }
        reviewer = TaskReviewer(router=_make_multi_router(responses))
        result = await reviewer.verify_deliverable(
            "def foo():\n    return 42\n# end",
            "Write a function",
        )

        assert result.passed is True
        assert result.fresh_eyes_feedback is None
        assert result.adversarial_feedback is not None

    async def test_iteration_field_passthrough(self) -> None:
        pass_json = json.dumps({"verdict": "pass"})
        reviewer = TaskReviewer(router=_make_router(pass_json))
        result = await reviewer.verify_deliverable(
            "def foo():\n    return 42\n# end",
            "Write a function",
            iteration=3,
        )

        assert result.iteration == 3


# ---------------------------------------------------------------------------
# Feedback assessment tests
# ---------------------------------------------------------------------------


class TestFeedbackAssessment:
    def test_json_pass_verdict(self) -> None:
        reviewer = TaskReviewer(router=AsyncMock())
        assert reviewer._assess_feedback(
            json.dumps({"verdict": "pass"}), None,
        ) is True

    def test_json_fail_verdict(self) -> None:
        reviewer = TaskReviewer(router=AsyncMock())
        assert reviewer._assess_feedback(
            json.dumps({"verdict": "fail", "issues": ["bad"]}), None,
        ) is False

    def test_code_fenced_json(self) -> None:
        reviewer = TaskReviewer(router=AsyncMock())
        fenced = '```json\n{"verdict": "fail"}\n```'
        assert reviewer._assess_feedback(fenced, None) is False

    def test_keyword_heuristic_fail(self) -> None:
        reviewer = TaskReviewer(router=AsyncMock())
        # Non-JSON with the verdict pattern
        text = 'The result has "verdict": "fail" because of issues'
        assert reviewer._assess_feedback(text, None) is False

    def test_no_signal_fails(self) -> None:
        reviewer = TaskReviewer(router=AsyncMock())
        assert reviewer._assess_feedback(
            "Looks good overall, nice work", None,
        ) is False

    def test_both_none_passes(self) -> None:
        reviewer = TaskReviewer(router=AsyncMock())
        assert reviewer._assess_feedback(None, None) is True

    def test_adversarial_fail_overrides_fresh_pass(self) -> None:
        reviewer = TaskReviewer(router=AsyncMock())
        assert reviewer._assess_feedback(
            json.dumps({"verdict": "pass"}),
            json.dumps({"verdict": "fail"}),
        ) is False


# ---------------------------------------------------------------------------
# Tool-capable verification chain tests
# ---------------------------------------------------------------------------


def _codex_jsonl_output(text: str) -> bytes:
    """Build fake codex --json JSONL output containing an agent_message."""
    item = {
        "type": "item.completed",
        "item": {"type": "agent_message", "text": text},
    }
    return (json.dumps(item) + "\n").encode("utf-8")


def _make_fake_cc_output(
    text: str = "", is_error: bool = False, error_message: str | None = None,
) -> CCOutput:
    return CCOutput(
        session_id="test-session",
        text=text,
        model_used="claude-sonnet-4-6",
        cost_usd=0.01,
        input_tokens=100,
        output_tokens=50,
        duration_ms=1000,
        exit_code=0 if not is_error else 1,
        is_error=is_error,
        error_message=error_message,
    )


@pytest.mark.asyncio
class TestVerifyViaCodex:
    async def test_codex_not_installed_returns_none(self) -> None:
        """When codex is not on PATH, _verify_via_codex returns None."""
        # _no_codex fixture already patches shutil.which -> None
        reviewer = TaskReviewer(router=AsyncMock())
        result = await reviewer._verify_via_codex("deliverable", "requirements")
        assert result is None

    async def test_codex_pass(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """When codex returns a verdict, parse the JSONL output."""
        monkeypatch.setattr(
            "genesis.util.codex_cli.shutil.which",
            lambda name: "/usr/bin/codex",
        )
        verdict_text = json.dumps({
            "verdict": "pass",
            "checks": [{"criterion": "file exists", "verified": True}],
        })

        fake_proc = AsyncMock()
        fake_proc.communicate = AsyncMock(
            return_value=(_codex_jsonl_output(verdict_text), b""),
        )
        fake_proc.returncode = 0

        with patch(
            "genesis.autonomy.executor.review.asyncio.create_subprocess_exec",
            return_value=fake_proc,
        ):
            reviewer = TaskReviewer(router=AsyncMock())
            result = await reviewer._verify_via_codex("deliverable", "reqs")

        assert result is not None
        assert "pass" in result

    async def test_codex_nonzero_exit_returns_none(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(
            "genesis.util.codex_cli.shutil.which",
            lambda name: "/usr/bin/codex",
        )

        fake_proc = AsyncMock()
        fake_proc.communicate = AsyncMock(return_value=(b"", b"error"))
        fake_proc.returncode = 1

        with patch(
            "genesis.autonomy.executor.review.asyncio.create_subprocess_exec",
            return_value=fake_proc,
        ):
            reviewer = TaskReviewer(router=AsyncMock())
            result = await reviewer._verify_via_codex("deliverable", "reqs")

        assert result is None

    @pytest.mark.parametrize("payload", [
        b"{}\n", b"[]\n", b'{"type":"item.completed","item":[]}',
        b'{"type":"item.completed","item":{"type":"agent_message","text":7}}',
    ])
    async def test_codex_empty_output_remains_invalid(
        self, monkeypatch: pytest.MonkeyPatch, payload,
    ) -> None:
        monkeypatch.setattr(
            "genesis.util.codex_cli.shutil.which",
            lambda name: "/usr/bin/codex",
        )

        fake_proc = AsyncMock()
        fake_proc.communicate = AsyncMock(return_value=(payload, b""))
        fake_proc.returncode = 0

        with patch(
            "genesis.autonomy.executor.review.asyncio.create_subprocess_exec",
            return_value=fake_proc,
        ):
            reviewer = TaskReviewer(router=AsyncMock())
            result = await reviewer._verify_via_codex("deliverable", "reqs")

        assert result == ""

    async def test_codex_hang_times_out_and_returns_none(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A hung ``codex exec`` must be killed at the timeout and return
        None (the existing degradation path), not block forever.

        Regression guard: without a timeout, a hung codex (known upstream
        model-catalog refresh hang) wedges the autonomy executor semaphore
        indefinitely, since verify_deliverable runs under it.
        """
        monkeypatch.setattr(
            "genesis.util.codex_cli.shutil.which",
            lambda name: "/usr/bin/codex",
        )
        # Tiny timeout so the test does not actually wait.
        monkeypatch.setattr(
            "genesis.autonomy.executor.review._CODEX_EXEC_TIMEOUT_S",
            0.05,
        )

        async def _never_returns(*_args, **_kwargs):
            await asyncio.sleep(3600)  # hang well past the timeout

        killpg_calls: list[tuple[int, int]] = []
        monkeypatch.setattr(
            "genesis.util.proc_kill.os.killpg",
            lambda pgid, sig: killpg_calls.append((pgid, sig)),
        )

        # MagicMock base so .kill() is synchronous (like real Popen.kill);
        # .communicate/.wait are async. pid == its own pgid (start_new_session).
        fake_proc = MagicMock()
        fake_proc.pid = 424242
        fake_proc.returncode = None
        fake_proc.communicate = _never_returns
        fake_proc.wait = AsyncMock()

        with patch(
            "genesis.autonomy.executor.review.asyncio.create_subprocess_exec",
            return_value=fake_proc,
        ):
            reviewer = TaskReviewer(router=AsyncMock())
            # Outer guard: if the fix is absent the inner call hangs, and
            # this raises TimeoutError -> the test fails (RED), rather than
            # hanging the suite.
            result = await asyncio.wait_for(
                reviewer._verify_via_codex("deliverable", "reqs"),
                timeout=5,
            )

        assert result is None
        # The hung tree must have been group-killed and then reaped.
        assert killpg_calls == [(424242, signal.SIGKILL)]
        fake_proc.wait.assert_awaited()

    async def test_codex_hang_kills_group_by_pid_not_getpgid(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """The group is signalled by proc.pid DIRECTLY (== pgid under
        start_new_session), NOT via os.getpgid — so that a reaped group leader
        (whose descendant still holds the pipe) can't defeat the tree-kill.
        getpgid must not even be consulted."""
        monkeypatch.setattr(
            "genesis.util.codex_cli.shutil.which",
            lambda name: "/usr/bin/codex",
        )
        monkeypatch.setattr(
            "genesis.autonomy.executor.review._CODEX_EXEC_TIMEOUT_S", 0.05,
        )

        async def _never_returns(*_args, **_kwargs):
            await asyncio.sleep(3600)

        killpg_calls: list[tuple[int, int]] = []
        monkeypatch.setattr(
            "genesis.util.proc_kill.os.killpg",
            lambda pgid, sig: killpg_calls.append((pgid, sig)),
        )

        def _fail_getpgid(_pid):
            raise AssertionError("getpgid must not be called (leader may be reaped)")
        monkeypatch.setattr(
            "genesis.autonomy.executor.review.os.getpgid", _fail_getpgid,
        )

        fake_proc = MagicMock()
        fake_proc.pid = 4242
        fake_proc.returncode = None
        fake_proc.communicate = _never_returns
        fake_proc.wait = AsyncMock()

        with patch(
            "genesis.autonomy.executor.review.asyncio.create_subprocess_exec",
            return_value=fake_proc,
        ):
            reviewer = TaskReviewer(router=AsyncMock())
            result = await asyncio.wait_for(
                reviewer._verify_via_codex("deliverable", "reqs"), timeout=5,
            )

        assert result is None
        assert killpg_calls == [(4242, signal.SIGKILL)]
        # Group kill taken -> the direct proc.kill() fallback is NOT used.
        fake_proc.kill.assert_not_called()

    async def test_codex_hang_pgid_guard_refuses_group_kill(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """If proc.pid (== pgid) is <=1, killpg MUST NOT fire (killpg(1|0, sig)
        would signal every process in the container); fall back to proc.kill()."""
        monkeypatch.setattr(
            "genesis.util.codex_cli.shutil.which",
            lambda name: "/usr/bin/codex",
        )
        monkeypatch.setattr(
            "genesis.autonomy.executor.review._CODEX_EXEC_TIMEOUT_S", 0.05,
        )

        async def _never_returns(*_args, **_kwargs):
            await asyncio.sleep(3600)

        killpg_calls: list[tuple[int, int]] = []
        monkeypatch.setattr(
            "genesis.util.proc_kill.os.killpg",
            lambda pgid, sig: killpg_calls.append((pgid, sig)),
        )

        fake_proc = MagicMock()
        fake_proc.pid = 1  # degenerate pgid -> guard must refuse killpg
        fake_proc.returncode = None
        fake_proc.communicate = _never_returns
        fake_proc.wait = AsyncMock()

        with patch(
            "genesis.autonomy.executor.review.asyncio.create_subprocess_exec",
            return_value=fake_proc,
        ):
            reviewer = TaskReviewer(router=AsyncMock())
            result = await asyncio.wait_for(
                reviewer._verify_via_codex("deliverable", "reqs"), timeout=5,
            )

        assert result is None
        assert killpg_calls == []            # guard refused the group kill
        fake_proc.kill.assert_called_once()  # fell back to the direct kill

    async def test_codex_spawn_timeout_degrades_not_crash(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """A spawn-time TimeoutError (e.g. ETIMEDOUT from execve/chdir, which is
        an OSError subclass) must degrade to None via the spawn handler — NOT
        reach the timeout-kill path with an unbound proc (UnboundLocalError)."""
        monkeypatch.setattr(
            "genesis.util.codex_cli.shutil.which",
            lambda name: "/usr/bin/codex",
        )

        async def _spawn_times_out(*_args, **_kwargs):
            raise TimeoutError("ETIMEDOUT on spawn")

        with patch(
            "genesis.autonomy.executor.review.asyncio.create_subprocess_exec",
            _spawn_times_out,
        ):
            reviewer = TaskReviewer(router=AsyncMock())
            result = await reviewer._verify_via_codex("deliverable", "reqs")

        assert result is None

    async def test_codex_kill_reap_is_bounded(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """If the post-kill reap (proc.wait) itself hangs (paused pipe transport
        edge), the bounded wait_for must still let _verify_via_codex return None
        rather than re-wedging the executor."""
        monkeypatch.setattr(
            "genesis.util.codex_cli.shutil.which",
            lambda name: "/usr/bin/codex",
        )
        monkeypatch.setattr(
            "genesis.autonomy.executor.review._CODEX_EXEC_TIMEOUT_S", 0.05,
        )
        monkeypatch.setattr(
            "genesis.util.proc_kill.DEFAULT_REAP_TIMEOUT_S", 0.05,
        )
        monkeypatch.setattr(
            "genesis.util.proc_kill.os.killpg", lambda pgid, sig: None,
        )

        async def _never_returns(*_args, **_kwargs):
            await asyncio.sleep(3600)

        fake_proc = MagicMock()
        fake_proc.pid = 555
        fake_proc.returncode = None
        fake_proc.communicate = _never_returns
        fake_proc.wait = _never_returns  # reap hangs too

        with patch(
            "genesis.autonomy.executor.review.asyncio.create_subprocess_exec",
            return_value=fake_proc,
        ):
            reviewer = TaskReviewer(router=AsyncMock())
            # Outer guard well above both inner bounds (0.05 + 0.05).
            result = await asyncio.wait_for(
                reviewer._verify_via_codex("deliverable", "reqs"), timeout=5,
            )

        assert result is None


class TestCodexTimeoutEnvParse:
    """_read_codex_timeout_s must fail safe: a malformed/non-positive override
    parsed at import must not crash the autonomy executor's import."""

    def test_default_when_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from genesis.autonomy.executor.review import (
            _DEFAULT_CODEX_EXEC_TIMEOUT_S,
            _read_codex_timeout_s,
        )
        monkeypatch.delenv("GENESIS_CODEX_REVIEW_TIMEOUT_S", raising=False)
        assert _read_codex_timeout_s() == _DEFAULT_CODEX_EXEC_TIMEOUT_S

    def test_valid_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from genesis.autonomy.executor.review import _read_codex_timeout_s
        monkeypatch.setenv("GENESIS_CODEX_REVIEW_TIMEOUT_S", "600")
        assert _read_codex_timeout_s() == 600.0

    def test_malformed_falls_back(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from genesis.autonomy.executor.review import (
            _DEFAULT_CODEX_EXEC_TIMEOUT_S,
            _read_codex_timeout_s,
        )
        monkeypatch.setenv("GENESIS_CODEX_REVIEW_TIMEOUT_S", "2h")
        assert _read_codex_timeout_s() == _DEFAULT_CODEX_EXEC_TIMEOUT_S

    def test_nonpositive_falls_back(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from genesis.autonomy.executor.review import (
            _DEFAULT_CODEX_EXEC_TIMEOUT_S,
            _read_codex_timeout_s,
        )
        monkeypatch.setenv("GENESIS_CODEX_REVIEW_TIMEOUT_S", "0")
        assert _read_codex_timeout_s() == _DEFAULT_CODEX_EXEC_TIMEOUT_S

    def test_infinity_falls_back(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """inf parses via float() but would silently remove the hard bound."""
        from genesis.autonomy.executor.review import (
            _DEFAULT_CODEX_EXEC_TIMEOUT_S,
            _read_codex_timeout_s,
        )
        monkeypatch.setenv("GENESIS_CODEX_REVIEW_TIMEOUT_S", "inf")
        assert _read_codex_timeout_s() == _DEFAULT_CODEX_EXEC_TIMEOUT_S

    def test_nan_falls_back(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """nan parses via float() but corrupts asyncio's wait_for timer."""
        from genesis.autonomy.executor.review import (
            _DEFAULT_CODEX_EXEC_TIMEOUT_S,
            _read_codex_timeout_s,
        )
        monkeypatch.setenv("GENESIS_CODEX_REVIEW_TIMEOUT_S", "nan")
        assert _read_codex_timeout_s() == _DEFAULT_CODEX_EXEC_TIMEOUT_S


@pytest.mark.asyncio
class TestCodexSpawnOptions:
    async def test_codex_spawned_in_new_session(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """codex must be spawned with start_new_session=True (its own
        session/group) so the timeout tree-kill can killpg it safely — and
        NOT via preexec_fn (post-fork deadlock risk in the threaded server)."""
        monkeypatch.setattr(
            "genesis.util.codex_cli.shutil.which",
            lambda name: "/usr/bin/codex",
        )

        captured: dict[str, object] = {}

        async def _fake_exec(*_args, **kwargs):
            captured.update(kwargs)
            fake = MagicMock()
            fake.returncode = 0
            fake.communicate = AsyncMock(
                return_value=(_codex_jsonl_output(json.dumps({"verdict": "pass"})), b""),
            )
            return fake

        monkeypatch.setattr(
            "genesis.autonomy.executor.review.asyncio.create_subprocess_exec",
            _fake_exec,
        )
        reviewer = TaskReviewer(router=AsyncMock())
        result = await reviewer._verify_via_codex("deliverable", "reqs")

        assert result is not None
        assert captured.get("start_new_session") is True
        assert "preexec_fn" not in captured


@pytest.mark.asyncio
class TestVerifyViaInvoker:
    async def test_invoker_none_returns_none(self) -> None:
        reviewer = TaskReviewer(router=AsyncMock(), invoker=None)
        result = await reviewer._verify_via_invoker("deliverable", "reqs")
        assert result is None

    async def test_invoker_pass(self) -> None:
        invoker = AsyncMock()
        invoker.run = AsyncMock(
            return_value=_make_fake_cc_output(
                text=json.dumps({"verdict": "pass"}),
            ),
        )
        reviewer = TaskReviewer(router=AsyncMock(), invoker=invoker)
        result = await reviewer._verify_via_invoker("deliverable", "reqs")

        assert result is not None
        assert "pass" in result

    async def test_invoker_error_returns_none(self) -> None:
        invoker = AsyncMock()
        invoker.run = AsyncMock(
            return_value=_make_fake_cc_output(
                is_error=True, error_message="session failed",
            ),
        )
        reviewer = TaskReviewer(router=AsyncMock(), invoker=invoker)
        result = await reviewer._verify_via_invoker("deliverable", "reqs")
        assert result is None

    async def test_invoker_exception_returns_none(self) -> None:
        invoker = AsyncMock()
        invoker.run = AsyncMock(side_effect=RuntimeError("crash"))
        reviewer = TaskReviewer(router=AsyncMock(), invoker=invoker)
        result = await reviewer._verify_via_invoker("deliverable", "reqs")
        assert result is None


@pytest.mark.asyncio
class TestToolCapableReviewChain:
    async def test_codex_success_skips_invoker(
        self, monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """When codex succeeds, invoker and API are not called."""
        monkeypatch.setattr(
            "genesis.util.codex_cli.shutil.which",
            lambda name: "/usr/bin/codex",
        )
        verdict = json.dumps({"verdict": "pass"})

        fake_proc = AsyncMock()
        fake_proc.communicate = AsyncMock(
            return_value=(_codex_jsonl_output(verdict), b""),
        )
        fake_proc.returncode = 0

        invoker = AsyncMock()
        router = AsyncMock()

        with patch(
            "genesis.autonomy.executor.review.asyncio.create_subprocess_exec",
            return_value=fake_proc,
        ):
            reviewer = TaskReviewer(router=router, invoker=invoker)
            result = await reviewer._tool_capable_review("deliverable", "reqs")

        assert result is not None
        # Invoker should NOT have been called
        invoker.run.assert_not_called()
        # Router (API fallback) should NOT have been called for adversarial
        for call in router.route_call.call_args_list:
            assert "20_adversarial" not in call[0][0]

    async def test_codex_fail_falls_to_invoker(self) -> None:
        """When codex is not installed, invoker is tried next."""
        # _no_codex fixture: shutil.which -> None
        invoker = AsyncMock()
        invoker.run = AsyncMock(
            return_value=_make_fake_cc_output(
                text=json.dumps({"verdict": "pass"}),
            ),
        )
        reviewer = TaskReviewer(router=AsyncMock(), invoker=invoker)
        result = await reviewer._tool_capable_review("deliverable", "reqs")

        assert result is not None
        invoker.run.assert_called_once()

    async def test_all_fail_falls_to_api(self) -> None:
        """When codex and invoker both fail, API call site 20 is used."""
        # codex not installed (_no_codex fixture), invoker=None
        pass_json = json.dumps({"verdict": "pass"})
        router = _make_router(pass_json)
        reviewer = TaskReviewer(router=router, invoker=None)
        result = await reviewer._tool_capable_review("deliverable", "reqs")

        assert result is not None
        # Verify the router was called with adversarial call site
        router.route_call.assert_called()

    async def test_chain_total_failure(self) -> None:
        """When all three links fail, returns None."""
        # codex not installed, invoker=None, router returns failure
        router = _make_router(None, success=False)
        reviewer = TaskReviewer(router=router, invoker=None)
        result = await reviewer._tool_capable_review("deliverable", "reqs")
        assert result is None


# ---------------------------------------------------------------------------
# Pre-mortem tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
class TestPreMortem:
    async def test_high_confidence_returns_result(self) -> None:
        """Confidence > 70 returns PreMortemResult with all fields."""
        body = json.dumps({
            "failure_modes": ["API rate limit", "Schema change"],
            "invalid_assumptions": ["API is stable"],
            "mitigations": ["Add retry logic"],
            "confidence": 85,
        })
        reviewer = TaskReviewer(router=_make_router(body))
        result = await reviewer.pre_mortem("# Plan\nDo X", "Build API")

        assert result is not None
        assert result.confidence == 85
        assert len(result.failure_modes) == 2
        assert len(result.mitigations) == 1

    async def test_low_confidence_returns_result(self) -> None:
        """Confidence < 50 is returned (engine decides to block)."""
        body = json.dumps({
            "failure_modes": ["Fundamental approach wrong"],
            "invalid_assumptions": ["Assumes non-existent API"],
            "mitigations": ["Research API first"],
            "confidence": 30,
        })
        reviewer = TaskReviewer(router=_make_router(body))
        result = await reviewer.pre_mortem("# Bad plan", "Doomed task")

        assert result is not None
        assert result.confidence == 30

    async def test_medium_confidence_includes_mitigations(self) -> None:
        """Confidence 50-70 includes mitigations for injection."""
        body = json.dumps({
            "failure_modes": ["Partial coverage"],
            "invalid_assumptions": [],
            "mitigations": ["Add edge case handling", "Verify assumptions"],
            "confidence": 60,
        })
        reviewer = TaskReviewer(router=_make_router(body))
        result = await reviewer.pre_mortem("# Plan", "Build X")

        assert result is not None
        assert result.confidence == 60
        assert len(result.mitigations) == 2

    async def test_routing_failure_returns_none(self) -> None:
        """Fail-open: routing failure -> None (don't block execution)."""
        reviewer = TaskReviewer(router=_make_router(None, success=False))
        result = await reviewer.pre_mortem("# Plan", "task")

        assert result is None

    async def test_routing_exception_returns_none(self) -> None:
        """Fail-open: routing exception -> None."""
        router = AsyncMock()
        router.route_call = AsyncMock(side_effect=RuntimeError("network"))
        reviewer = TaskReviewer(router=router)
        result = await reviewer.pre_mortem("# Plan", "task")

        assert result is None

    async def test_invalid_json_returns_none(self) -> None:
        """Unparseable response -> None (fail-open)."""
        reviewer = TaskReviewer(router=_make_router("not json at all"))
        result = await reviewer.pre_mortem("# Plan", "task")

        assert result is None

    async def test_missing_confidence_returns_none(self) -> None:
        """JSON without numeric confidence field -> None."""
        body = json.dumps({"failure_modes": ["x"], "confidence": "high"})
        reviewer = TaskReviewer(router=_make_router(body))
        result = await reviewer.pre_mortem("# Plan", "task")

        assert result is None

    async def test_json_in_markdown_block_parsed(self) -> None:
        """JSON wrapped in markdown code fences is extracted."""
        inner = json.dumps({
            "failure_modes": ["risk"],
            "invalid_assumptions": [],
            "mitigations": [],
            "confidence": 75,
        })
        body = f"```json\n{inner}\n```"
        reviewer = TaskReviewer(router=_make_router(body))
        result = await reviewer.pre_mortem("# Plan", "task")

        assert result is not None
        assert result.confidence == 75


# ---------------------------------------------------------------------------
# Fresh-eyes (text-only) reviewer scoping — must not judge file existence
# ---------------------------------------------------------------------------


class TestFreshEyesPromptScoping:
    """The text-only fresh-eyes reviewer has no filesystem access, so its
    prompt must forbid existence/location/execution judgments (which caused
    false 'artifacts not in main tree' failures on worktree-built code)."""

    def test_text_only_prompt_disclaims_fs_access(self) -> None:
        from genesis.autonomy.executor.review import (
            _CALL_SITE_EXECUTOR_REVIEW,
            TaskReviewer,
        )

        prompt = TaskReviewer._build_verify_prompt(
            _CALL_SITE_EXECUTOR_REVIEW,
            deliverable="Created src/genesis/skills/dad_joke/__init__.py in the worktree.",
            requirements="A dad_joke skill exists with a test.",
        )
        low = prompt.lower()
        # Must disclose no-fs access and forbid existence/location vetoes.
        assert "text-only" in low
        assert "no filesystem" in low
        assert "worktree" in low
        assert "main tree" in low
        # Must tell it not to fail on unverifiable existence.
        assert "do not fail" in low or "never" in low
        # Still carries the deliverable + requirements.
        assert "dad_joke" in prompt
        assert "## Requirements" in prompt

    def test_tool_capable_prompt_still_uses_tools(self) -> None:
        # The tool-capable verifier is unchanged — it SHOULD check reality.
        from genesis.autonomy.executor.review import TaskReviewer

        prompt = TaskReviewer._build_active_verify_prompt(
            deliverable="Made a file.", requirements="A file exists.",
        )
        low = prompt.lower()
        assert "read the file" in low
        assert "run the tests" in low


@pytest.mark.asyncio
async def test_codex_cancel_group_kills_and_reraises(monkeypatch):
    """Cancellation mid-verify must group-kill the detached codex tree before
    propagating — the same class as the timeout path (final-audit F2)."""
    monkeypatch.setattr(
        "genesis.util.codex_cli.shutil.which",
        lambda name: "/usr/bin/codex",
    )
    killpg_calls: list[tuple[int, int]] = []
    monkeypatch.setattr(
        "genesis.util.proc_kill.os.killpg",
        lambda pgid, sig: killpg_calls.append((pgid, sig)),
    )
    started = asyncio.Event()
    fake_proc = MagicMock()
    fake_proc.pid = 424244  # explicit — never a mock default
    fake_proc.returncode = None

    async def _hang(*a, **k):
        started.set()
        await asyncio.sleep(600)

    fake_proc.communicate = _hang
    fake_proc.wait = AsyncMock(return_value=-9)

    async def _fake_exec(*_args, **_kwargs):
        return fake_proc

    monkeypatch.setattr(
        "genesis.autonomy.executor.review.asyncio.create_subprocess_exec",
        _fake_exec,
    )
    reviewer = TaskReviewer(router=AsyncMock())
    task = asyncio.get_running_loop().create_task(
        reviewer._verify_via_codex("deliverable", "reqs")
    )
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert killpg_calls and killpg_calls[0][0] == 424244


@pytest.mark.parametrize("feedback", ["", "garbled", "{}", "[]", "true", '{"verdict":true}',
    '{"verdict":"PASS"}', '{"verdict":"pass","verdict":"fail"}',
    '```json\n{"verdict":"pass"}\n```\n```json\n{"verdict":"fail"}\n```',
    'Success: {"verdict":"pass"}'])
def test_unreadable_feedback_never_passes(feedback):
    reviewer = TaskReviewer(router=AsyncMock())
    assert reviewer._assess_feedback(feedback, None) is False


_CAPACITY_MARKER = "__decoder_capacity__"


def _capacity_feedback(verdict: str = "pass") -> str:
    # Marker only: _patch_capacity_decoder raises RecursionError for any
    # text carrying it. The fixture must not rely on a fixed nesting depth
    # exhausting the decoder — CPython 3.14 decodes nesting that exhausts
    # 3.12, so depth-based fixtures pass a verdict there instead of failing.
    return '{"verdict":"' + verdict + '","extra":"' + _CAPACITY_MARKER + '"}'


def _patch_capacity_decoder(monkeypatch: pytest.MonkeyPatch) -> None:
    real_loads = json.loads

    def loads(text, *args, **kwargs):
        if isinstance(text, str) and _CAPACITY_MARKER in text:
            raise RecursionError("maximum recursion depth exceeded (injected)")
        return real_loads(text, *args, **kwargs)

    monkeypatch.setattr("genesis.autonomy.executor.review.json.loads", loads)


class TestDecoderCapacityFeedback:
    def test_capacity_response_is_invalid_verdict_not_exception(self, monkeypatch):
        _patch_capacity_decoder(monkeypatch)
        reviewer = TaskReviewer(router=AsyncMock())
        assert reviewer._feedback_verdict(_capacity_feedback()) == "invalid"

    def test_capacity_response_never_passes_assessment(self, monkeypatch):
        _patch_capacity_decoder(monkeypatch)
        reviewer = TaskReviewer(router=AsyncMock())
        assert reviewer._assess_feedback(_capacity_feedback(verdict="pass"), None) is False

    def test_readable_nested_response_control_passes(self):
        reviewer = TaskReviewer(router=AsyncMock())
        nested = '{"verdict":"pass","extra":' + ("[" * 50) + "0" + ("]" * 50) + "}"
        assert reviewer._feedback_verdict(nested) == "pass"
        assert reviewer._assess_feedback(nested, None) is True

    def test_readable_nested_fail_control_fails(self):
        reviewer = TaskReviewer(router=AsyncMock())
        nested = '{"verdict":"fail","extra":' + ("[" * 50) + "0" + ("]" * 50) + "}"
        assert reviewer._feedback_verdict(nested) == "fail"
        assert reviewer._assess_feedback(nested, None) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("leg", ["fresh", "adversarial"])
@pytest.mark.parametrize("retry", ['{"verdict":"pass"}', '{"verdict":"fail"}', "invalid", None])
async def test_invalid_leg_retried_once_without_repeating_other(leg, retry):
    reviewer = TaskReviewer(router=AsyncMock())
    good = '{"verdict":"pass"}'
    reviewer._llm_review = AsyncMock(side_effect=["invalid", retry] if leg == "fresh" else [good])
    reviewer._tool_capable_review = AsyncMock(side_effect=["invalid", retry] if leg == "adversarial" else [good])
    result = await reviewer.verify_deliverable("one\ntwo\nthree", "requirements")
    assert reviewer._llm_review.await_count == (2 if leg == "fresh" else 1)
    assert reviewer._tool_capable_review.await_count == (2 if leg == "adversarial" else 1)
    assert result.passed is (retry == good)
    assert bool(result.review_error) is (retry in ("invalid", None))
    assert result.skipped_reason is None


@pytest.mark.asyncio
@pytest.mark.parametrize("empty", ["", None])
async def test_successful_empty_router_is_invalid_not_unavailable(empty):
    reviewer = TaskReviewer(router=_make_router(empty))
    result = await reviewer.verify_deliverable("one\ntwo\nthree", "requirements")
    assert result.passed is False
    assert result.review_error
    assert result.skipped_reason is None


@pytest.mark.asyncio
@pytest.mark.parametrize("other", [None, '{"verdict":"fail"}', "invalid"])
async def test_review_error_takes_precedence_over_other_leg(other):
    reviewer = TaskReviewer(router=AsyncMock())
    reviewer._llm_review = AsyncMock(side_effect=["invalid", None])
    reviewer._tool_capable_review = AsyncMock(return_value=other)
    result = await reviewer.verify_deliverable("one\ntwo\nthree", "requirements")
    assert result.passed is False and result.review_error
    assert result.skipped_reason is None
    assert reviewer._tool_capable_review.await_count == (2 if other == "invalid" else 1)


@pytest.mark.asyncio
async def test_invalid_retry_cancellation_propagates():
    reviewer = TaskReviewer(router=AsyncMock())
    reviewer._llm_review = AsyncMock(side_effect=["invalid", asyncio.CancelledError()])
    reviewer._tool_capable_review = AsyncMock(return_value='{"verdict":"pass"}')
    with pytest.raises(asyncio.CancelledError):
        await reviewer.verify_deliverable("one\ntwo\nthree", "requirements")


@pytest.mark.asyncio
@pytest.mark.parametrize("final", ['{"verdict":"pass"}', '{"verdict":"fail"}', "", "unreadable"])
async def test_codex_reviews_only_final_agent_message(monkeypatch, final):
    monkeypatch.setattr("genesis.util.codex_cli.shutil.which", lambda name: "/usr/bin/codex")
    payload = _codex_jsonl_output("Inspecting the worktree") + b"\n" + _codex_jsonl_output(final)
    proc = AsyncMock(returncode=0)
    proc.communicate = AsyncMock(return_value=(payload, b""))
    with patch("genesis.autonomy.executor.review.asyncio.create_subprocess_exec", return_value=proc):
        result = await TaskReviewer(router=AsyncMock())._verify_via_codex("deliverable", "requirements")
    assert result == final

@pytest.mark.asyncio
@pytest.mark.parametrize("leg", ["fresh", "adversarial"])
async def test_capacity_feedback_retried_and_recovers(leg, monkeypatch):
    _patch_capacity_decoder(monkeypatch)
    reviewer = TaskReviewer(router=AsyncMock())
    good = '{"verdict":"pass"}'
    reviewer._llm_review = AsyncMock(side_effect=[_capacity_feedback(), good] if leg == "fresh" else [good])
    reviewer._tool_capable_review = AsyncMock(side_effect=[_capacity_feedback(), good] if leg == "adversarial" else [good])

    result = await reviewer.verify_deliverable("one\ntwo\nthree", "requirements")

    assert reviewer._llm_review.await_count == (2 if leg == "fresh" else 1)
    assert reviewer._tool_capable_review.await_count == (2 if leg == "adversarial" else 1)
    assert result.passed is True
    assert result.review_error is None
    assert result.skipped_reason is None


@pytest.mark.asyncio
@pytest.mark.parametrize("leg", ["fresh", "adversarial"])
async def test_capacity_feedback_repeated_blocks_without_delivery(leg, monkeypatch):
    _patch_capacity_decoder(monkeypatch)
    reviewer = TaskReviewer(router=AsyncMock())
    good = '{"verdict":"pass"}'
    reviewer._llm_review = AsyncMock(side_effect=[_capacity_feedback(), _capacity_feedback()] if leg == "fresh" else [good])
    reviewer._tool_capable_review = AsyncMock(side_effect=[_capacity_feedback(), _capacity_feedback()] if leg == "adversarial" else [good])

    result = await reviewer.verify_deliverable("one\ntwo\nthree", "requirements")

    assert result.passed is False
    assert result.review_error
    assert "invalid or unavailable after retry" in result.review_error
    assert result.skipped_reason is None


@pytest.mark.asyncio
@pytest.mark.parametrize("leg", ["fresh", "adversarial"])
async def test_capacity_feedback_retry_unavailable_blocks(leg, monkeypatch):
    _patch_capacity_decoder(monkeypatch)
    reviewer = TaskReviewer(router=AsyncMock())
    good = '{"verdict":"pass"}'
    reviewer._llm_review = AsyncMock(side_effect=[_capacity_feedback(), None] if leg == "fresh" else [good])
    reviewer._tool_capable_review = AsyncMock(side_effect=[_capacity_feedback(), None] if leg == "adversarial" else [good])

    result = await reviewer.verify_deliverable("one\ntwo\nthree", "requirements")

    assert result.passed is False
    assert result.review_error
    assert result.skipped_reason is None


@pytest.mark.asyncio
async def test_capacity_feedback_does_not_repeat_other_leg(monkeypatch):
    _patch_capacity_decoder(monkeypatch)
    reviewer = TaskReviewer(router=AsyncMock())
    reviewer._llm_review = AsyncMock(side_effect=[_capacity_feedback(), '{"verdict":"pass"}'])
    reviewer._tool_capable_review = AsyncMock(return_value='{"verdict":"pass"}')

    result = await reviewer.verify_deliverable("one\ntwo\nthree", "requirements")

    assert result.passed is True
    assert reviewer._llm_review.await_count == 2
    assert reviewer._tool_capable_review.await_count == 1


def test_capacity_pre_mortem_response_returns_none(monkeypatch):
    # Same decoder-capacity class as _feedback_verdict: an unreadable
    # pre-mortem response takes the existing proceed-without path (None),
    # it does not escape as an exception. A readable nested response
    # still parses, so a blanket refusal cannot pass this test.
    _patch_capacity_decoder(monkeypatch)
    reviewer = TaskReviewer(router=AsyncMock())
    capacity = '{"confidence":0.5,"extra":"' + _CAPACITY_MARKER + '"}'
    assert reviewer._parse_pre_mortem(capacity) is None


def test_readable_nested_pre_mortem_response_still_parses():
    reviewer = TaskReviewer(router=AsyncMock())
    nested = '{"confidence":1,"extra":' + ("[" * 50) + "0" + ("]" * 50) + "}"
    result = reviewer._parse_pre_mortem(nested)
    assert result is not None and result.confidence == 1


def test_capacity_plan_review_response_passes_through(monkeypatch):
    _patch_capacity_decoder(monkeypatch)
    reviewer = TaskReviewer(router=AsyncMock())
    capacity = '{"passed":false,"extra":"' + _CAPACITY_MARKER + '"}'
    result = reviewer._parse_plan_review(capacity)
    assert result.passed is True


@pytest.mark.asyncio
async def test_capacity_codex_jsonl_line_is_skipped(monkeypatch):
    _patch_capacity_decoder(monkeypatch)
    monkeypatch.setattr("genesis.util.codex_cli.shutil.which", lambda name: "/usr/bin/codex")
    capacity_line = (
        b'{"type":"item.completed","item":{"type":"agent_message",'
        b'"text":"' + _CAPACITY_MARKER.encode() + b'"}}\n'
    )
    payload = capacity_line + _codex_jsonl_output('{"verdict":"pass"}')
    proc = AsyncMock(returncode=0)
    proc.communicate = AsyncMock(return_value=(payload, b""))
    with patch("genesis.autonomy.executor.review.asyncio.create_subprocess_exec", return_value=proc):
        result = await TaskReviewer(router=AsyncMock())._verify_via_codex("deliverable", "requirements")
    assert result == '{"verdict":"pass"}'


@pytest.mark.asyncio
async def test_capacity_codex_jsonl_line_after_message_invalidates_it(monkeypatch):
    # The unreadable record may be the FINAL verdict: an earlier pass must not
    # survive it, or verification would be accepted on a review nobody could read.
    _patch_capacity_decoder(monkeypatch)
    monkeypatch.setattr("genesis.util.codex_cli.shutil.which", lambda name: "/usr/bin/codex")
    capacity_line = (
        b'{"type":"item.completed","item":{"type":"agent_message",'
        b'"text":"' + _CAPACITY_MARKER.encode() + b'"}}\n'
    )
    payload = _codex_jsonl_output('{"verdict":"pass"}') + capacity_line
    proc = AsyncMock(returncode=0)
    proc.communicate = AsyncMock(return_value=(payload, b""))
    with patch("genesis.autonomy.executor.review.asyncio.create_subprocess_exec", return_value=proc):
        result = await TaskReviewer(router=AsyncMock())._verify_via_codex("deliverable", "requirements")
    assert result == ""


@pytest.mark.asyncio
async def test_verify_deliverable_reuses_parsed_verdicts_without_redecoding(monkeypatch):
    # A payload near the decoder's recursion ceiling can parse once on the initial
    # check and raise RecursionError if decoded again at a deeper call frame.
    # verify_deliverable must reuse the parsed verdicts rather than re-decoding.
    import json as _json

    real_loads = _json.loads
    seen_calls = 0

    def fail_on_second_decode(text, *args, **kwargs):
        nonlocal seen_calls
        if "near-capacity-pass" in text:
            seen_calls += 1
            if seen_calls > 1:
                raise RecursionError("simulated deeper stack decode failure")
        return real_loads(text, *args, **kwargs)

    monkeypatch.setattr("genesis.autonomy.executor.review.json.loads", fail_on_second_decode)
    reviewer = TaskReviewer(router=AsyncMock())
    reviewer._llm_review = AsyncMock(
        return_value='{"verdict": "pass", "note": "near-capacity-pass"}'
    )
    reviewer._tool_capable_review = AsyncMock(return_value='{"verdict": "pass"}')

    result = await reviewer.verify_deliverable("one\ntwo\nthree", "requirements")

    assert result.passed is True
    assert result.review_error is None
    assert seen_calls == 1

