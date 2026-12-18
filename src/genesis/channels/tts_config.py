"""TTS configuration — YAML-based with mtime caching for hot-reload.

Config file is re-read only when its mtime changes, so edits take effect
on the next synthesis call without restarting the bridge.

Resolution order (3-tier): caller kwargs → config file → env vars → dataclass defaults.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from genesis.content.formatter import MD_LINK_URL

logger = logging.getLogger(__name__)

_DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent.parent.parent / "config" / "tts.yaml"


# ── Dataclasses ──────────────────────────────────────────────────────────


@dataclass
class ElevenLabsSettings:
    voice_id: str = ""
    model: str = "eleven_flash_v2_5"
    stability: float = 0.85
    similarity_boost: float = 0.7
    style: float = 0.3
    speed: float = 1.1
    use_speaker_boost: bool = True


@dataclass
class FishAudioSettings:
    voice_id: str = ""


@dataclass
class CartesiaSettings:
    voice_id: str = ""


@dataclass
class SanitizationSettings:
    strip_markdown: bool = True
    max_chars: int = 2000


@dataclass
class TTSConfig:
    provider: str = "elevenlabs"
    elevenlabs: ElevenLabsSettings = field(default_factory=ElevenLabsSettings)
    fish_audio: FishAudioSettings = field(default_factory=FishAudioSettings)
    cartesia: CartesiaSettings = field(default_factory=CartesiaSettings)
    sanitization: SanitizationSettings = field(default_factory=SanitizationSettings)
    voice_gate_background: bool = True


# ── Config loader with mtime cache ──────────────────────────────────────


class TTSConfigLoader:
    """Loads TTS config from YAML, re-reading only when the file changes."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path or _DEFAULT_CONFIG_PATH
        self._cached: TTSConfig | None = None
        self._cached_mtime: float = 0.0

    @property
    def path(self) -> Path:
        return self._path

    def load(self) -> TTSConfig:
        """Return current config, re-parsing from disk only if mtime changed."""
        if not self._path.exists():
            if self._cached is None:
                self._cached = _config_from_env()
                logger.info("TTS config file not found at %s, using env/defaults", self._path)
            return self._cached

        try:
            from genesis._config_overlay import local_overlay_mtime

            mtime = self._path.stat().st_mtime + local_overlay_mtime(self._path)
        except OSError:
            if self._cached is None:
                self._cached = _config_from_env()
            return self._cached

        if mtime != self._cached_mtime or self._cached is None:
            self._cached = _load_from_yaml(self._path)
            self._cached_mtime = mtime
            logger.debug("TTS config reloaded from %s (mtime=%.2f)", self._path, mtime)

        return self._cached

    def invalidate(self) -> None:
        """Force re-read on next load()."""
        self._cached = None
        self._cached_mtime = 0.0


# ── Parsing helpers ─────────────────────────────────────────────────────


def _load_from_yaml(path: Path) -> TTSConfig:
    """Parse YAML into TTSConfig, falling back to env vars for empty fields."""
    from genesis._config_overlay import merge_local_overlay

    with open(path) as f:
        raw = yaml.safe_load(f) or {}
    raw = merge_local_overlay(raw, path)

    el_raw = raw.get("elevenlabs", {}) or {}
    fish_raw = raw.get("fish_audio", {}) or {}
    cart_raw = raw.get("cartesia", {}) or {}
    san_raw = raw.get("sanitization", {}) or {}
    vg_raw = raw.get("voice_gate", {}) or {}

    el = ElevenLabsSettings(
        voice_id=el_raw.get("voice_id") or os.environ.get("TTS_VOICE_ID_ELEVENLABS", ""),
        model=el_raw.get("model") or os.environ.get("TTS_ELEVENLABS_MODEL", "eleven_flash_v2_5"),
        stability=float(el_raw["stability"]) if "stability" in el_raw else _env_float("TTS_ELEVENLABS_STABILITY", 0.85),
        similarity_boost=float(el_raw["similarity_boost"]) if "similarity_boost" in el_raw else _env_float("TTS_ELEVENLABS_SIMILARITY", 0.7),
        style=float(el_raw["style"]) if "style" in el_raw else _env_float("TTS_ELEVENLABS_STYLE", 0.3),
        speed=float(el_raw["speed"]) if "speed" in el_raw else _env_float("TTS_ELEVENLABS_SPEED", 1.1),
        use_speaker_boost=el_raw.get("use_speaker_boost", True),
    )

    fish = FishAudioSettings(
        voice_id=fish_raw.get("voice_id") or os.environ.get("TTS_VOICE_ID_FISH", ""),
    )

    cart = CartesiaSettings(
        voice_id=cart_raw.get("voice_id") or os.environ.get("TTS_VOICE_ID_CARTESIA", ""),
    )

    san = SanitizationSettings(
        strip_markdown=san_raw.get("strip_markdown", True),
        max_chars=int(san_raw.get("max_chars", 2000)),
    )

    cfg = TTSConfig(
        provider=raw.get("provider", "elevenlabs"),
        elevenlabs=el,
        fish_audio=fish,
        cartesia=cart,
        sanitization=san,
        voice_gate_background=vg_raw.get("block_background_sessions", True),
    )
    # Warn about empty voice ID for the active provider
    active_voice_id = {
        "elevenlabs": el.voice_id, "fish_audio": fish.voice_id, "cartesia": cart.voice_id,
    }.get(cfg.provider, "")
    if not active_voice_id:
        logger.warning("TTS provider %s has no voice_id configured", cfg.provider)
    return cfg


