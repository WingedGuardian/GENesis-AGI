"""Tests for genesis.channels.tts_config — config loading, caching, sanitization."""


import yaml

from genesis.channels.tts_config import (
    ElevenLabsSettings,
    SanitizationSettings,
    TTSConfig,
    TTSConfigLoader,
    sanitize_for_speech,
)

# ── Config loading ──────────────────────────────────────────────────────


class TestTTSConfigLoader:
    def test_load_defaults_when_no_file(self, tmp_path):
        loader = TTSConfigLoader(path=tmp_path / "nonexistent.yaml")
        config = loader.load()
        assert isinstance(config, TTSConfig)
        assert config.provider == "elevenlabs"
        assert config.elevenlabs.stability == 0.85

    def test_load_from_yaml(self, tmp_path):
        cfg = tmp_path / "tts.yaml"
        cfg.write_text(yaml.dump({
            "provider": "fish_audio",
            "elevenlabs": {"stability": 0.5, "speed": 0.9},
            "sanitization": {"max_chars": 500},
        }))
        loader = TTSConfigLoader(path=cfg)
        config = loader.load()
        assert config.provider == "fish_audio"
        assert config.elevenlabs.stability == 0.5
        assert config.elevenlabs.speed == 0.9
        assert config.sanitization.max_chars == 500

    def test_mtime_caching(self, tmp_path):
        cfg = tmp_path / "tts.yaml"
        cfg.write_text(yaml.dump({"provider": "elevenlabs"}))
        loader = TTSConfigLoader(path=cfg)

        c1 = loader.load()
        c2 = loader.load()
        assert c1 is c2  # Same object — no re-parse

    def test_mtime_invalidation(self, tmp_path):
        import os
        import time

        cfg = tmp_path / "tts.yaml"
        cfg.write_text(yaml.dump({"elevenlabs": {"stability": 0.5}}))
        loader = TTSConfigLoader(path=cfg)
        c1 = loader.load()
        assert c1.elevenlabs.stability == 0.5

        # Ensure mtime changes (some filesystems have 1s granularity)
        time.sleep(0.05)
        cfg.write_text(yaml.dump({"elevenlabs": {"stability": 0.9}}))
        # Force mtime difference
        os.utime(cfg, (cfg.stat().st_mtime + 1, cfg.stat().st_mtime + 1))

        c2 = loader.load()
        assert c2.elevenlabs.stability == 0.9
        assert c1 is not c2

    def test_invalidate_forces_reload(self, tmp_path):
        cfg = tmp_path / "tts.yaml"
        cfg.write_text(yaml.dump({"provider": "elevenlabs"}))
        loader = TTSConfigLoader(path=cfg)
        c1 = loader.load()
        loader.invalidate()
        c2 = loader.load()
        assert c1 is not c2

    def test_env_var_fallback_for_voice_id(self, tmp_path, monkeypatch):
        cfg = tmp_path / "tts.yaml"
        cfg.write_text(yaml.dump({"elevenlabs": {"voice_id": ""}}))
        monkeypatch.setenv("TTS_VOICE_ID_ELEVENLABS", "env-voice-123")
        loader = TTSConfigLoader(path=cfg)
        config = loader.load()
        assert config.elevenlabs.voice_id == "env-voice-123"

    def test_yaml_voice_id_overrides_env(self, tmp_path, monkeypatch):
        cfg = tmp_path / "tts.yaml"
        cfg.write_text(yaml.dump({"elevenlabs": {"voice_id": "yaml-voice"}}))
        monkeypatch.setenv("TTS_VOICE_ID_ELEVENLABS", "env-voice")
        loader = TTSConfigLoader(path=cfg)
        config = loader.load()
        assert config.elevenlabs.voice_id == "yaml-voice"

    def test_env_only_no_file(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TTS_ELEVENLABS_STABILITY", "0.6")
        monkeypatch.setenv("TTS_ELEVENLABS_SPEED", "1.2")
        loader = TTSConfigLoader(path=tmp_path / "nope.yaml")
        config = loader.load()
        assert config.elevenlabs.stability == 0.6
        assert config.elevenlabs.speed == 1.2

    def test_voice_gate_default(self, tmp_path):
        cfg = tmp_path / "tts.yaml"
        cfg.write_text(yaml.dump({}))
        loader = TTSConfigLoader(path=cfg)
        config = loader.load()
        assert config.voice_gate_background is True

    def test_voice_gate_disabled(self, tmp_path):
        cfg = tmp_path / "tts.yaml"
        cfg.write_text(yaml.dump({"voice_gate": {"block_background_sessions": False}}))
        loader = TTSConfigLoader(path=cfg)
        config = loader.load()
        assert config.voice_gate_background is False


# ── Sanitization ────────────────────────────────────────────────────────


class TestSanitizeForSpeech:
    def test_strip_bold(self):
        assert sanitize_for_speech("**hello**") == "hello"

    def test_strip_italic(self):
        assert sanitize_for_speech("*hello*") == "hello"

    def test_strip_inline_code(self):
        assert sanitize_for_speech("`print()`") == "print()"

    def test_strip_code_block(self):
        text = "before\n```python\ncode\n```\nafter"
        result = sanitize_for_speech(text)
        assert "code" not in result
        assert "before" in result
        assert "after" in result

    def test_strip_link(self):
        assert sanitize_for_speech("[click here](https://example.com)") == "click here"

    def test_strip_link_whose_url_has_parentheses(self):
        assert sanitize_for_speech("[Foo](https://example.org/wiki/Foo_(bar))") == "Foo"

    def test_markdown_patterns_take_linear_time(self):
        # Each input was quadratic in a markdown pattern (the link pattern, and
        # the list markers' newline-crossing indent): seconds at this size.
        import time

        for text in ("[a](" * 50_000, "\n" * 200_000):
            start = time.perf_counter()
            sanitize_for_speech(text, SanitizationSettings(max_chars=10))
            assert time.perf_counter() - start < 2.0

    def test_strip_heading(self):
        result = sanitize_for_speech("## Hello World")
        assert result == "Hello World"

    def test_symbols_rendered_as_spoken_words_not_deleted(self):
        result = sanitize_for_speech("hello <script> $PATH {bad}")
        # The symbol characters are gone (rendered), their meaning is not.
        assert "<" not in result
        assert ">" not in result
        assert "$" not in result
        assert "{" not in result
        assert "less than" in result
        assert "greater than" in result
        assert "dollars" in result
        assert "open brace" in result
        assert "close brace" in result
        assert "bad" in result

    def test_dollar_amount_survives_with_meaning(self):
        assert sanitize_for_speech("$3.15") == "3.15 dollars"
        assert sanitize_for_speech("It cost $3.15 total.") == "It cost 3.15 dollars total."

    def test_dollar_amount_sentence_comma_not_swallowed(self):
        # A comma after an integer amount is sentence punctuation, not a
        # thousands separator: it must stay after "dollars".
        assert sanitize_for_speech("price $5, tax $1") == "price 5 dollars, tax 1 dollars"
        assert sanitize_for_speech("Total: $1,234.56") == "Total: 1,234.56 dollars"

    def test_adjacent_dollar_amounts_do_not_fuse(self):
        assert sanitize_for_speech("$5$6") == "5 dollars 6 dollars"

    def test_dollar_amount_magnitude_stays_with_amount(self):
        # "dollars" goes after the magnitude, never between number and scale.
        assert sanitize_for_speech("$100k") == "100k dollars"
        assert sanitize_for_speech("$2.5M") == "2.5M dollars"
        assert sanitize_for_speech("$5 million") == "5 million dollars"
        assert sanitize_for_speech("raised $2.5M total") == "raised 2.5M dollars total"

    def test_unary_sign_survives_double_sanitization(self):
        # The proactive path sanitizes before the adapter sanitizes again;
        # the rendered sign must not become a list marker on the second pass.
        once = sanitize_for_speech("-[1, 2]")
        assert once == "minus open bracket 1, 2 close bracket"
        assert sanitize_for_speech(once) == once
        assert sanitize_for_speech("+[1]") == "plus open bracket 1 close bracket"
        # A real markdown list item is still stripped.
        assert sanitize_for_speech("- [1, 2]") == "open bracket 1, 2 close bracket"

    def test_signed_compound_operator_survives_double_sanitization(self):
        # "-<=5": the compound rendering must speak the attached sign with
        # the operator, or the first pass ("- less than or equal to 5")
        # reads as a markdown list item on the adapter's second pass and
        # the sign is deleted.
        once = sanitize_for_speech("-<=5")
        assert once == "minus less than or equal to 5"
        assert sanitize_for_speech(once) == once
        assert sanitize_for_speech("+>=5") == "plus greater than or equal to 5"
        # Arrow handling and ordinary list stripping are unchanged.
        assert sanitize_for_speech("a->b") == "a to b"
        assert sanitize_for_speech("- item") == "item"

    def test_currency_prefixed_amounts_are_not_announced_as_dollars(self):
        # A prefix before "$" names the currency: R$ is Brazilian reals,
        # never "R100 dollars" / "R dollars 100".
        assert sanitize_for_speech("Price R$100") == "Price 100 reais"
        assert sanitize_for_speech("R$ 100") == "100 reais"
        assert sanitize_for_speech("R$1") == "1 real"
        assert sanitize_for_speech("It cost R$3.15 total.") == "It cost 3.15 reais total."
        assert sanitize_for_speech("US$5") == "5 US dollars"
        assert sanitize_for_speech("CA$21.50") == "21.50 Canadian dollars"
        # An unsupported prefix is named as a sign, not misassigned.
        assert sanitize_for_speech("Z$100") == "Z dollar sign 100"
        # Bare amounts keep the existing dollars rendering.
        assert sanitize_for_speech("$3.15") == "3.15 dollars"

    def test_symbols_rendered_when_strip_markdown_disabled(self):
        # strip_markdown=False preserves markdown only; symbols are still
        # rendered as spoken words (VoiceDeliveryHelper reaches synthesis
        # with this setting).
        settings = SanitizationSettings(strip_markdown=False, max_chars=5000)
        assert sanitize_for_speech("$3.15 <5s a|b", settings) == (
            "3.15 dollars less than 5s a or b"
        )
        assert sanitize_for_speech("**bold** $5", settings) == "**bold** 5 dollars"
        once = sanitize_for_speech("$3.15 <5s a|b", settings)
        assert sanitize_for_speech(once, settings) == once

    def test_less_than_survives_with_meaning(self):
        assert sanitize_for_speech("<5s") == "less than 5s"
        assert sanitize_for_speech("latency <5s") == "latency less than 5s"

    def test_pipe_survives_with_meaning(self):
        assert sanitize_for_speech("a|b") == "a or b"

    def test_greater_than_and_compound_operators(self):
        assert sanitize_for_speech("a > b") == "a greater than b"
        assert sanitize_for_speech("<=5") == "less than or equal to 5"
        assert sanitize_for_speech(">=5") == "greater than or equal to 5"

    def test_truncation_is_marked(self):
        settings = SanitizationSettings(max_chars=50)
        result = sanitize_for_speech("word " * 40, settings)
        assert len(result) <= 50
        assert result.endswith("truncated")
        assert "..." in result

    def test_truncation_marker_is_idempotent(self):
        # Synthesis paths sanitize twice (delivery helper, then provider);
        # a marked cut must not be re-marked or grown on the second pass.
        settings = SanitizationSettings(max_chars=50)
        once = sanitize_for_speech("word " * 40, settings)
        assert sanitize_for_speech(once, settings) == once

    def test_truncation(self):
        settings = SanitizationSettings(max_chars=10)
        result = sanitize_for_speech("a" * 100, settings)
        assert len(result) == 10

    def test_nonpositive_max_chars_means_no_limit(self):
        # 0 is the "disable truncation" sentinel; a negative budget must
        # not slice from the end of the text (either strip mode).
        text = "hello world and more text here"
        assert sanitize_for_speech(text, SanitizationSettings(max_chars=-5)) == text
        assert sanitize_for_speech(
            text, SanitizationSettings(strip_markdown=False, max_chars=-1)
        ) == text

    def test_no_strip_when_disabled(self):
        settings = SanitizationSettings(strip_markdown=False, max_chars=5000)
        result = sanitize_for_speech("**bold**", settings)
        assert result == "**bold**"

    def test_truncation_still_works_when_strip_disabled(self):
        settings = SanitizationSettings(strip_markdown=False, max_chars=5)
        result = sanitize_for_speech("**bold**", settings)
        assert len(result) == 5

    def test_blockquote_stripped(self):
        result = sanitize_for_speech("> quoted text")
        assert result == "quoted text"

    def test_hr_stripped(self):
        result = sanitize_for_speech("before\n---\nafter")
        assert "---" not in result

    def test_list_markers_stripped(self):
        result = sanitize_for_speech("- item one\n- item two")
        assert "- " not in result
        assert "item one" in result

    def test_numbered_list_stripped(self):
        result = sanitize_for_speech("1. first\n2. second")
        assert "1." not in result
        assert "first" in result

    def test_whitespace_collapsed(self):
        result = sanitize_for_speech("a\n\n\n\n\nb")
        assert "\n\n\n" not in result


# ── Dataclass defaults ──────────────────────────────────────────────────


class TestDataclassDefaults:
    def test_elevenlabs_defaults(self):
        el = ElevenLabsSettings()
        assert el.stability == 0.85
        assert el.similarity_boost == 0.7
        assert el.style == 0.3
        assert el.speed == 1.1
        assert el.model == "eleven_flash_v2_5"

    def test_tts_config_defaults(self):
        config = TTSConfig()
        assert config.provider == "elevenlabs"
        assert config.voice_gate_background is True
        assert config.sanitization.strip_markdown is True
        assert config.sanitization.max_chars == 2000
