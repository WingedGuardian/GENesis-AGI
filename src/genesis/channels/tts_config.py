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
# Meaning-bearing symbols are rendered as spoken words instead of deleted:
# synthesis is a JSON POST over httpx (channels/tts.py), so there is no shell
# or template layer for these characters to inject into.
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
_DOLLAR_AMOUNT_RE = re.compile(r"\$(\d+(?:,\d{3})*(?:\.\d+)?)")

_TRUNCATED_SUFFIX = " ... truncated"
_ELLIPSIS_SUFFIX = " ..."


def _is_table_separator_row(line: str) -> bool:
    """Return True for Markdown table separator rows like ``|---|---|``."""
    stripped = line.strip()
    if "|" not in stripped or "-" not in stripped:
        return False
    inner = stripped.strip("|")
    cells = [cell.strip() for cell in inner.split("|")]
    if not cells:
        return False
    if len(cells) == 1 and not (stripped.startswith("|") and stripped.endswith("|")):
        return False
    return all(bool(c) and all(ch in "-:" for ch in c) and "-" in c for c in cells)


def _render_table_row(line: str) -> str:
    """Render a Markdown table row as comma-separated cell values."""
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    cells = [cell.strip() for cell in stripped.split("|")]
    return ", ".join(cell for cell in cells if cell)


def _strip_markdown_tables(text: str) -> str:
    """Drop Markdown table separator rows and render table cell pipes as ``, ``."""
    lines = text.splitlines()
    out: list[str] = []
    table_mode: str | None = None
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if _is_table_separator_row(line):
            table_mode = "framed" if (stripped.startswith("|") and stripped.endswith("|")) else "unframed"
            continue
        is_framed = (
            stripped.startswith("|")
            and stripped.endswith("|")
            and stripped.count("|") >= 2
        )
        next_is_sep = idx + 1 < len(lines) and _is_table_separator_row(lines[idx + 1])
        in_table_row = (
            is_framed
            or (next_is_sep and "|" in line)
            or (table_mode == "unframed" and "|" in line)
            or (table_mode == "framed" and is_framed)
        )
        if in_table_row:
            rendered = _render_table_row(line)
            if rendered:
                out.append(rendered)
            if table_mode is None:
                table_mode = "framed" if is_framed else "unframed"
        else:
            table_mode = None
            out.append(line)
    return "\n".join(out)


def _render_symbols_for_speech(text: str) -> str:
    """Replace meaning-bearing symbols with their spoken words."""
    text = (
        text.replace("<=", " less than or equal to ")
        .replace(">=", " greater than or equal to ")
        .replace("->", " to ")
        .replace("=>", " to ")
    )
    text = _DOLLAR_AMOUNT_RE.sub(r"\1 dollars ", text)
    return _SPEAKABLE_SYMBOL_RE.sub(lambda m: f" {_SPEAKABLE_SYMBOLS[m.group()]} ", text)


def _truncate_for_speech(text: str, max_chars: int) -> str:
    """Cut to max_chars, marking the cut within the same budget."""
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
        # Convert Markdown tables before symbol rendering so table pipes become
        # pauses rather than "or" and separator rows are dropped.
        result = _strip_markdown_tables(result)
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
    result = _render_symbols_for_speech(result)
    result = re.sub(r"[ \t]{2,}", " ", result)
    result = re.sub(r" +([,.!?])(?!\.)", r"\1", result)
    result = re.sub(r"[ \t]+\n", "\n", result)
    result = re.sub(r"\n{3,}", "\n\n", result)
    result = result.strip()
    result = _truncate_for_speech(result, settings.max_chars)

    return result