def _config_from_env() -> TTSConfig:
    """Build config purely from env vars (backward compat when no YAML file)."""
    return TTSConfig(
        elevenlabs=ElevenLabsSettings(
            voice_id=os.environ.get("TTS_VOICE_ID_ELEVENLABS", ""),
            model=os.environ.get("TTS_ELEVENLABS_MODEL", "eleven_flash_v2_5"),
            stability=_env_float("TTS_ELEVENLABS_STABILITY", 0.85),
            similarity_boost=_env_float("TTS_ELEVENLABS_SIMILARITY", 0.7),
            style=_env_float("TTS_ELEVENLABS_STYLE", 0.3),
            speed=_env_float("TTS_ELEVENLABS_SPEED", 1.1),
        ),
        fish_audio=FishAudioSettings(
            voice_id=os.environ.get("TTS_VOICE_ID_FISH", ""),
        ),
        cartesia=CartesiaSettings(
            voice_id=os.environ.get("TTS_VOICE_ID_CARTESIA", ""),
        ),
    )


def _env_float(var: str, default: float) -> float:
    raw = os.environ.get(var)
    if raw is not None:
        try:
            return float(raw)
        except ValueError:
            pass
    return default


# ── Sanitization ────────────────────────────────────────────────────────

# Markdown patterns to strip before sending text to TTS
_MD_BOLD = re.compile(r"\*\*(.+?)\*\*")
_MD_ITALIC = re.compile(r"\*(.+?)\*")
_MD_CODE_BLOCK = re.compile(r"```[\s\S]*?```")
_MD_INLINE_CODE = re.compile(r"`(.+?)`")
_MD_LINK = re.compile(r"\[([^\[\]]+)\]" + MD_LINK_URL)  # linear; see the formatter
_MD_HEADING = re.compile(r"^#{1,6}\s+", re.MULTILINE)
_MD_BLOCKQUOTE = re.compile(r"^>\s+", re.MULTILINE)
_MD_HR = re.compile(r"^[-*_]{3,}\s*$", re.MULTILINE)
# [ \t]*, not \s*: a newline-crossing indent rescans every following blank line
# from each line start, quadratic on a long run of newlines.
_MD_LIST_MARKER = re.compile(r"^[ \t]*[-*+]\s+", re.MULTILINE)
_MD_NUMBERED_LIST = re.compile(r"^[ \t]*\d+\.\s+", re.MULTILINE)
# Meaning-bearing symbols are rendered as their spoken words, never deleted:
# synthesis is a JSON POST over httpx (channels/tts.py), so there is no shell
# or template layer for these characters to inject into. Deleting them made
# "$3.15" reach the listener as a bare "3.15" and "<5s" as "5s".
_SPEAKABLE_SYMBOLS = {
    "<": "less than",
    ">": "greater than",
    "{": "open brace",
    "}": "close brace",
    "[": "open bracket",
    "]": "close bracket",
    "|": "or",
    "\\": "backslash",
    ";": "semicolon",
    "$": "dollars",
}
_SPEAKABLE_SYMBOL_RE = re.compile(r"[<>{}\[\]|\\;$]")
# A sign glued to a rendered symbol ("-[1, 2]") would otherwise come out as
# "- open bracket ..." and a second sanitize pass (the proactive path
# sanitizes before the adapter does) would read "- " as a list marker and
# delete the sign. Speak the sign with the symbol so the output is safe to
# reprocess.
_SIGN_RUN_RE = re.compile(r"[-+*]+")
_SIGN_WORDS = {"-": "minus", "+": "plus", "*": "asterisk"}
# Thousands grouping requires exactly three digits after each comma, so a
# sentence comma after an integer amount ("$5, tax $1") is not swallowed
# into the amount (which spoke as "5, dollars"). The magnitude suffix is
# part of the amount ("$100k", "$2.5M", "$5 million"): placing "dollars"
# after it keeps the scale the listener needs.
_DOLLAR_AMOUNT_RE = re.compile(
    r"\$(\d+(?:,\d{3})*(?:\.\d+)?"
    r"(?:[kKmMbBtT](?![A-Za-z])|[ \t]*(?:thousand|million|billion|trillion)\b)?)",
    re.IGNORECASE,
)
# Comparison compounds, with an optional sign glued to them ("-<=5"). The
# sign is spoken with the operator so the rendered text ("minus less than
# or equal to 5") cannot be read as a markdown list item ("- ...") and
# lose the sign on a second sanitize pass (the adapter sanitizes again).
# Arrows ("->", "=>") keep their plain "to" rendering below: a sign before
# one is part of an arrow variant ("-->"), not a unary sign.
_COMPARISON_OPERATORS = {
    "<=": "less than or equal to",
    ">=": "greater than or equal to",
}
_COMPARISON_OPERATOR_RE = re.compile(r"([-+*]+)?(<=|>=)")
# Currency-prefixed amounts must be recognized before the bare-dollar
# expansion, or "R$100" (Brazilian reals) is announced as "R100 dollars".
# Known prefixes get their currency word; an unknown prefix is named as a
# sign ("Z dollar sign 100") rather than misassigned to dollars.
_CURRENCY_AMOUNT_WORDS = {
    "US": "US dollars",
    "CA": "Canadian dollars",
    "A": "Australian dollars",
    "AU": "Australian dollars",
    "NZ": "New Zealand dollars",
    "HK": "Hong Kong dollars",
    "S": "Singapore dollars",
    "SG": "Singapore dollars",
    "MX": "Mexican pesos",
}
_CURRENCY_PREFIX_RE = re.compile(
    # Optional attached +/- sign ("-R$5"): spoken with the amount, or the
    # sign would sit before a space and read as a list marker next pass.
    r"(?<![A-Za-z])([-+]+)?([A-Za-z]+)\$[ \t]*"
    r"(\d+(?:,\d{3})*(?:\.\d+)?"
    r"(?:[kKmMbBtT](?![A-Za-z])|[ \t]*(?:thousand|million|billion|trillion)\b)?)",
    re.IGNORECASE,
)


