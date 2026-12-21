"""Shared JSONL transcript parsing utilities.

Reads Claude Code session transcripts (JSONL files) and extracts
conversation content for memory extraction. Filters tool results
and thinking blocks to focus on actual conversation content.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)


@dataclass
class ConversationMessage:
    """A single user or assistant message extracted from a JSONL transcript."""

    role: str  # "user" or "assistant"
    text: str
    line_number: int
    timestamp: str | None = None
    tool_names: list[str] = field(default_factory=list)
    # Byte offset of the START of the NEXT line (i.e. one-past this message's
    # line).  Populated only by ``read_transcript_delta`` (byte-aware); left
    # None by the text-mode ``read_transcript_messages``.
    end_byte: int | None = None
    # True only for a user record the owner typed (see owner_typed()). A
    # ``role="user"`` record is otherwise any text Claude Code wrote as a user
    # turn: a task notification, a peer message, a compaction summary, hook or
    # slash-command output.
    owner_typed: bool = False
    # True for a compaction summary (``isCompactSummary``): Claude Code's recap of
    # earlier turns, which repeats the owner's words without being Genesis's own.
    compact_summary: bool = False


@dataclass
class TranscriptDelta:
    """Result of an incremental (byte-offset-resumed) transcript read.

    INVARIANT: ``new_byte_offset`` is the byte position of the START of line
    ``new_line_count``.  Passing them back as ``(start_line, start_byte)`` on a
    later call resumes exactly where this read stopped, with ABSOLUTE line
    numbers preserved.
    """

    messages: list[ConversationMessage]
    new_byte_offset: int
    new_line_count: int
    unchanged: bool = False  # stat-gate hit: file size == start_byte, nothing read
    truncated_reset: bool = False  # stored offset was past EOF → re-read from 0
    failed: bool = False  # stat()/read() raised — caller MUST NOT advance watermarks


#: Claude Code's prompt sources for text the owner typed (``queued``: typed
#: while a turn was running). ``system`` (a notification, peer message,
#: continuation) is never the owner.
_OWNER_PROMPT_SOURCES = frozenset({"typed", "queued"})
#: Prompt sources that still speak for the user without being typed into a
#: terminal: ``sdk`` is a headless ``claude -p`` turn, which is how the owner's
#: Telegram messages reach a session, and ``suggestion_accepted`` is a suggested
#: prompt the owner chose to send. Dispatched background sessions also run as
#: ``sdk``; memory extraction skips those by their session tag, never by this.
_USER_PROMPT_SOURCES = frozenset({"sdk", "suggestion_accepted"})


def owner_typed(obj: dict) -> bool:
    """Whether a transcript record is text the owner typed.

    Claude Code marks it with ``promptSource`` ``typed`` or ``queued`` and,
    from about 2.1.20x, ``origin.kind == "human"``. A record with another
    ``origin`` kind (a task notification, a peer, an auto-continuation) is
    never the owner, whatever its prompt source.
    """
    if obj.get("type") != "user" or obj.get("promptSource") not in _OWNER_PROMPT_SOURCES:
        return False
    origin = obj.get("origin")
    return origin is None or (isinstance(origin, dict) and origin.get("kind") == "human")


def _speaks_as_user(obj: dict) -> bool:
    """Whether a user record is labelled USER for extraction.

    The owner's own text is, and so are the headless and accepted-suggestion
    prompts in _USER_PROMPT_SOURCES. A record Claude Code marks as written by
    something else is not: a ``system`` prompt source, an ``origin`` other than
    human, or the meta and compaction-summary flags. A record with none of
    those marks is still labelled USER, as every user record was before: older
    transcripts carry no marks at all, and in current ones the unmarked records
    are the owner's slash commands, their output, and interrupt markers.
    """
    if owner_typed(obj):
        return True
    origin = obj.get("origin")
    if origin is not None and not (isinstance(origin, dict) and origin.get("kind") == "human"):
        return False
    source = obj.get("promptSource")
    if source is not None:
        return source in _USER_PROMPT_SOURCES
    return not (obj.get("isMeta") or obj.get("isCompactSummary"))


def _trimmed(text: str) -> str:
    """*text* without leading blank lines or trailing whitespace. A first line's
    indentation is kept: it can make the line Markdown code, not prose."""
    lines = text.rstrip().split("\n")
    while lines and not lines[0].strip():
        lines.pop(0)
    return "\n".join(lines)


def _parse_transcript_line(raw_line: str, line_num: int) -> ConversationMessage | None:
    """Parse one JSONL entry into a ConversationMessage, or None.

    Returns None for tool_result/thinking/metadata entries and for
    user/assistant entries with no textual content.  Extracted from
    ``read_transcript_messages`` so both the text-mode and byte-mode readers
    share one parse contract.
    """
    try:
        obj = json.loads(raw_line)
    except json.JSONDecodeError:
        return None

    entry_type = obj.get("type")
    if entry_type not in ("user", "assistant"):
        return None

    msg = obj.get("message", {})
    content = msg.get("content", "")
    timestamp = obj.get("timestamp")

    role = entry_type
    if entry_type == "user" and not _speaks_as_user(obj):
        role = "context"
    typed = owner_typed(obj)
    compact = bool(obj.get("isCompactSummary"))

    if isinstance(content, str) and content.strip():
        # User text message
        return ConversationMessage(
            role=role,
            text=_trimmed(content),
            line_number=line_num,
            timestamp=timestamp,
            owner_typed=typed,
            compact_summary=compact,
        )

    if isinstance(content, list):
        # Assistant response, or a user turn with text blocks
        text_parts: list[str] = []
        tool_names: list[str] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            block_type = block.get("type")
            if block_type == "text":
                text = _trimmed(block.get("text", ""))
                if text:
                    text_parts.append(text)
            elif block_type == "tool_use":
                # Keep tool name, skip payload
                tool_names.append(block.get("name", "unknown_tool"))
            # Skip: tool_result, thinking, other block types
        if text_parts:
            return ConversationMessage(
                role=role,
                text="\n\n".join(text_parts),
                line_number=line_num,
                timestamp=timestamp,
                tool_names=tool_names,
                owner_typed=typed,
                compact_summary=compact,
            )

    return None


def read_transcript_delta(
    path: Path,
    *,
    start_line: int = 0,
    start_byte: int | None = None,
    max_lines: int | None = None,
) -> TranscriptDelta:
    """Incrementally read a CC JSONL transcript, resuming from a byte offset.

    When ``start_byte`` is not None it is treated as the byte position of the
    start of line ``start_line`` (the INVARIANT above): the reader ``seek()``s
    there and reads only the delta.  When ``start_byte`` is None the reader
    falls back to a full scan from byte 0 (legacy behaviour), emitting only
    messages at ``line_number >= start_line`` but still tracking true byte
    offsets so the caller can persist a resume point.

    Safety:
      * file size == ``start_byte``  → ``unchanged=True`` (stat-gate, no open).
      * file size <  ``start_byte``  → ``truncated_reset=True``, re-read from 0.
      * file size >  ``start_byte`` but ``byte[start_byte-1]`` is NOT a newline
        (file rewritten/replaced at a same-or-larger size) → ``truncated_reset``,
        full scan from 0 — never seek mid-line and silently skip content.
      * a partial trailing line (no newline yet — active append) is NOT
        consumed; ``new_byte_offset`` stays at its start so it is read whole
        on a later call.
      * a ``stat()``/read ``OSError`` → ``failed=True`` (empty result); the
        caller MUST NOT advance either watermark — persisting the coerced
        ``byte=0`` against a nonzero line watermark would force a whole-file
        re-read next cycle.

    Opens in BINARY mode: ``stat().st_size`` is directly comparable to the byte
    offset, and splitting on ``b"\\n"`` (0x0A) never tears a multibyte UTF-8
    sequence.
    """
    try:
        size = path.stat().st_size
    except OSError:
        logger.warning("Could not stat transcript: %s", path, exc_info=True)
        # I/O failure — signal it so the caller preserves BOTH watermarks. A
        # non-failed empty result would let the empty branch persist byte=0
        # against a nonzero line watermark (invariant violation → whole-file
        # re-read next cycle).
        return TranscriptDelta(
            messages=[],
            new_byte_offset=start_byte or 0,
            new_line_count=start_line,
            failed=True,
        )

    truncated_reset = False
    if start_byte is not None:
        if size == start_byte:
            # Nothing appended since last read — the cheap stat-gate. This
            # assumes the file is APPEND-ONLY (CC session transcripts are
            # UUID-named and only grow): a same-size in-place REPLACEMENT would
            # be missed here, but that cannot occur for these files, and
            # detecting it would require persisting file identity (inode/mtime).
            # The size>offset path below still validates the stored offset is a
            # real line boundary, so a reshaped larger file self-heals.
            return TranscriptDelta(
                messages=[],
                new_byte_offset=start_byte,
                new_line_count=start_line,
                unchanged=True,
            )
        if size < start_byte:
            # Transcript truncated/rotated — the stored offset is invalid.
            truncated_reset = True
            start_byte = None

    seeking = start_byte is not None
    seek_pos = start_byte if seeking else 0
    # When seeking, the line AT seek_pos IS line `start_line`.  When scanning
    # from 0 (legacy / reset), line numbers count from 0 and we emit only
    # those >= start_line (0 after a reset).
    emit_from = 0 if truncated_reset else start_line
    line_no = start_line if seeking else 0

    messages: list[ConversationMessage] = []
    byte_pos = seek_pos
    read_failed = False
    try:
        with open(path, "rb") as f:
            if seeking and seek_pos > 0:
                # Validate the stored offset is still a line boundary. CC session
                # transcripts are append-only, so the byte immediately before
                # seek_pos MUST be a newline. If it is not, the file was rewritten
                # or replaced under a same-or-larger size (which the size check
                # above cannot detect), and seeking would land mid-line and
                # silently skip content. Degrade to a full scan from byte 0 (same
                # as truncation) so the read self-heals instead of corrupting.
                f.seek(seek_pos - 1)
                if f.read(1) != b"\n":
                    seeking = False
                    seek_pos = 0
                    emit_from = 0
                    line_no = 0
                    byte_pos = 0
                    truncated_reset = True
            f.seek(seek_pos)
            while True:
                raw = f.readline()
                if not raw:
                    break  # EOF
                if not raw.endswith(b"\n"):
                    # Partial trailing line (write in progress) — do not
                    # consume; byte_pos stays at its start.
                    break
                # Cap counts from the effective scan base, NOT the stored
                # watermark: after a truncation/boundary reset `emit_from` is 0
                # while `start_line` is stale, so `line_no - start_line` would let
                # a bounded read of a rotated transcript run unbounded. In the
                # normal seeking case emit_from == start_line, so this is
                # unchanged there.
                if max_lines is not None and (line_no - emit_from) >= max_lines:
                    break
                current_line = line_no
                byte_pos += len(raw)
                line_no += 1
                if current_line < emit_from:
                    continue
                text_line = raw.decode("utf-8", errors="replace")
                msg = _parse_transcript_line(text_line, current_line)
                if msg is not None:
                    msg.end_byte = byte_pos
                    messages.append(msg)
    except OSError:
        logger.warning("Could not read transcript: %s", path, exc_info=True)
        read_failed = True

    return TranscriptDelta(
        messages=messages,
        new_byte_offset=byte_pos,
        new_line_count=line_no,
        truncated_reset=truncated_reset,
        failed=read_failed,
    )


def read_transcript_messages(
    path: Path,
    *,
    start_line: int = 0,
    max_lines: int | None = None,
) -> list[ConversationMessage]:
    """Read conversation messages from a CC JSONL transcript.

    Extracts user messages and assistant text blocks.  Skips tool_result
    content, thinking blocks, and progress/metadata entries.  Keeps tool
    names as metadata but strips their payloads.

    Args:
        path: Path to the JSONL transcript file.
        start_line: Line number to start reading from (for watermark resume).
        max_lines: Maximum lines to read (None = read all remaining).

    Returns:
        List of ConversationMessage in order of appearance.
    """
    messages: list[ConversationMessage] = []

    try:
        with open(path, encoding="utf-8") as f:
            for line_num, raw_line in enumerate(f):
                if line_num < start_line:
                    continue
                if max_lines is not None and (line_num - start_line) >= max_lines:
                    break

                parsed = _parse_transcript_line(raw_line, line_num)
                if parsed is not None:
                    messages.append(parsed)

    except OSError:
        logger.warning("Could not read transcript: %s", path, exc_info=True)

    return messages


def chunk_messages(
    messages: list[ConversationMessage],
    chunk_size: int = 50,
) -> list[list[ConversationMessage]]:
    """Split messages into chunks for extraction.

    Each chunk contains up to ``chunk_size`` messages. Messages are split
    into consecutive chunks of up to ``chunk_size`` while preserving their
    original order.
    """
    if not messages:
        return []

    chunks: list[list[ConversationMessage]] = []
    current: list[ConversationMessage] = []

    for msg in messages:
        current.append(msg)
        if len(current) >= chunk_size:
            chunks.append(current)
            current = []

    if current:
        chunks.append(current)

    return chunks


#: A message longer than ``EXTRACT_MAX_CHARS`` reaches the extractor cut to its
#: first ``EXTRACT_KEEP_CHARS`` characters (``format_chunk_for_extraction``); a
#: reader that must see only what the extractor saw applies the same cut.
EXTRACT_MAX_CHARS = 2000
EXTRACT_KEEP_CHARS = 1800


def format_chunk_for_extraction(messages: list[ConversationMessage]) -> str:
    """Format a chunk of messages as text suitable for LLM extraction.

    Produces a readable conversation format with role labels and timestamps.
    Tool names are included as metadata; tool output is excluded.
    """
    parts: list[str] = []
    for msg in messages:
        timestamp = f" [{msg.timestamp}]" if msg.timestamp else ""
        role_label = {"user": "USER", "context": "CONTEXT"}.get(msg.role, "GENESIS")
        tools_note = ""
        if msg.tool_names:
            tools_note = f" [Used tools: {', '.join(msg.tool_names)}]"

        # Truncate very long messages to keep extraction focused
        text = msg.text
        if len(text) > EXTRACT_MAX_CHARS:
            text = text[:EXTRACT_KEEP_CHARS] + "\n[... truncated ...]"

        parts.append(f"{role_label}{timestamp}{tools_note}:\n{text}")

    return "\n\n---\n\n".join(parts)
