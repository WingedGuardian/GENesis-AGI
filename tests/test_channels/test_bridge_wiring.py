"""Tests for bridge config loading."""

import pytest

from genesis.channels.bridge import _load_bridge_config


@pytest.fixture
def secrets_file(tmp_path, monkeypatch):
    """Create a temp secrets.env and point the loader at it."""
    path = tmp_path / "secrets.env"
    monkeypatch.setattr("genesis.channels.bridge.secrets_path", lambda: path)
    return path


def test_load_bridge_config_parses_values(secrets_file):
    secrets_file.write_text(
        "TELEGRAM_BOT_TOKEN=abc123\n"
        "TELEGRAM_ALLOWED_USERS=111,222\n"
        "WHISPER_MODEL=whisper-tiny\n"
        "DAY_BOUNDARY_HOUR=5\n"
        "API_KEY_GROQ=some-key\n"
    )
    config = _load_bridge_config()
    assert config["token"] == "abc123"
    assert config["allowed_users"] == {111, 222}
    assert config["whisper_model"] == "whisper-tiny"
    assert config["day_boundary_hour"] == 5


def test_load_bridge_config_defaults(secrets_file):
    secrets_file.write_text("TELEGRAM_BOT_TOKEN=tok\nTELEGRAM_ALLOWED_USERS=123\n")
    config = _load_bridge_config()
    assert config["token"] == "tok"
    assert config["allowed_users"] == {123}
    assert config["whisper_model"] == "whisper-large-v3"
    assert config["day_boundary_hour"] == 0


def test_load_bridge_config_empty_users_returns_none(secrets_file):
    """Token set but no allowed users → None (refuses to start)."""
    secrets_file.write_text("TELEGRAM_BOT_TOKEN=tok\n")
    assert _load_bridge_config() is None


def test_load_bridge_config_invalid_uids_returns_none(secrets_file):
    """Token set but allowed_users contains non-numeric values → None."""
    secrets_file.write_text("TELEGRAM_BOT_TOKEN=tok\nTELEGRAM_ALLOWED_USERS=123456:ABC-token\n")
    assert _load_bridge_config() is None


def test_invalid_uid_is_not_logged_verbatim(caplog):
    """A non-numeric TELEGRAM_ALLOWED_USERS entry (e.g. a bot token mis-pasted
    into the field) must NOT be echoed to logs — only its position (CodeQL
    py/clear-text-logging-sensitive-data, alert #160)."""
    import logging

    from genesis.channels.bridge_config import build_bridge_config

    sensitive = "123456:AA_secret_bot_token_value"
    with caplog.at_level(logging.WARNING):
        result = build_bridge_config(
            {"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_ALLOWED_USERS": sensitive},
            log=logging.getLogger("test.bridge_config"),
        )
    assert result is None  # no valid numeric users
    # The raw (possibly-secret) entry must never appear in log output.
    assert sensitive not in caplog.text
    assert "secret_bot_token" not in caplog.text
    # A position-based diagnostic is still emitted.
    assert any("not a numeric user ID" in r.getMessage() for r in caplog.records)


def test_load_bridge_config_missing_token_returns_none(secrets_file):
    """Missing token → None (headless mode), not SystemExit."""
    secrets_file.write_text("SOME_KEY=value\n")
    assert _load_bridge_config() is None


def test_load_bridge_config_placeholder_token_returns_none(secrets_file):
    """Placeholder token → None (headless mode), not SystemExit."""
    secrets_file.write_text("TELEGRAM_BOT_TOKEN=PLACEHOLDER\n")
    assert _load_bridge_config() is None


def test_load_bridge_config_missing_file(monkeypatch):
    monkeypatch.setattr(
        "genesis.channels.bridge.secrets_path",
        lambda: "/nonexistent/secrets.env",
    )
    with pytest.raises(SystemExit):
        _load_bridge_config()


class _Started(Exception):
    """Stops adapter.start() once it has built its handlers."""