def _currency_prefix_replacement(m: re.Match[str]) -> str:
    sign, prefix, amount = m.group(1) or "", m.group(2), m.group(3)
    sign_words = " ".join(_SIGN_WORDS[c] for c in sign)
    prefix_text = f"{sign_words} " if sign_words else ""
    key = prefix.upper()
    if key == "R":
        word = "reais"
        core = re.match(r"\d+(?:,\d{3})*(?:\.\d+)?", amount)
        if core is not None and core.end() == len(amount):
            try:
                if float(core.group().replace(",", "")) == 1.0:
                    word = "real"
            except ValueError:
                pass
        return f" {prefix_text}{amount} {word} "
    word = _CURRENCY_AMOUNT_WORDS.get(key)
    if word is not None:
        return f" {prefix_text}{amount} {word} "
    return f" {prefix_text}{prefix} dollar sign {amount} "


# Truncation marker appended (within budget) when speech is cut, so ending
# mid-text is announced instead of silent. The bare-ellipsis fallback covers
# budgets too small for the spoken suffix.
_TRUNCATED_SUFFIX = " ... truncated"
_ELLIPSIS_SUFFIX = " ..."


def _render_symbols_for_speech(text: str) -> str:
    """Replace meaning-bearing symbols with their spoken words."""
    # Compound operators first, so their halves are not read separately.
    # A sign glued to a comparison ("-<=5") is spoken with it (see
    # _COMPARISON_OPERATOR_RE); arrows keep the plain "to" rendering.
    def _comparison_replacement(m: re.Match[str]) -> str:
        parts = [_SIGN_WORDS[c] for c in m.group(1) or ""]
        parts.append(_COMPARISON_OPERATORS[m.group(2)])
        return " " + " ".join(parts) + " "

    text = _COMPARISON_OPERATOR_RE.sub(_comparison_replacement, text)
    text = text.replace("->", " to ").replace("=>", " to ")
    # Currency-prefixed amounts ("R$100", "US$ 5") before bare dollars, so
    # a prefix is never stranded in front of a misassigned "dollars".
    text = _CURRENCY_PREFIX_RE.sub(_currency_prefix_replacement, text)
    # "$3.15" reads as an amount, not "dollars 3.15". The trailing space
    # keeps adjacent amounts ("$5$6") from fusing into "dollars6"; the
    # caller's whitespace collapse and space-before-punctuation pass
    # absorb it everywhere else.
    text = _DOLLAR_AMOUNT_RE.sub(r"\1 dollars ", text)
    # Speak a sign attached to a symbol ("-[1, 2]" -> "minus open bracket"),
    # so the rendered text cannot be mistaken for a list item on a second pass.
    # The symbol itself is rendered by the pass below; the caller collapses
    # the padding spaces. A bare sign ("5 - 3", "- item") is left alone.
    text = _SIGN_RUN_RE.sub(
        lambda m: (
            " " + " ".join(_SIGN_WORDS[c] for c in m.group()) + " "
            if m.end() < len(text) and text[m.end()] in _SPEAKABLE_SYMBOLS
            else m.group()
        ),
        text,
    )
    return _SPEAKABLE_SYMBOL_RE.sub(lambda m: f" {_SPEAKABLE_SYMBOLS[m.group()]} ", text)


