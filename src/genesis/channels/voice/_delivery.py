"""Voice delivery helper — channel-agnostic synthesize+deliver pattern."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from genesis.channels.tts_config import TTSConfigLoader, sanitize_for_speech

if TYPE_CHECKING:
    from genesis.channels.base import ChannelAdapter
    from genesis.providers.tts import TTSProvider

logger = logging.getLogger(__name__)


class VoiceDeliveryHelper:
    """Stateless helper: sanitize text, synthesize audio, deliver via adapter.

    Encapsulates the synthesize-then-deliver pattern so any channel adapter
    (or future outreach pipeline) can send voice without Telegram-specific code.
    """

    def __init__(
        self,
        provider: TTSProvider | list[TTSProvider] | tuple[TTSProvider, ...],
        config_loader: TTSConfigLoader | None = None,
    ) -> None:
        self._provider = (
            list(provider) if isinstance(provider, (list, tuple)) else [provider]
        )
        self._config_loader = config_loader

    @property
    def available(self) -> bool:
        return any(p is not None for p in self._provider)

    async def synthesize_and_deliver(
        self,
        adapter: ChannelAdapter,
        channel_id: str,
        text: str,
        *,
        reply_to_message_id: str | None = None,
    ) -> bool:
        """Sanitize, synthesize, deliver voice. Returns True if voice was sent."""
        if not text:
            return False

        try:
            config = self._config_loader.load() if self._config_loader else None
        except Exception:
            logger.warning("TTS config load failed — using defaults", exc_info=True)
            config = None
        sanitized = sanitize_for_speech(
            text, config.sanitization if config else None
        )

        # Step 1: synthesize with fallback across providers. A provider that
        # raises OR returns empty audio is a failed provider: an empty result is
        # as undeliverable as an exception, so the next provider gets a turn.
        audio = None
        last_error: str | None = None
        for provider in self._provider:
            if provider is None:
                continue
            try:
                audio = await provider.synthesize(sanitized)
            except Exception as exc:
                last_error = str(exc)
                logger.error(
                    "TTS synthesis failed with %s, trying next provider",
                    provider.__class__.__name__,
                    exc_info=True,
                )
                continue
            if audio:
                break
            last_error = "empty audio"
            logger.warning(
                "TTS provider %s returned empty audio (%d chars input), trying next provider",
                provider.__class__.__name__,
                len(sanitized),
            )
        if not audio:
            logger.error("TTS synthesis failed across all providers: %s", last_error)
            return False

        # Step 2: deliver (adapter handles channel-specific timeout semantics)
        try:
            await adapter.send_voice(
                channel_id, audio, reply_to_message_id=reply_to_message_id
            )
            logger.info(
                "Voice delivered to %s (%d bytes audio)", channel_id, len(audio)
            )
            return True
        except Exception:
            logger.warning("Voice delivery failed", exc_info=True)
            return False