@pytest.mark.parametrize("ordered, owner", [((5, 6), 5), ((), None)])
async def test_the_adapter_hands_the_first_allowlist_id_to_the_handlers(
    monkeypatch, ordered, owner
):
    """Learned-rules capture reads only the OWNER's messages: the first id as
    written, the same rule as payment approval; no valid first id, no owner."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from genesis.channels import bridge
    from genesis.channels.telegram import adapter_v2
    from genesis.channels.telegram._handler_context import HandlerContext

    seen = []

    def capture_ctx(*args, **kwargs):
        handlers = adapter_v2.make_handlers_v2.__wrapped__(*args, **kwargs)
        cells = handlers["text"].__closure__ or ()
        seen.extend(c.cell_contents for c in cells if isinstance(c.cell_contents, HandlerContext))
        raise _Started

    capture_ctx.__wrapped__ = adapter_v2.make_handlers_v2
    monkeypatch.setattr(adapter_v2, "make_handlers_v2", capture_ctx)
    config = {
        "token": "tok",
        "allowed_users": {5, 6},
        "allowed_users_ordered": ordered,
        "whisper_model": "base",
    }
    runtime = SimpleNamespace(
        autonomous_cli_approval_gate=object(),
        engagement_tracker=None,
        _ego_proposal_workflow=None,
    )
    adapter = bridge.create_telegram_adapter(
        config=config, conversation_loop=MagicMock(_db=None), runtime=runtime
    )
    with pytest.raises(_Started):
        await adapter.start()
    (ctx,) = seen
    assert ctx.owner_id == owner


class _FakeTTSProvider:
    def __init__(self, name):
        self.name = name


class _FakeRegistry:
    def __init__(self, providers):
        self._providers = providers
        self.categories = []

    def list_by_category(self, category):
        self.categories.append(category)
        return list(self._providers)


class _FakeTTSConfigLoader:
    def __init__(self, provider):
        self._provider = provider

    def load(self):
        from types import SimpleNamespace

        return SimpleNamespace(provider=self._provider)


@pytest.mark.parametrize(
    "configured,expected_first",
    [
        ("cartesia", "cartesia_tts"),
        ("elevenlabs_tts", "elevenlabs_tts"),
        ("fish_audio", "fish_audio_tts"),
    ],
)
def test_resolve_ordered_tts_providers_puts_configured_provider_first(
    configured, expected_first
):
    """Issue #4056: the config/tts.yaml provider wins over registration order,
    and the remaining registered providers follow as fallback."""
    from genesis.channels.bridge import resolve_ordered_tts_providers
    from genesis.providers.types import ProviderCategory

    registered = [
        _FakeTTSProvider("fish_audio_tts"),
        _FakeTTSProvider("cartesia_tts"),
        _FakeTTSProvider("elevenlabs_tts"),
    ]
    registry = _FakeRegistry(registered)
    loader = _FakeTTSConfigLoader(configured)

    ordered, used_loader = resolve_ordered_tts_providers(registry, config_loader=loader)

    assert used_loader is loader
    assert registry.categories == [ProviderCategory.TTS]
    assert [p.name for p in ordered][0] == expected_first
    # Every other registered provider stays, in registration order, as fallback.
    assert {p.name for p in ordered} == {p.name for p in registered}
    assert [p.name for p in ordered][1:] == [
        p.name for p in registered if p.name != expected_first
    ]


def test_resolve_ordered_tts_providers_disabled_returns_no_providers():
    from genesis.channels.bridge import resolve_ordered_tts_providers

    registry = _FakeRegistry([_FakeTTSProvider("elevenlabs_tts")])

    ordered, loader = resolve_ordered_tts_providers(
        registry, enabled=False, config_loader=_FakeTTSConfigLoader("elevenlabs")
    )

    assert ordered is None
    assert loader is None
    assert registry.categories == []


def test_resolve_ordered_tts_providers_no_registry_returns_nothing():
    from genesis.channels.bridge import resolve_ordered_tts_providers

    ordered, loader = resolve_ordered_tts_providers(None)

    assert ordered is None
    assert loader is None


def test_resolve_ordered_tts_providers_isolates_config_load_errors(caplog):
    """A parse or validation error in tts.yaml must not prevent Telegram
    startup: log a warning locally and retain registration-order selection."""
    import logging

    from genesis.channels.bridge import resolve_ordered_tts_providers

    class _BrokenLoader:
        def load(self):
            raise ValueError("invalid sanitization.max_chars: bad")

    registered = [
        _FakeTTSProvider("fish_audio_tts"),
        _FakeTTSProvider("elevenlabs_tts"),
    ]
    registry = _FakeRegistry(registered)
    loader = _BrokenLoader()
    test_log = logging.getLogger("test.bridge.tts_error")

    with caplog.at_level(logging.WARNING, logger="test.bridge.tts_error"):
        ordered, used_loader = resolve_ordered_tts_providers(
            registry, config_loader=loader, log=test_log
        )

    assert used_loader is loader
    assert [p.name for p in ordered] == ["fish_audio_tts", "elevenlabs_tts"]
    assert any("Failed to load TTS config" in r.getMessage() for r in caplog.records)

    empty_registry = _FakeRegistry([])
    ordered_empty, used_loader_empty = resolve_ordered_tts_providers(
        empty_registry, config_loader=loader, log=test_log
    )
    assert ordered_empty is None
    assert used_loader_empty is loader
