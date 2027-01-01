"""Types for Claude Code integration."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from genesis.cc.final_status import FinalStatus

# CC's spawn/escape-class tool names — the single source of truth for the restricted CC
# sessions where spawning would escape the parent's tool restrictions: reflection (fully
# read-only), the inbox/mail judges, the experimentation completion, sentinel-degraded.
# (The inbox/mail judges are spawn-hardened here but NOT yet fully read-only — they still
# leave Bash / MCP writes on external input; that boundary is a separate tracked
# follow-up. Surplus is NOT here: its live executor runs via the tool-less Router, not a
# claude -p session.)
# Each of these lets a CHILD escape the lockdown with a fresh, unrestricted toolset
# (Bash/Write/Edit):
#   Agent    — spawns a subagent (the CURRENT Claude Code tool name; registered in
#              util/tool_bootstrap.py CC_TOOLS, matched by the PreToolUse hook in
#              .claude/settings.json).
#   Task     — the OBSOLETE name for Agent, retained so a re-introduction is also denied.
#   Workflow — orchestrates/spawns subagents (reachable inside background sessions —
#              see .claude/docs/background-sessions.md).
#   Skill    — invokes a skill, some of which run in a subagent.
# NOT applied to ``cc/direct_session`` (its ``research`` profile runs a DOCUMENTED
# deep-research Workflow — .claude/docs/background-sessions.md) or the autonomy-executor
# sessions; those legitimately spawn/orchestrate and need a separate design (a
# sandbox-preserving Workflow, or an accepted-porousness decision) — tracked follow-up.
# Blocking the bare tool name removes it from the model's context entirely — and only
# --disallowedTools removes a tool (--allowedTools does NOT, under
# --dangerously-skip-permissions; verified empirically 2026-08-07 via the init-event
# tool list). Home is this leaf module so every site can reference it with no new
# import edge (all denylist sites already import from genesis.cc.types).
SPAWN_TOOL_NAMES: tuple[str, ...] = ("Agent", "Task", "Workflow", "Skill")


class SessionType(StrEnum):
    FOREGROUND = "foreground"
    BACKGROUND_REFLECTION = "background_reflection"
    BACKGROUND_TASK = "background_task"


class SessionStatus(StrEnum):
    ACTIVE = "active"
    CHECKPOINTED = "checkpointed"
    COMPLETED = "completed"
    FAILED = "failed"
    EXPIRED = "expired"


class MessageType(StrEnum):
    QUESTION = "question"
    DECISION = "decision"
    ERROR = "error"
    FINDING = "finding"
    COMPLETION = "completion"
    PROGRESS = "progress"


class MessagePriority(StrEnum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


class MessageSource(StrEnum):
    CC_FOREGROUND = "cc_foreground"
    CC_BACKGROUND = "cc_background"
    AZ = "az"
    USER = "user"


class ChannelType(StrEnum):
    TERMINAL = "terminal"
    TELEGRAM = "telegram"
    WHATSAPP = "whatsapp"
    WEB = "web"
    VOICE = "voice"
    AGENT = "agent"


def origin_delivery_supported(channel: ChannelType | str | None) -> bool:
    """Whether ``direct_session_run(deliver_to_origin=True)`` can actually deliver a
    background result back to an origin on this channel.

    Single source of truth, mirrored by ``DirectSessionRunner._resolve_origin_target``:
    that resolver returns a real ``(chat_id, thread_id)`` target ONLY for Telegram
    origins (a Telegram voice message arrives on the ``telegram`` channel — the
    ``VOICE`` channel is the separate S2S surface, which has no addressable thread).
    Every other channel (WEB/OpenClaw, WhatsApp, VOICE, AGENT, terminal) falls back to the
    default owner surface. The channel research-reroute nudge is gated on this so it
    never promises "I'll report back to this conversation" on a channel where the
    delivery model would silently redirect the result to the owner surface instead.
    """
    if channel is None:
        return False
    value = channel.value if isinstance(channel, ChannelType) else str(channel)
    return value == ChannelType.TELEGRAM.value


def is_owner_attended_channel(channel: ChannelType | str | None) -> bool:
    """Whether a conversation on *channel* is owner-authenticated at the message
    boundary — the single owner-ATTENDED channel set (terminal, Telegram).

    Every gateway channel (web/OpenClaw, WhatsApp, voice, agent) is NOT owner-
    authenticated when a message arrives, and an unknown/None channel is treated
    as not-attended (fail-closed). This is the one predicate for owner-vs-gateway
    trust at the conversation boundary; both :func:`task_detected_origin` (what
    origin a detected task carries) and the CC ``supervised`` flag (gate-4
    pushed-surfaces enforce exemption) derive from it, so they can never diverge.
    """
    value = channel.value if isinstance(channel, ChannelType) else str(channel or "")
    return value in (ChannelType.TERMINAL.value, ChannelType.TELEGRAM.value)


def session_origin_for_channel(channel: ChannelType | str | None) -> str | None:
    """``CCInvocation.origin`` for a CONVERSATION session on *channel*.

    Owner-attended (terminal/Telegram) → ``None``: the invoker leaves
    ``GENESIS_SESSION_ORIGIN`` unset and the memory/observation chokepoints
    coalesce server/foreground writes to first_party (unchanged behaviour).
    Every gateway channel (web/OpenClaw, WhatsApp, voice, agent) → ``external_untrusted``
    so the session's OWN memory/``observation_write`` calls are stamped untrusted —
    without this a gateway session runs with no origin env and its writes coalesce
    to first_party (mcp/memory/observations.py), which the read-side origin gate
    would then TRUST (the producer half of the gate-4 channel fix). Fail-closed:
    an unknown/None channel → external_untrusted.
    """
    if is_owner_attended_channel(channel):
        return None
    from genesis.memory.provenance import ORIGIN_EXTERNAL_UNTRUSTED

    return ORIGIN_EXTERNAL_UNTRUSTED


def observation_origin_for_channel(channel: ChannelType | str | None) -> str:
    """WS-3 ``origin_class`` for an OBSERVATION whose trust follows the analyzed
    conversation's channel (e.g. a retrospective/debrief the learning pipeline
    writes ABOUT a session on *channel*).

    Owner-attended (terminal/Telegram) → ``first_party``; every other channel
    (web/OpenClaw, WhatsApp, voice, agent, inbox, or unknown) → ``external_untrusted``
    (fail-closed). Note the polarity difference from
    :func:`session_origin_for_channel`, which returns ``None`` for owner-attended:
    an OBSERVATION with NULL origin is EXCLUDED from surfacing (the read side
    treats NULL as external), so an owner-attended observation must carry an
    EXPLICIT ``first_party`` to survive — it cannot rely on a NULL coalesce.
    Local import keeps cc.types dependency-light.
    """
    from genesis.memory.provenance import ORIGIN_EXTERNAL_UNTRUSTED, ORIGIN_FIRST_PARTY

    return ORIGIN_FIRST_PARTY if is_owner_attended_channel(channel) else ORIGIN_EXTERNAL_UNTRUSTED


def task_detected_origin(channel: ChannelType | str | None) -> str:
    """WS-3 origin_class to stamp on a ``task_detected`` observation, by channel.

    Owner-ATTENDED channels (terminal, Telegram) stamp ``owner`` — a task the
    owner typed legitimately carries dispatch authority. Every gateway channel
    (web/OpenClaw, WhatsApp, voice, agent) is NOT owner-authenticated at the message
    boundary, so its detected tasks are ``external_untrusted``: still visible,
    but never auto-dispatch-authorized (the autonomy dispatcher's origin gate
    bars them). Fail-closed: an unknown/None channel → external_untrusted.

    Explicit here (not left to source-string derivation) because the write
    source is the channel-agnostic ``conversation_intent`` — only the channel
    distinguishes owner from gateway. Local import keeps cc.types dependency-light.
    """
    from genesis.memory.provenance import ORIGIN_EXTERNAL_UNTRUSTED, ORIGIN_OWNER

    return ORIGIN_OWNER if is_owner_attended_channel(channel) else ORIGIN_EXTERNAL_UNTRUSTED


class CCModel(StrEnum):
    SONNET = "sonnet"
    OPUS = "opus"
    HAIKU = "haiku"
    FABLE = "fable"  # top tier, above Opus (claude-fable-5)

    @staticmethod
    def from_full_name(full_name: str) -> CCModel | None:
        """Map a full model identifier to its CCModel tier.

        Examples: "claude-opus-4-8" -> OPUS, "claude-sonnet-5" -> SONNET,
        "claude-fable-5" -> FABLE.
        Returns None if the full name doesn't match any known tier.
        Assumes each model name contains exactly one tier keyword (Anthropic
        naming convention). First substring match wins.
        """
        lower = full_name.lower()
        for member in CCModel:
            if member.value in lower:
                return member
        return None


class EffortLevel(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    XHIGH = "xhigh"
    MAX = "max"


class DeliveryMode(StrEnum):
    """How a background (direct) session's terminal outcome is delivered.

    - ``SILENT`` — no notification; the DB row is the only record.
    - ``FAILURE_ONLY`` — failures are broadcast-alerted; success is silent.
      The legacy default (success notifications were retired as noise).
    - ``RESULT`` — the terminal outcome (success AND failure/truncation) is
      delivered back to the ORIGIN conversation the session was dispatched
      from. Requires ``DirectSessionRequest.origin_session_id`` (the foreground
      ``cc_sessions`` row id captured at dispatch); falls back to the default
      owner surface when the origin cannot be addressed.
    """

    SILENT = "silent"
    FAILURE_ONLY = "failure_only"
    RESULT = "result"

    @classmethod
    def from_legacy(cls, notify: bool, notify_on_failure_only: bool = False) -> DeliveryMode:
        """Map the legacy ``notify`` / ``notify_on_failure_only`` bools to a mode.

        Preserves today's behavior exactly: ``notify=False`` → SILENT; any
        ``notify=True`` → FAILURE_ONLY (success has never notified — the runner
        only sends on failure). ``notify_on_failure_only`` is accepted for
        signature completeness but does not change the result: nothing in the
        runner reads it today, so both ``notify=True`` combinations collapse to
        FAILURE_ONLY. No legacy caller maps to RESULT — that mode is opt-in via
        the ``deliver_to_origin`` dispatch path only.
        """
        if not notify:
            return cls.SILENT
        return cls.FAILURE_ONLY


# Ordered list used for ceiling comparisons (low → max).
_EFFORT_RANK: list[EffortLevel] = [
    EffortLevel.LOW,
    EffortLevel.MEDIUM,
    EffortLevel.HIGH,
    EffortLevel.XHIGH,
    EffortLevel.MAX,
]

# Maximum effort tier supported by each CC model. Opus, Sonnet, and Fable all
# accept the full low..max range (incl. xhigh/max) — verified live against the
# claude CLI on 2026-07-02: `sonnet` → claude-sonnet-5, `fable` → claude-fable-5,
# `opus` → claude-opus-4-8, each accepted `--effort xhigh` and `--effort max`.
# Haiku (claude-haiku-4-5) is intentionally ABSENT: it does not use an effort
# setting at all (the CLI tolerates the flag but it is a no-op), so callers must
# OMIT --effort for Haiku rather than pass a wasted value — gate on
# model_supports_effort() below.
_MODEL_EFFORT_CEILING: dict[CCModel, EffortLevel] = {
    CCModel.OPUS: EffortLevel.MAX,
    CCModel.SONNET: EffortLevel.MAX,
    CCModel.FABLE: EffortLevel.MAX,
}


def model_supports_effort(model: CCModel) -> bool:
    """Whether *model* uses the ``--effort`` flag at all.

    Haiku does not use an effort setting; the claude CLI tolerates the flag but
    it is a no-op, so every ``claude -p`` call site MUST omit ``--effort`` for
    Haiku rather than pass a wasted value. All other tiers accept the full
    low..max range.
    """
    return model in _MODEL_EFFORT_CEILING


def model_name_supports_effort(model_name: str) -> bool:
    """Whether a model *string* (tier alias or full id) uses the ``--effort`` flag.

    Resolves the string to a tier via :meth:`CCModel.from_full_name`; an
    unrecognized name (e.g. a roster/provider id) is treated as effort-capable
    (``True``) so a model we cannot classify isn't silently stripped of effort.
    Wraps ``from_full_name`` + :func:`model_supports_effort` so call sites that
    hold a model STRING (Guardian, remote dispatch) don't each re-derive it.
    """
    tier = CCModel.from_full_name(model_name)
    return tier is None or model_supports_effort(tier)


def clamp_effort(model: CCModel, effort: EffortLevel) -> EffortLevel:
    """Return *effort* clamped to the maximum supported by *model*.

    Opus/Sonnet/Fable accept the full low..max range (verified live against the
    claude CLI, 2026-07-02), so this is currently a no-op for them — it remains
    as a hook for any future weaker tier that caps below ``max``. Models with no
    effort support (Haiku) have no ceiling entry and are returned unchanged;
    gate emission with :func:`model_supports_effort` instead of relying on this.
    Returns the (possibly clamped) effort; caller should warn on mismatch.
    """
    ceiling = _MODEL_EFFORT_CEILING.get(model)
    if ceiling is None:
        return effort
    if _EFFORT_RANK.index(effort) > _EFFORT_RANK.index(ceiling):
        return ceiling
    return effort


#: Canonical sets of selectable CC model-tier / effort names, derived from the
#: enums. EVERY ``claude -p`` model/effort validator across the codebase MUST
#: derive its allowed set from these (never a hardcoded ``{"opus","sonnet",...}``
#: literal) so a new tier (e.g. ``fable``) or effort level is accepted at every
#: selection surface at once. Enforced by tests/test_cc/test_effort_model_coverage.py.
VALID_MODEL_NAMES: frozenset[str] = frozenset(m.value for m in CCModel)
VALID_EFFORT_NAMES: frozenset[str] = frozenset(e.value for e in EffortLevel)

#: ``CCInvocation.caller_tag`` value marking a liveness probe. Its rate-limit /
#: quota failures are the expected "not back yet" answer, so the invoker emits
#: no ``cc.invocation_failed`` event for THOSE; any other probe failure (a
#: timeout, a missing binary) is a malfunction and is emitted.
PROBE_CALLER_TAG = "probe"


@dataclass(frozen=True)
class CCInvocation:
    prompt: str
    model: CCModel = CCModel.SONNET
    effort: EffortLevel = EffortLevel.MEDIUM
    system_prompt: str | None = None
    resume_session_id: str | None = None
    output_format: str = "json"
    mcp_config: str | None = None
    # 2h (7200s) project floor. A short default silently guillotines legitimate
    # long CC work — the conversational path timed out at 600s on 2026-06-30
    # mid-task. Per the genesis-dev timeout policy, caps on cognitive/CC paths
    # fight Genesis; the subprocess kill still bounds a truly-hung process. Call
    # sites that MUST fail fast set an explicit shorter value (e.g. the CC
    # fallback liveness probe uses 300s).
    timeout_s: int = 7200
    allowed_tools: list[str] | None = None
    disallowed_tools: list[str] | None = None
    # Positive removal of ALL built-in tools (--tools ""). An empty allowlist
    # is not equivalent, especially under skip-permissions.
    disable_tools: bool = False
    skip_permissions: bool = False
    skill_tags: list[str] | None = None
    working_dir: str | None = None
    # Per-invocation override for CC's Bash sandbox root (CLAUDE_CODE_TMPDIR).
    # None → the shared default (~/.genesis/cc-tmp). Set by throwaway sessions
    # (e.g. the model-roster gauntlet) to isolate their tmp blast radius from
    # the quota-capped cc-tmp that live sessions share.
    claude_code_tmpdir: str | None = None
    # When non-empty, the session's Bash is restricted to these command binaries
    # (enforced by scripts/bash_safety_hook.sh via the GENESIS_BASH_ALLOWLIST env
    # var). Used by Bash-enabled background profiles (e.g. "steward") to scope
    # shell access to a single tool (gh) without granting an open shell.
    bash_allowlist: tuple[str, ...] = ()
    bare: bool = False
    # --safe-mode: start with all customizations (CLAUDE.md, skills, plugins,
    # hooks, MCP servers, custom commands/agents) disabled, with OAuth intact —
    # unlike --bare, which refuses OAuth and requires ANTHROPIC_API_KEY. Used by
    # the eval bench's "bare Claude" arm: safe-mode is the only OAuth-compatible
    # way to suppress the user-level CLAUDE.md, which CC discovers via the
    # passwd-resolved home directory regardless of $HOME/$CLAUDE_CONFIG_DIR
    # (probe-verified 2026-07-09). Built-in tools remain available.
    safe_mode: bool = False
    # --strict-mcp-config: CC honors ONLY the servers in --mcp-config, ignoring
    # user/project-scope MCP configs. Without it, mcp_config is additive — CC
    # merges in the user-scoped ~/.claude.json servers (gitnexus, codebase-memory,
    # the claude.ai connectors) and, at repo cwd, project-scoped serena, none of
    # which any Genesis denylist names. So the default is SECURE-BY-DEFAULT (True):
    # every session gets --strict-mcp-config unless it opts out. Human-driven
    # foreground/interactive sessions that legitimately want the full user-scoped
    # toolset set strict_mcp_config=False explicitly (see cc/conversation.py,
    # cc/checkpoint.py). A site that forgets fails CLOSED (loses the additive
    # servers), never open. Pair strict with a real --mcp-config path (a genesis
    # profile, or config/no_mcp.json for zero servers) — bare strict with no
    # --mcp-config is an undocumented CC combination; avoid it.
    strict_mcp_config: bool = True
    append_system_prompt: bool = False
    stream_idle_timeout_ms: int | None = None
    # Headless CC (-p) waits for dispatched background Workflow/subagent tasks
    # to finish before emitting the final result, capped by the CLI's
    # CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS (default 600_000ms = 10min, v2.1.182+).
    # At the cap the CLI SIGKILLs the whole tree and flushes a PARTIAL result —
    # this silently truncated a 100+-agent deep-research run on 2026-07-20. Set
    # this (ms) to own the ceiling for lanes that legitimately run long background
    # work (e.g. direct_session). The invoker clamps it to stay strictly below
    # timeout_s so the CLI's graceful truncation always beats the hard SIGKILL,
    # and an operator's inherited env var wins (set via env, not this field).
    # None → CLI default (600s) stands; correct for foreground turns, which must
    # never linger (long work is routed to the background lane instead).
    bg_wait_ceiling_ms: int | None = None
    anthropic_base_url: str | None = None  # Proxy URL override (ANTHROPIC_BASE_URL)
    # Model-roster routing (model diversification). When set, the CC subprocess
    # is pointed at a non-Anthropic provider via its native Anthropic-compatible
    # endpoint: anthropic_auth_token → ANTHROPIC_AUTH_TOKEN; model_id_override →
    # the provider's model id via ANTHROPIC_MODEL (NOT --model, which the CLI
    # would let win over the env var). Resolved by the roster policy layer
    # (genesis.cc.roster.apply_active) at the CCInvoker chokepoint; the invoker
    # only honors these fields, never selects.
    # anthropic_auth_token is repr=False: it holds a live provider token at
    # runtime, so it must never surface in an accidental log/repr of the invocation.
    anthropic_auth_token: str | None = field(default=None, repr=False)
    model_id_override: str | None = None
    # Opt-in to roster routing. apply_active() (at the invoker chokepoint) is a
    # no-op for invocations with roster_eligible=False — so only the surfaces that
    # opt in (foreground conversation, background DirectSession) are routed; every
    # other CC call site stays Claude-native until a dedicated activation pass.
    roster_eligible: bool = False
    # Silent-cap detection opt-in. When True, the invoker fires its
    # on_cc_empty_output callback if this invocation returns genuinely-empty
    # output (no text, no error, no rate_limit_event) — the signature of a
    # silent Anthropic-subscription cap that otherwise reads as a "successful"
    # empty completion. Default False = zero behavior change; only output-
    # producing COGNITIVE call sites (ego, reflection, weekly jobs, sentinel,
    # autonomy executors, mail judge) opt in. NEVER changes control flow —
    # detection/alerting only, never a raise or failover.
    expect_output: bool = False
    # Ask the session to end with a ``final_status`` block (cc/final_status.py):
    # the invoker adds the contract to the system prompt, then splits the block
    # off ``CCOutput.text`` into ``CCOutput.final_status``, so the caller's own
    # parser reads the text it always did. Set by callers that own a
    # ``cc_sessions`` row and record its outcome; foreground turns never set it.
    report_status: bool = False
    # cc-loop-01: opaque per-session key for the invoker's proc registry, so an
    # interrupt (e.g. Telegram /stop) targets THIS session's subprocess and not
    # a concurrent background one. None → keyed by pid (never cross-fired).
    session_key: str | None = None
    # Observability label naming the call site that dispatched this invocation
    # (e.g. "ego.cycle", "inbox.eval", "direct_session.<profile>"). Carried on the
    # ``cc.invocation_failed`` event so a failure is attributable to its caller,
    # and used as part of that event's coalescing key. PROBE_CALLER_TAG marks a
    # liveness probe whose expected rate-limit/quota failures are NOT emitted
    # (other probe failures are). None → untagged: always emitted, never
    # coalesced. Never changes control flow.
    caller_tag: str | None = None
    # WS-3 session-level provenance. When set, CCInvoker._build_env stamps
    # GENESIS_SESSION_ORIGIN so the session's memory MCP writes carry this
    # origin_class (memory.provenance.session_origin_from_env). Set it ONLY at
    # dispatch sites whose sessions process external content by construction
    # (inbox eval, mail judge, research, external-facing DirectSession
    # profiles). None → env var popped → writes classify first_party via
    # pipeline derivation. Validated LOUDLY in __post_init__ (a typo'd origin
    # silently degrading to first_party would resurrect the exact origin-loss
    # gap this field closes).
    origin: str | None = None
    # WS-3 B4 gate-4: True ONLY for owner-attended interactive conversations
    # (terminal/telegram ConversationManager). CCInvoker._build_env stamps
    # GENESIS_SESSION_SUPERVISED so immunity_shadow.is_dispatched_session_env
    # excludes these from the pushed-surfaces enforce drop — GENESIS_SESSION_ID
    # alone is an ATTRIBUTION id (foreground conversations set it too, via
    # observability.session_context), not a supervision signal. Default False:
    # headless/background dispatches are unsupervised; a new foreground path
    # that forgets this flag fails toward dropping wrapped-external pushed
    # content there (visible in the enforce ledger + auto-demote), never
    # toward injecting into an unsupervised session.
    supervised: bool = False
    # Managed native receipts may release capacity only after the group exits.
    confirm_cleanup: bool = False
    # Applied LAST in CCInvoker._build_env, after every computed key — the
    # per-invocation escape hatch for env the invoker doesn't model (e.g. the
    # eval bench's CLAUDE_CONFIG_DIR cleanroom). Overrides win over inherited
    # os.environ AND the invoker's own settings; use deliberately. repr=False:
    # values may reference credential paths.
    env_overrides: dict[str, str] | None = field(default=None, repr=False)
    on_spawn: Callable[[int], Awaitable[None]] | None = field(
        default=None,
        compare=False,
        repr=False,
    )

    # --no-session-persistence: disposable print-mode checks must not leave
    # transcripts in CC's separate project tree. Actual tasks keep persistence.
    no_session_persistence: bool = False
    # Server-only containment policy; never populated from a peer payload.
    peer_segment: object | None = field(default=None, repr=False)
    # A same-owner managed peer turn (#5933): its span settings variant pins the
    # helper caps and registers the wrap-up hook (cc/turn_deadline.py). Set only
    # by the managed runner at launch; a contained segment refuses it.
    managed_turn: bool = False

    def __post_init__(self) -> None:
        if self.peer_segment is not None:
            from genesis.cc.peer_segment import PeerSegment

            if not isinstance(self.peer_segment, PeerSegment):
                raise ValueError("Invalid peer containment policy")
            self.peer_segment.validate(self)
        # Producer-side loud validation of the WS-3 origin (the env READER is
        # fail-safe instead): a dispatch-site typo like "external-untrusted"
        # must fail at construction, not silently classify a session's memory
        # writes first_party. Deferred import keeps cc.types light.
        if self.origin is not None:
            from genesis.memory.provenance import ORIGIN_CLASSES

            if self.origin not in ORIGIN_CLASSES:
                raise ValueError(
                    f"CCInvocation.origin={self.origin!r} is not a valid "
                    f"origin_class (expected one of {sorted(ORIGIN_CLASSES)})"
                )


# Background CC session isolation.  Background sessions run from a
# directory OUTSIDE the project tree so Claude Code's resume picker
# (which prefix-matches project dirs when worktrees exist) doesn't
# include them in the foreground session list.
_BACKGROUND_SESSION_DIR = Path.home() / ".genesis" / "background-sessions"


def background_session_dir() -> str:
    """Absolute path for background CC session working directory.

    Creates the directory if it doesn't exist.  Uses ``~/.genesis/``
    (outside the repo tree) so CC's worktree-aware resume picker does
    not match it against the main project prefix.
    """
    _BACKGROUND_SESSION_DIR.mkdir(parents=True, exist_ok=True)
    return str(_BACKGROUND_SESSION_DIR)


def cc_project_key(working_dir: str) -> str:
    """Claude Code's project-key encoding for a working-directory path.

    CC names each project's transcript directory under
    ``~/.claude/projects/`` by replacing every non-alphanumeric character
    in the absolute path with ``-`` (consecutive separators are NOT
    collapsed).  e.g. ``/home/USER/.genesis/background-sessions`` →
    ``-home-USER--genesis-background-sessions`` (the ``/.`` becomes ``--``).

    Replicating the FULL encoding (not just ``/`` → ``-``) matters because
    the background-session dir is ``~/.genesis/...``: the leading dot must
    be encoded too, or the derived transcript path is wrong and downstream
    readers (audit, bookmark enrichment) silently miss the transcript.
    """
    return re.sub(r"[^A-Za-z0-9]", "-", working_dir)


@dataclass(frozen=True)
class CCOutput:
    session_id: str
    text: str
    model_used: str
    cost_usd: float
    input_tokens: int
    output_tokens: int
    duration_ms: int
    exit_code: int
    is_error: bool = False
    error_message: str | None = None
    model_requested: str = ""
    downgraded: bool = False
    via_proxy: bool = False
    # The roster model NAME selected at the chokepoint (genesis.cc.roster) — e.g.
    # "claude" (native) or a configured peer. Ground truth for what we ROUTED to (set from
    # apply_active), independent of the provider's self-reported model_used, which
    # may be a variant string or empty. Used for resume-endpoint persistence.
    roster_model: str = ""
    # True when the CLI hit its background-task wait ceiling and SIGKILLed
    # dispatched Workflow/subagent work mid-run, flushing only a PARTIAL result
    # (detected from the "Background tasks still running after …; terminating"
    # stderr marker). Callers surface this — a visible truncation notice to the
    # user and/or a cc.bg_truncated observability event — so the silent-death
    # class (2026-07-20 deep-research) can never recur unremarked.
    bg_truncated: bool = False
    # Set when the run showed signs of a later turn (#5948): "later_result"
    # (the result taken is not the run's first) or "background_task" (the
    # stream listed a background task before it). Empty otherwise. Reported by
    # the invoker as one WARNING and one cc.later_turn event
    # (genesis.cc.later_turn); it changes nothing else about the output.
    later_turn: str = ""
    # Tool names the RUNTIME observed, in first-seen order, from the stream's
    # `tool_use` events. Out-of-band by construction: the model's own text
    # cannot write this, whereas scraping tool names out of `text` cannot tell
    # a tool that RAN from one the response merely talked about.
    #
    # THREE states, and the third is why this is not a plain tuple:
    #   None -> no runtime report at all (a non-streaming `run()`, or a
    #           hand-built CCOutput). Consumers fall back to whatever they can
    #           derive, and must NOT read this as "no tools ran".
    #   ()   -> the runtime watched the stream and saw no tool_use event.
    #   (…,) -> the tools it saw.
    # Collapsing the first two into () made "no report" indistinguishable from
    # "reported zero", which turned an absence of evidence into a claim.
    tools_used: tuple[str, ...] | None = None
    # True when `cost_usd` is a SESSION-CUMULATIVE total rather than this call's
    # cost. From CC 2.1.277 a resumed `-p` session restores its saved totals, so
    # `total_cost_usd` (and `modelUsage`) are running totals while `usage` tokens
    # stay per call. Set from the CC VERSION by the invoker's run paths
    # (`CCInvoker._with_cost_semantics`) — the result itself carries no signal
    # that survives a model switch. A caller that SUMS `cost_usd` across turns
    # must record the difference, via `cc_sessions.record_turn_cost`.
    cost_is_cumulative: bool = False
    # False for a streaming EOF fallback without a structured terminal result.
    # Ordinary callers retain their legacy interpretation of that fallback.
    result_received: bool = True

    # How many over-limit stream-json lines the reader DROPPED on this run.
    # Nonzero means the event stream this output was built from is INCOMPLETE:
    # a `tool_use` event can have been lost while the CLI still executed that
    # tool, so anything derived from the observed events (telemetry, tool
    # counts, "which tools ran") is a floor, never an inventory. Consumers that
    # would otherwise treat their derived summary as authoritative must fall
    # back to a source that does not depend on our reading of the stream — the
    # CC transcript on disk. Sibling of `bg_truncated`: both say "this result is
    # partial", and both exist so the partiality cannot be silent.
    stream_lines_dropped: int = 0
    # The session's own account of how it ended, split off ``text`` by the
    # invoker when the invocation set ``report_status``. None: not asked for, or
    # no block ended the text.
    final_status: FinalStatus | None = None
    # The provider's stop reason for the final assistant message, as observed
    # on the wire ("end_turn", "tool_use", "refusal", ...). The invoker stamps
    # the LAST non-empty value it saw, because a streamed message arrives as
    # fragments whose stop_reason is null until the last one. None: nothing
    # observed (a hand-built output, a plain-text result, or the line that
    # carried it was dropped) — never read as a normal end. A "refusal" here
    # is a model refusal, which the dispatch paths record as its own outcome
    # (cc/final_status.py) instead of delivering the refusal text as a result.
    stop_reason: str | None = None


@dataclass(frozen=True)
class StreamEvent:
    """A single event from CC's stream-json output."""

    event_type: str  # "init", "text", "thinking", "tool_use", "tool_result", "result", "system", "system_notice"
    text: str | None = None
    tool_name: str | None = None
    tool_input: dict | None = None
    session_id: str | None = None
    raw: dict | None = None

    #: Block types ``from_raw`` recognizes, in the order it tests them. Named so
    #: a caller can ask "how many blocks would this line have produced?" without
    #: re-implementing the extraction — see ``recognized_blocks``.
    _RECOGNIZED_BLOCKS = ("thinking", "text", "tool_use")

    @property
    def is_synthetic(self) -> bool:
        """True for an ``assistant`` line the CLI wrote itself, not the model.

        CC reports a usage limit as an assistant message with one text block
        ("You've hit your weekly limit ...") whose ``message.model`` is
        ``"<synthetic>"``; its transcript record also carries
        ``isApiErrorMessage: true`` and ``error``. That text is a notice about
        the run, not an answer, so a guard asking "did answer text reach the
        user?" must not count it. The model check reads the ``message`` object
        the stream event shares with the transcript record; the two flags are
        honoured when the line carries them.
        """
        raw = self.raw or {}
        if raw.get("type") != "assistant":
            return False
        message = raw.get("message")
        if isinstance(message, dict) and message.get("model") == "<synthetic>":
            return True
        return raw.get("isApiErrorMessage") is True or bool(raw.get("error"))

    @staticmethod
    def recognized_blocks(raw: dict) -> int:
        """How many blocks on an ``assistant`` line ``from_raw`` could have used.

        ``from_raw`` returns on the FIRST recognized block, so anything past the
        first is dropped. This counts the RECOGNIZED ones specifically: a line
        carrying an unrecognized block (``redacted_thinking``, a future type)
        alongside one recognized block loses nothing, and a canary that counted
        raw length would cry wolf on it. Lives here, next to the loop it mirrors,
        so the two cannot drift apart.
        """
        blocks = raw.get("message", {}).get("content", [])
        if not isinstance(blocks, list):
            return 0
        return sum(
            1
            for b in blocks
            if isinstance(b, dict) and b.get("type") in StreamEvent._RECOGNIZED_BLOCKS
        )

    def tool_uses(self) -> list[tuple[str, object]]:
        """Every ``(name, input)`` tool_use this event carries.

        ``from_raw`` stops at the first recognized block, so a line shaped
        ``text + tool_use`` parses as "text". Telemetry that is persisted as an
        inventory reads the raw content array through this instead. An event
        built without a raw ``assistant`` line falls back to its parsed fields.
        """
        raw = self.raw or {}
        if raw.get("type") == "assistant":
            blocks = raw.get("message", {}).get("content", [])
            if not isinstance(blocks, list):
                return []
            return [
                (b["name"], b.get("input"))
                for b in blocks
                if isinstance(b, dict) and b.get("type") == "tool_use" and b.get("name")
            ]
        if self.event_type == "tool_use" and self.tool_name:
            return [(self.tool_name, self.tool_input)]
        return []

    @classmethod
    def from_raw(cls, raw: dict) -> StreamEvent:
        etype = raw.get("type", "")

        if etype == "assistant":
            content = raw.get("message", {}).get("content", [])
            for block in content:
                if block.get("type") == "thinking":
                    return cls(
                        event_type="thinking",
                        text=block.get("thinking"),
                        raw=raw,
                    )
                if block.get("type") == "text":
                    return cls(event_type="text", text=block.get("text"), raw=raw)
                if block.get("type") == "tool_use":
                    return cls(
                        event_type="tool_use",
                        tool_name=block.get("name"),
                        tool_input=block.get("input"),
                        raw=raw,
                    )
            return cls(event_type="assistant", raw=raw)

        if etype == "user":
            # tool_result events
            return cls(event_type="tool_result", raw=raw)

        if etype == "result":
            return cls(
                event_type="result",
                session_id=raw.get("session_id"),
                text=raw.get("result"),
                raw=raw,
            )

        if etype == "system" and raw.get("subtype") == "init":
            return cls(
                event_type="init",
                session_id=raw.get("session_id"),
                raw=raw,
            )

        return cls(event_type=etype, raw=raw)


@dataclass(frozen=True)
class IntentResult:
    raw_text: str = ""
    model_override: CCModel | None = None
    effort_override: EffortLevel | None = None
    resume_requested: bool = False
    resume_session_id: str | None = None
    task_requested: bool = False
    cleaned_text: str = ""
    intent_only: bool = False