def _truncate_for_speech(text: str, max_chars: int) -> str:
    """Cut to max_chars, marking the cut within the same budget.

    Budgets too small for the spoken suffix fall back to a bare ellipsis,
    and tiny ones to a plain cut; the result never exceeds max_chars.
    """
    # max_chars <= 0 means "no limit" (0 is the sentinel callers pass to
    # disable truncation); a negative budget must not slice from the end.
    if max_chars <= 0 or len(text) <= max_chars:
        return text
    if max_chars >= len(_TRUNCATED_SUFFIX) + 4:
        suffix = _TRUNCATED_SUFFIX
    elif max_chars >= len(_ELLIPSIS_SUFFIX) + 4:
        suffix = _ELLIPSIS_SUFFIX
    else:
        suffix = ""
    return text[: max_chars - len(suffix)].rstrip() + suffix


def sanitize_for_speech(text: str, settings: SanitizationSettings | None = None) -> str:
    """Strip markdown, render symbols as spoken words, truncate (marked) for TTS."""
    if settings is None:
        settings = SanitizationSettings()

    result = text
    if settings.strip_markdown:
        # Remove code blocks entirely (not useful as speech)
        result = _MD_CODE_BLOCK.sub("", result)
        # Strip markdown formatting
        result = _MD_BOLD.sub(r"\1", result)
        result = _MD_ITALIC.sub(r"\1", result)
        result = _MD_INLINE_CODE.sub(r"\1", result)
        result = _MD_LINK.sub(r"\1", result)
        result = _MD_HEADING.sub("", result)
        result = _MD_BLOCKQUOTE.sub("", result)
        result = _MD_HR.sub("", result)
        result = _MD_LIST_MARKER.sub("", result)
        result = _MD_NUMBERED_LIST.sub("", result)
    # Symbol rendering and spacing cleanup run regardless of strip_markdown:
    # that setting only preserves markdown, it must not send "$3.15", "<5s"
    # or "a|b" to synthesis unspoken (issue #4055). Reached through
    # VoiceDeliveryHelper with a strip_markdown=False config.
    result = _render_symbols_for_speech(result)
    # Collapse whitespace (symbol padding can leave runs of spaces)
    result = re.sub(r"[ \t]{2,}", " ", result)
    # Space before sentence punctuation (from padded symbol words); the
    # negative lookahead leaves an ellipsis (" ...") untouched so a marked
    # truncation survives a second pass unchanged.
    result = re.sub(r" +([,.!?])(?!\.)", r"\1", result)
    result = re.sub(r"\n{3,}", "\n\n", result)
    result = result.strip()
    # Truncate, marking the cut
    result = _truncate_for_speech(result, settings.max_chars)

    return result
