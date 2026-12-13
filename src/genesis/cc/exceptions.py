"""Structured exception hierarchy for CC invocation failures.

Typed exceptions enable per-error handling in conversation.py and
user-facing error templates in channel handlers.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from genesis.cc.oom import OOMEvidence


class CCError(Exception):
    """Base for all CC invocation errors."""

    # Optional reported CLI transcript identity, never a Genesis lifecycle ID.
    # Populated by structured-result classification, not inferred from prose.
    cc_session_id: str | None = None
    # What the run had produced and spent before it failed (#3045). A timeout
    # used to raise with only "Timeout after Ns (partial: K chars)": the
    # collected text, the CC session id (whose transcript holds the rest) and
    # the tokens already burned were all dropped at the raise site, so a
    # failure path could only record zeros. Populated by the invoker's
    # timeout/drop paths from the stream it actually read; empty/zero when
    # the failure happened before anything was observed (e.g. a spawn-time
    # timeout), which is the honest value. ``cost_usd`` stays 0.0 on a pure
    # timeout: the CLI reports cost only in its result event, which a killed
    # run never emits -- tokens are observable mid-stream, cost is not.
    partial_text: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    model_used: str = ""


class CCTimeoutError(CCError):
    """CC session timed out."""

    def __init__(
        self,
        message: str = "",
        *,
        partial_text: str = "",
        cc_session_id: str | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cost_usd: float = 0.0,
        model_used: str = "",
    ):
        super().__init__(message)
        self.partial_text = partial_text
        self.cc_session_id = cc_session_id
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.cost_usd = cost_usd
        self.model_used = model_used


class CCProcessError(CCError):
    """CC CLI exited with non-zero status."""


class CCReplayUnsafeError(CCProcessError):
    """Work may already have run: do not recover, fail over or park for replay.

    The original diagnosis remains a cause for observability, not permission
    to retry. Single-argument construction also supports transport failures.
    """

    def __init__(self, message: str = "", *, cause: CCError | None = None):
        super().__init__(message)
        self.__cause__ = cause
        self.raw_text = getattr(cause, "raw_text", None)
        self.raw_event = getattr(cause, "raw_event", None)
        self.cc_session_id = getattr(cause, "cc_session_id", None)
        # Same inheritance as cc_session_id: a wrapped timeout/drop keeps the
        # partial output and usage its cause carried (#3045).
        self.partial_text = getattr(cause, "partial_text", "") or ""
        self.input_tokens = getattr(cause, "input_tokens", 0) or 0
        self.output_tokens = getattr(cause, "output_tokens", 0) or 0
        self.cost_usd = getattr(cause, "cost_usd", 0.0) or 0.0
        self.model_used = getattr(cause, "model_used", "") or ""


class CCMemoryPressureError(CCReplayUnsafeError):
    """External SIGKILL correlated with an OOM counter, not a proven victim."""

    def __init__(self, evidence: OOMEvidence, *, cause: CCError):
        super().__init__(
            "⚠️ This attempt was killed while its cgroup recorded an OOM kill. "
            "Local memory pressure may be responsible; the shared counter cannot identify the victim. "
            "Work may already have run. No automatic retry or provider failover will run.",
            cause=cause,
        )
        self.evidence = evidence


class CCStreamTruncatedError(CCReplayUnsafeError):
    """A stream line exceeded the reader limit and took the RESULT with it.

    Separate from a bare ``CCProcessError`` because the RECOVERY differs, not
    because the message does. This is an output-SIZE failure on a session that
    is otherwise healthy: the CLI ran, tools executed, an answer was produced,
    and only the transport lost it. Re-running the prompt from scratch would
    therefore re-execute every tool call the first attempt already made — an
    MCP write, an outreach send — with nothing downstream to dedupe them.

    So conversation.py must re-raise this instead of routing it into
    stale-resume recovery, which exists for a session that no longer resolves.
    Inherits the shared ``CCReplayUnsafeError`` boundary so recovery and
    failover handlers suppress replay, while existing process-error handlers
    still catch it.
    """


class CCParsingError(CCError):
    """Failed to parse CC output as structured JSON."""


class CCSessionError(CCError):
    """Session resume failed (expired/invalid)."""


class CCMCPError(CCError):
    """MCP server error during CC session."""

    def __init__(self, message: str, *, server_name: str | None = None):
        super().__init__(message)
        self.server_name = server_name


class CCNetworkOfflineError(CCError):
    """The network is hard-OFFLINE and the CC endpoint needs the internet.

    Raised by the CCInvoker's pre-spawn network preflight (PR-3 outage
    resilience) when the connectivity sentinel reports a fresh OFFLINE state,
    the parking lever is ``live``, and the target endpoint classifies as WAN
    (Anthropic's API, or any non-LAN provider). It fires *before* the subprocess
    is spawned, so a dead-network dispatch fails in well under a second instead
    of hanging up to ``CCInvocation.timeout_s`` (7200s default) — the 45-55min
    hangs observed in the 2026-07-28 outage.

    A ``CCError`` subclass so every existing terminal handler already catches it;
    it is added to conversation.py's fast-re-raise tuples so a resume turn does
    NOT mis-treat it as a stale-resume failure (which would needlessly fail a
    live CC session).
    """


class _CCLimitError(CCError):
    """Shared base for rate-limit / quota errors — carries the reset signal.

    The CC CLI surfaces a reset hint ("resets Xpm") in the error prose and, on
    the streaming path, a structured ``rate_limit_event`` payload. Both were
    historically discarded at every detection point. Capturing them here lets
    the durability layer (``cc_rate_limit_parks``) schedule a resume off the
    real reset time instead of a blind backoff. Both fields are optional so all
    existing single-arg raises (``CCRateLimitError(text)``) stay valid.
    """

    def __init__(
        self,
        message: str = "",
        *,
        raw_event: dict | None = None,
        raw_text: str | None = None,
    ):
        super().__init__(message)
        self.raw_event = raw_event
        self.raw_text = raw_text


class CCRateLimitError(_CCLimitError):
    """CC hit transient rate limit (recovers in minutes)."""


class CCOverloadedError(CCRateLimitError):
    """The provider answered HTTP 529 / ``overloaded_error`` — capacity, not quota.

    Only retry-eligible overloads retain rate-limit behavior. Classification
    wraps known-work or MCP-backed overloads in ``CCReplayUnsafeError`` so
    downstream failover/parking cannot replay them. The distinct type supports
    ``genesis.cc.transient_retry``, which re-runs an overloaded call after a
    short wait and never retries a genuine rate limit.

    ``num_turns`` is the CLI result's own turn count when the classifier had
    one. More than one turn means the session already made tool round-trips
    before the overload, so re-running it would replay them.
    """

    def __init__(
        self,
        message: str = "",
        *,
        raw_event: dict | None = None,
        raw_text: str | None = None,
        num_turns: int | None = None,
    ):
        super().__init__(message, raw_event=raw_event, raw_text=raw_text)
        self.num_turns = num_turns


class CCQuotaExhaustedError(_CCLimitError):
    """CC usage quota exhausted — hard ceiling lasting hours.

    Distinct from CCRateLimitError: quota exhaustion means the Max subscription
    hit its usage limit, not a transient 429. CC will be unavailable for hours.
    """
