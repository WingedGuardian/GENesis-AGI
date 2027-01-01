"""The delegate scrubs before a send to a provider that may keep the text
(spec D24, D25, AM-7; acceptance A14 to A17).

Only litellm's network call is stubbed: the delegate, the scrub and its
detectors are real. Every value here is made up.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from genesis.routing.circuit_breaker import CircuitBreakerRegistry
from genesis.routing.config import load_config
from genesis.routing.cost_tracker import CostTracker
from genesis.routing.degradation import DegradationTracker
from genesis.routing.litellm_delegate import LiteLLMDelegate
from genesis.routing.router import Router
from genesis.routing.types import CallSiteConfig, ProviderConfig, RetryPolicy, RoutingConfig
from genesis.security import egress_scrub as es
from genesis.security import egress_scrub_config

PRIVATE = "mail dana.example@mail.example.org from 10.1.2.3"
_SHIPPED = Path(__file__).resolve().parents[2] / "config" / "model_routing.yaml"


class _Values:
    def _load(self):
        return []

    def redact(self, text, *, partial=False):
        return text


@pytest.fixture(autouse=True)
def _isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("GENESIS_HOME", str(tmp_path))
    monkeypatch.delenv(egress_scrub_config.KILL_SWITCH, raising=False)
    monkeypatch.setattr(egress_scrub_config, "mode", lambda: "enforce")
    monkeypatch.setattr(es, "_values_module", _Values())
    monkeypatch.setattr(es, "_failure", None)
    es._file_cache.clear()


def _provider(name="p", *, provider_type="groq", is_free=True, data_policy=None):
    return ProviderConfig(
        name=name,
        provider_type=provider_type,
        model_id="vendor/model",
        is_free=is_free,
        rpm_limit=None,
        open_duration_s=120,
        data_policy=data_policy,
    )


def _config(*providers):
    return RoutingConfig(
        providers={p.name: p for p in providers},
        call_sites={"site": CallSiteConfig(id="site", chain=[p.name for p in providers])},
        retry_profiles={"default": RetryPolicy(max_retries=0)},
    )


def _response(content):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
        usage=SimpleNamespace(prompt_tokens=10, completion_tokens=5),
    )


def _echo():
    """An acompletion stub that answers with the user text it was sent."""

    async def answer(*, model, messages, **kwargs):
        return _response("You said: " + messages[-1]["content"])

    return AsyncMock(side_effect=answer)


async def _call(cfg, messages=None):
    delegate = LiteLLMDelegate(_config(cfg))
    with patch("genesis.routing.litellm_delegate.litellm") as litellm:
        litellm.acompletion = _echo()
        litellm.completion_cost.return_value = 0.0
        result = await delegate.call(
            cfg.name, cfg.model_id, messages or [{"role": "user", "content": PRIVATE}]
        )
    return result, litellm.acompletion


@pytest.mark.parametrize("policy", ["no_train", "trains", None])
async def test_a_free_hosted_provider_gets_scrubbed_text_and_the_answer_is_restored(policy):
    """A16 (free no_train), D17 (a free provider with no value reads as trains)."""
    result, send = await _call(_provider(data_policy=policy))
    sent = send.await_args.kwargs["messages"][0]["content"]
    assert "dana.example@mail.example.org" not in sent and "10.1.2.3" not in sent
    assert result.success
    assert result.content == "You said: " + PRIVATE


async def test_a_paid_provider_that_trains_is_scrubbed():
    """AM-7."""
    _, send = await _call(
        _provider(provider_type="openrouter", is_free=False, data_policy="trains")
    )
    assert "10.1.2.3" not in send.await_args.kwargs["messages"][0]["content"]


@pytest.mark.parametrize(
    "cfg",
    [
        _provider(provider_type="openrouter", is_free=False),
        _provider(provider_type="openrouter", is_free=False, data_policy="no_train"),
        _provider(provider_type="ollama", data_policy="local"),
    ],
    ids=["paid", "paid-no-train", "local"],
)
async def test_providers_outside_the_rule_get_the_text_unchanged(cfg, monkeypatch):
    """A15 (local), A16 (not free). The scrub is made to raise, so any use of it shows."""
    monkeypatch.setattr(
        es, "scrub_for_egress", lambda m, **_kw: (_ for _ in ()).throw(RuntimeError("used"))
    )
    result, send = await _call(cfg)
    assert send.await_args.kwargs["messages"][0]["content"] == PRIVATE
    assert result.success


async def test_a_scrub_that_raises_sends_nothing(monkeypatch):
    """A15."""
    monkeypatch.setattr(
        es, "scrub_for_egress", lambda m, **_kw: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    result, send = await _call(_provider(data_policy="trains"))
    assert send.await_count == 0
    assert not result.success
    assert result.error.startswith("scrub failed")
    assert result.status_code == 400
    assert result.reached_provider is False
    assert es.failure()["cause"] == "scrub raised RuntimeError"


async def test_a_credential_the_scrub_misses_sends_nothing(monkeypatch):
    """A14: with the credential scrubbers stubbed to miss, the residue check stops the send."""
    from genesis.security import output_scanner, prose_scrub

    monkeypatch.setattr(prose_scrub, "scrub_prose_status", lambda text: (text, "ok"))
    monkeypatch.setattr(output_scanner, "redact_credentials", lambda text: (text, []))
    token = "ghp_" + "a" * 36  # pragma: allowlist secret
    result, send = await _call(
        _provider(data_policy="trains"), [{"role": "user", "content": f"key {token}"}]
    )
    assert send.await_count == 0
    assert result.error == "scrub failed: credential left after scrub"


async def test_text_parts_are_scrubbed_and_image_parts_pass(monkeypatch):
    """A16, list content."""
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
    messages = [{"role": "user", "content": [{"type": "text", "text": PRIVATE}, image]}]
    delegate = LiteLLMDelegate(_config(_provider(data_policy="trains")))
    with patch("genesis.routing.litellm_delegate.litellm") as litellm:
        litellm.acompletion = AsyncMock(return_value=_response("ok"))
        await delegate.call("p", "vendor/model", messages)
    sent = litellm.acompletion.await_args.kwargs["messages"][0]["content"]
    assert "10.1.2.3" not in sent[0]["text"]
    assert sent[1] == image
    assert messages[0]["content"][0]["text"] == PRIVATE  # the caller's copy is untouched


async def test_a_delegate_built_from_the_shipped_config_scrubs_groq():
    """A17: a delegate built directly, as eval/runner.py and routing/standalone.py
    build one, on the shipped config."""
    config = load_config(_SHIPPED, check_api_keys=False)
    assert config.providers["groq-free"].data_policy == "no_train"
    delegate = LiteLLMDelegate(config)
    with patch("genesis.routing.litellm_delegate.litellm") as litellm:
        litellm.acompletion = _echo()
        await delegate.call(
            "groq-free", "openai/gpt-oss-120b", [{"role": "user", "content": PRIVATE}]
        )
    assert "10.1.2.3" not in litellm.acompletion.await_args.kwargs["messages"][0]["content"]


class _Activity:
    def __init__(self):
        self.rows = []

    def record(self, provider, **kwargs):
        self.rows.append((provider, kwargs["success"]))


async def test_router_moves_on_and_records_no_provider_failure_for_an_unsent_call(db, monkeypatch):
    """D25: the next provider answers; the scrubbed-out attempt is not a provider failure."""
    monkeypatch.setattr(
        es,
        "scrub_for_egress",
        lambda m, **_kw: (_ for _ in ()).throw(es.ScrubFailed("credential left after scrub")),
    )
    free = _provider("free", data_policy="trains")
    paid = _provider("paid", provider_type="openrouter", is_free=False)
    config = _config(free, paid)
    breakers = CircuitBreakerRegistry(config.providers)
    router = Router(
        config=config,
        breakers=breakers,
        cost_tracker=CostTracker(db),
        degradation=DegradationTracker(),
        delegate=LiteLLMDelegate(config),
    )
    activity = _Activity()
    router.set_activity_tracker(activity)
    with patch("genesis.routing.litellm_delegate.litellm") as litellm:
        litellm.acompletion = AsyncMock(return_value=_response("ok"))
        litellm.completion_cost.return_value = 0.0
        result = await router.route_call("site", [{"role": "user", "content": PRIVATE}])
    assert result.success and result.provider_used == "paid"
    assert activity.rows == [("llm.paid", True)]
    assert breakers.get("free").consecutive_failures == 0


def _router(db, *providers):
    config = _config(*providers)
    return Router(
        config=config,
        breakers=CircuitBreakerRegistry(config.providers),
        cost_tracker=CostTracker(db),
        degradation=DegradationTracker(),
        delegate=LiteLLMDelegate(config),
    )


async def test_a_call_withheld_by_every_provider_says_so(db, monkeypatch):
    """AM-21: the routing result flags a call every attempted provider refused
    at the scrub; an ordinary failure among them clears the flag."""

    def withhold(messages, **_kw):
        raise es.ScrubFailed("credential left after scrub", withheld=True)

    monkeypatch.setattr(es, "scrub_for_egress", withhold)
    a, b = _provider("a", data_policy="trains"), _provider("b", data_policy="no_train")
    with patch("genesis.routing.litellm_delegate.litellm") as litellm:
        litellm.acompletion = AsyncMock(return_value=_response("ok"))
        result = await _router(db, a, b).route_call("site", [{"role": "user", "content": PRIVATE}])
    assert not result.success and result.scrub_withheld is True
    assert litellm.acompletion.await_count == 0

    # The first attempt fails because the scrub cannot run, the second is
    # withheld: not every attempt was withheld.
    causes = iter([es.ScrubFailed("credential scrubber unavailable"),
                   es.ScrubFailed("credential left after scrub", withheld=True)])

    def first_broken_then_withheld(messages, **_kw):
        raise next(causes)

    monkeypatch.setattr(es, "scrub_for_egress", first_broken_then_withheld)
    with patch("genesis.routing.litellm_delegate.litellm") as litellm:
        litellm.acompletion = AsyncMock(return_value=_response("ok"))
        result = await _router(db, a, b).route_call("site", [{"role": "user", "content": PRIVATE}])
    assert not result.success and result.scrub_withheld is False


async def test_the_count_line_is_written_even_when_the_provider_then_fails(caplog):
    """Architect review SF2, D27: one line per scrubbed call, before the send."""
    import logging

    delegate = LiteLLMDelegate(_config(_provider(data_policy="trains")))
    with (
        caplog.at_level(logging.INFO, logger="genesis.security.egress_scrub"),
        patch("genesis.routing.litellm_delegate.litellm") as litellm,
    ):
        litellm.acompletion = AsyncMock(side_effect=TimeoutError())
        await delegate.call("p", "vendor/model", [{"role": "user", "content": PRIVATE}])
    assert "egress scrub applied for p: EMAIL=1, IP=1" in caplog.text
    assert "dana.example" not in caplog.text


async def test_a_connection_failure_is_still_recorded_as_provider_activity(db):
    """Architect review SF3: only a scrub refusal is kept out of the activity log."""
    from genesis.routing.types import CallResult

    class _Down:
        async def call(self, provider, model_id, messages, **kwargs):
            return CallResult(success=False, error="connection refused", reached_provider=False)

    paid = _provider("paid", provider_type="openrouter", is_free=False)
    config = _config(paid)
    router = Router(
        config=config,
        breakers=CircuitBreakerRegistry(config.providers),
        cost_tracker=CostTracker(db),
        degradation=DegradationTracker(),
        delegate=_Down(),
    )
    activity = _Activity()
    router.set_activity_tracker(activity)
    await router.route_call("site", [{"role": "user", "content": "x"}])
    assert activity.rows == [("llm.paid", False)]


async def test_after_a_withheld_result_the_other_scrubbed_providers_are_skipped(db, monkeypatch):
    """Architect review SF4: the same text would be withheld again; a provider
    the scrub does not cover is still tried."""
    calls = []

    def withhold(messages, **_kw):
        calls.append(1)
        raise es.ScrubFailed("credential left after scrub", withheld=True)

    monkeypatch.setattr(es, "scrub_for_egress", withhold)
    a, b = _provider("a", data_policy="trains"), _provider("b", data_policy="no_train")
    paid = _provider("paid", provider_type="openrouter", is_free=False)
    with patch("genesis.routing.litellm_delegate.litellm") as litellm:
        litellm.acompletion = AsyncMock(return_value=_response("ok"))
        litellm.completion_cost.return_value = 0.0
        result = await _router(db, a, b, paid).route_call("site", [{"role": "user", "content": PRIVATE}])
    assert len(calls) == 1
    assert result.success and result.provider_used == "paid"



async def test_a_skipped_provider_outside_the_scrub_keeps_the_call_withheld(db, monkeypatch):
    """#6303 round 2 (Codex 5113890555), owner 2026-12-31 "Keep AM-24 as
    written": a call is withheld when every ATTEMPTED provider withheld it; a
    paid fallback skipped for an open breaker or a missing key is not attempted."""
    import dataclasses

    from genesis.routing.types import ErrorCategory

    def withhold(messages, **_kw):
        raise es.ScrubFailed("credential left after scrub", withheld=True)

    monkeypatch.setattr(es, "scrub_for_egress", withhold)
    a = _provider("a", data_policy="trains")
    paid = _provider("paid", provider_type="openrouter", is_free=False)
    for skip in ("no key", "breaker open"):
        tail = dataclasses.replace(paid, has_api_key=False) if skip == "no key" else paid
        router = _router(db, a, tail)
        if skip == "breaker open":
            for _ in range(10):
                router.breakers.get("paid").record_failure(ErrorCategory.PERMANENT)
            assert not router.breakers.get("paid").is_available()
        with patch("genesis.routing.litellm_delegate.litellm") as litellm:
            litellm.acompletion = AsyncMock(return_value=_response("ok"))
            result = await router.route_call("site", [{"role": "user", "content": PRIVATE}])
        assert not result.success and result.scrub_withheld is True, skip
        assert litellm.acompletion.await_count == 0


class _Bus:
    def __init__(self):
        self.events = []

    async def emit(self, subsystem, severity, event, message, **details):
        self.events.append((severity, event))


async def test_a_fully_withheld_call_is_not_a_job_failure(db, monkeypatch):
    """Confirming review SF-4, owner ruling 2026-12-31: a WARNING, and no failed run."""
    from genesis.observability.types import Severity

    def withhold(messages, **_kw):
        raise es.ScrubFailed("credential left after scrub", withheld=True)

    monkeypatch.setattr(es, "scrub_for_egress", withhold)
    config = _config(_provider("a", data_policy="trains"))
    bus = _Bus()
    router = Router(
        config=config,
        breakers=CircuitBreakerRegistry(config.providers),
        cost_tracker=CostTracker(db),
        degradation=DegradationTracker(),
        delegate=LiteLLMDelegate(config),
        event_bus=bus,
    )
    with patch("genesis.routing.litellm_delegate.litellm"):
        result = await router.route_call("site", [{"role": "user", "content": PRIVATE}])
    assert result.scrub_withheld is True
    assert (Severity.WARNING, "scrub_withheld") in bus.events
    assert not any(event == "all_exhausted" for _, event in bus.events)
    async with db.execute("SELECT count(*) FROM call_site_last_run WHERE call_site_id = 'site'") as cur:
        assert (await cur.fetchone())[0] == 0


async def test_a_scrub_module_that_will_not_load_sends_nothing(monkeypatch):
    """Review 5 (D25): an import failure is a scrub that cannot run, not a crash."""
    import builtins

    real_import = builtins.__import__

    def failing(name, *args, **kwargs):
        if name == "genesis.security.egress_scrub":
            raise ImportError("broken deploy")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", failing)
    result, send = await _call(_provider(data_policy="trains"))
    assert send.await_count == 0
    assert result.error == "scrub failed: scrub module did not load (ImportError)"
    assert result.scrub_refused is True and result.reached_provider is False


async def test_a_fully_withheld_call_is_not_dead_lettered(db, monkeypatch):
    """Review 5 (AM-24): the same text would be withheld again; no dead letter."""
    from genesis.routing.dead_letter import DeadLetterQueue

    def withhold(messages, **_kw):
        raise es.ScrubFailed("credential left after scrub", withheld=True)

    monkeypatch.setattr(es, "scrub_for_egress", withhold)
    config = _config(_provider("a", data_policy="trains"))
    queue = DeadLetterQueue(db)
    router = Router(
        config=config,
        breakers=CircuitBreakerRegistry(config.providers),
        cost_tracker=CostTracker(db),
        degradation=DegradationTracker(),
        delegate=LiteLLMDelegate(config),
        dead_letter=queue,
    )
    with patch("genesis.routing.litellm_delegate.litellm"):
        result = await router.route_call("site", [{"role": "user", "content": PRIVATE}])
    assert result.scrub_withheld is True and result.dead_lettered is False
    assert await queue.get_pending_count() == 0

