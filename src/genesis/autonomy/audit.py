"""Post-execution auditor — verifies what a dispatched session actually did.

Parses the CC transcript (.jsonl) to extract file paths touched by Write/Edit
tool calls, cross-references against ProtectedPathRegistry, and feeds
success/correction signals back to the AutonomyManager.

This module feeds success/correction signals to the AutonomyManager; it does
NOT write to memory itself, so no ``source_subsystem`` tagging happens here.
The tagged autonomy retrospective memories are written by the executor
(see ``autonomy/executor/trace.py``, which sets ``source_subsystem="autonomy"``).
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger(__name__)


class TranscriptReadError(Exception):
    """Raised when a transcript cannot be read or decoded."""


def _transcript_readable(path: str) -> bool:
    """Is there actually a transcript to inspect?

    An empty path and a path naming a file that does not exist are the same
    thing here: no evidence. `_parse_transcript` treats a missing file as "no
    files touched", which is indistinguishable from "touched nothing" — fine
    when a summary corroborates it, dangerous when it is the only source.
    """
    if not path:
        return False
    try:
        return Path(path).is_file()
    except OSError:
        return False


@dataclass
class AuditResult:
    """Outcome of auditing a completed session."""

    success: bool
    files_touched: list[str] = field(default_factory=list)
    violations: list[str] = field(default_factory=list)
    error: str | None = None


class PostExecutionAuditor:
    """Audits completed background sessions and feeds autonomy signals.

    Lean scope (V1): protected path violations + success/failure tracking.
    Future: expected_outputs comparison, tool anomaly detection.
    """

    def __init__(
        self,
        *,
        protected_paths: object | None = None,
        autonomy_manager: object | None = None,
        event_bus: object | None = None,
    ) -> None:
        self._protected_paths = protected_paths
        self._autonomy_manager = autonomy_manager
        self._event_bus = event_bus

    async def audit_session(
        self,
        session_id: str,
        *,
        transcript_path: str = "",
        tools_summary: dict | None = None,
        session_success: bool = True,
        caller_context: str = "",
        stream_incomplete: bool = False,
    ) -> AuditResult:
        """Audit a completed session and feed signals to AutonomyManager.

        Parameters
        ----------
        session_id:
            Genesis session ID.
        transcript_path:
            Path to the CC transcript .jsonl file.
        tools_summary:
            Aggregated {tool_name: count} dict (for quick pre-filter).
        session_success:
            Whether the session completed without error.
        caller_context:
            E.g. "ego_proposal:abc123" — identifies what triggered this session.
        stream_incomplete:
            The caller could not read the whole event stream, so
            ``tools_summary`` is not a trustworthy account of what ran. The
            transcript on disk becomes the only evidence — and if that is
            missing too, the session is UNAUDITABLE and is recorded as a
            correction rather than a pass.
        """
        # UNAUDITABLE: no trustworthy summary AND no transcript to fall back
        # on. Checked FIRST because every later branch reads as evidence of
        # innocence when it is really evidence of absence — with
        # `tools_summary=None` the pre-filter is skipped, an empty
        # `files_touched` finds no violations, and a successful session then
        # takes the clean-pass branch. An oversized protected-path Write is
        # certified clean on exactly that route (Codex P1, PR #1625).
        #
        # Fail toward inspection: this is the same rule the caller already
        # invokes when it withholds the summary, extended to the case where
        # inspection turns out to be impossible.
        if stream_incomplete and not _transcript_readable(transcript_path):
            await self._record_correction("unauditable_session")
            await self._emit_event(
                "autonomy.audit.unauditable",
                session_id=session_id,
                caller_context=caller_context,
                transcript_path=transcript_path,
            )
            return AuditResult(success=False)
        # Quick pre-filter: if no Write/Edit in tools_summary, skip parsing
        if tools_summary and not any(
            t in tools_summary for t in ("Write", "Edit")
        ):
            # No file-modifying tools called — record success and return
            if session_success:
                await self._record_success()
            else:
                await self._record_correction("session_error")
            return AuditResult(success=session_success)

        # Parse transcript for file paths
        files_touched: list[str] = []
        if transcript_path:
            try:
                files_touched = self._parse_transcript(transcript_path)
            except TranscriptReadError:
                await self._record_correction("unauditable_session")
                await self._emit_event(
                    "autonomy.audit.unauditable",
                    session_id=session_id,
                    caller_context=caller_context,
                    transcript_path=transcript_path,
                )
                return AuditResult(success=False)

        # Cross-reference against protected paths
        violations = self._check_protected_paths(files_touched)

        # Determine audit outcome
        if violations:
            await self._record_correction("protected_path_violation")
            await self._emit_event(
                "autonomy.audit.violation",
                session_id=session_id,
                violations=violations,
                files_touched=files_touched,
                caller_context=caller_context,
            )
            return AuditResult(
                success=False,
                files_touched=files_touched,
                violations=violations,
            )

        if not session_success:
            await self._record_correction("session_error")
            return AuditResult(success=False, files_touched=files_touched)

        # Clean pass
        await self._record_success()
        await self._emit_event(
            "autonomy.audit.pass",
            session_id=session_id,
            files_touched=files_touched,
            caller_context=caller_context,
        )
        return AuditResult(success=True, files_touched=files_touched)

    def _parse_transcript(self, path: str) -> list[str]:
        """Extract file paths from Write/Edit tool calls in .jsonl transcript."""
        transcript = Path(path)
        if not transcript.exists():
            logger.warning("Transcript not found: %s", path)
            return []

        files: list[str] = []
        try:
            with transcript.open() as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    except (ValueError, RecursionError) as err:
                        # A plain ValueError here is Python's integer-string
                        # digit limit (default 4,300 digits), NOT a
                        # JSONDecodeError: it must not escape `_parse_transcript`
                        # (the caller in direct_session only logs and
                        # suppresses it, silently disabling the whole audit —
                        # including any valid Write already collected above).
                        # RecursionError is the same class of decoder failure
                        # (deeply nested line). Convert both to
                        # TranscriptReadError so `audit_session` records the
                        # session unauditable rather than passing it clean.
                        logger.error(
                            "Failed to decode transcript line: %s", path, exc_info=True
                        )
                        raise TranscriptReadError(path) from err

                    # A successfully READ line whose JSON shape is not an
                    # assistant entry is malformed evidence, not a read
                    # failure: skip it (as a JSONDecodeError line is skipped)
                    # rather than crash now that only read/decode failures
                    # raise TranscriptReadError below. An empty or wholly
                    # unparseable transcript therefore reads as "inspected,
                    # no Write/Edit entries found" — distinct from a
                    # transcript that could not be read at all.
                    if not isinstance(entry, dict) or entry.get("type") != "assistant":
                        continue

                    message = entry.get("message", {})
                    if not isinstance(message, dict):
                        continue
                    content = message.get("content", [])
                    if not isinstance(content, list):
                        continue

                    for block in content:
                        if not isinstance(block, dict):
                            continue
                        if block.get("type") != "tool_use":
                            continue
                        # LIMITATION: this only sees file mutations made via the
                        # Write/Edit tools, so a session that changes files via
                        # Bash is invisible to the protected-path audit below.
                        #
                        # THIS IS A REAL GAP, and the argument that used to sit
                        # here was wrong. It read: `steward`'s Bash is locked to
                        # the `gh` binary, "so it cannot write files". The
                        # allowlist does bound WHICH binary runs, and it is
                        # enforced now, which it was not when that comment was
                        # written. But the permitted binary is itself a
                        # general-purpose file writer and an authenticated API
                        # client, so a FIRST-TOKEN allowlist does not make the
                        # session unable to write files, and any writes it makes
                        # are invisible to this audit.
                        #
                        # Do not restore a safety argument on this line without
                        # a mechanism that bounds the SUBCOMMAND, not the binary.
                        if block.get("name") not in ("Write", "Edit"):
                            continue
                        tool_input = block.get("input", {})
                        if not isinstance(tool_input, dict):
                            continue
                        fp = tool_input.get("file_path", "")
                        if isinstance(fp, str) and fp:
                            files.append(fp)
        except UnicodeDecodeError as err:
            logger.error("Failed to decode transcript: %s", path, exc_info=True)
            raise TranscriptReadError(path) from err
        except OSError as err:
            logger.error("Failed to open transcript: %s", path, exc_info=True)
            raise TranscriptReadError(path) from err

        return files

    def _check_protected_paths(self, files: list[str]) -> list[str]:
        """Check file paths against ProtectedPathRegistry."""
        if not self._protected_paths or not files:
            return []

        classify = getattr(self._protected_paths, "classify", None)
        if classify is None:
            return []

        from genesis.autonomy.types import ProtectionLevel

        violations = []
        for fp in files:
            try:
                level = classify(fp)
                if level in (ProtectionLevel.CRITICAL, ProtectionLevel.SENSITIVE):
                    violations.append(f"{level.value}: {fp}")
            except Exception:
                continue

        return violations

    async def _record_success(self) -> None:
        """Feed success signal to AutonomyManager."""
        if self._autonomy_manager is None:
            return
        try:
            await self._autonomy_manager.record_success("background_cognitive")
        except Exception:
            logger.debug("Autonomy success signal failed", exc_info=True)

    async def _record_correction(self, reason: str) -> None:
        """Feed correction signal to AutonomyManager."""
        if self._autonomy_manager is None:
            return
        try:
            from datetime import UTC, datetime
            await self._autonomy_manager.record_correction(
                "background_cognitive",
                corrected_at=datetime.now(UTC).isoformat(),
            )
        except Exception:
            logger.debug("Autonomy correction signal failed", exc_info=True)

    async def _emit_event(self, event_type: str, **kwargs: object) -> None:
        """Emit an autonomy audit event (ego-invisible)."""
        if self._event_bus is None:
            return
        try:
            from genesis.observability.types import Severity, Subsystem
            await self._event_bus.emit(
                Subsystem.AUTONOMY,
                Severity.INFO,
                event_type,
                kwargs.get("caller_context", ""),
                **{k: v for k, v in kwargs.items() if k != "caller_context"},
            )
        except Exception:
            logger.debug("Audit event emission failed", exc_info=True)
