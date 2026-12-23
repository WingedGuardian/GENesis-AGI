"""DirectSessionRunner — directed background CC session spawner.

"Run this prompt, report back." No task decomposition, no adversarial
review, no surplus routing. Profile-constrained CC session with
tool-level safety enforcement. Results delivered via Telegram.

Profiles restrict tool access via CC's ``disallowed_tools`` mechanism,
which removes tools from the model's view entirely (validated: CC strips
them from the init tools list).

Design notes (from architect review):
- Uses a *dedicated* CCInvoker instance (not the shared one) because
  ``_active_proc`` is not concurrency-safe under Semaphore(2).
- Accesses ``outreach_pipeline`` lazily via runtime ref (not injected at
  init time) because outreach init runs after cc_relay in bootstrap.
- Never calls ``should_throttle`` — this is user-invoked work, not
  autonomous background compute. Cost control is the user's decision.
"""

from __future__ import annotations

import asyncio
import contextlib
import copy
import json
import logging
import shutil
import time
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING

from genesis.caller_context import OWNER_RELAY_ENV, RELAY_PEER_ENV
from genesis.cc import final_status, rate_limit_park, roster
from genesis.cc.exceptions import CCMemoryPressureError, CCQuotaExhaustedError, CCRateLimitError
from genesis.cc.session_config import _USER_SCOPED_MCP_WILDCARDS
from genesis.cc.types import (
    CCInvocation,
    CCModel,
    CCOutput,
    DeliveryMode,
    EffortLevel,
    SessionType,
    StreamEvent,
    background_session_dir,
    cc_project_key,
    origin_delivery_supported,
)
from genesis.observability.session_context import set_session_id as _set_obs_session
from genesis.util.atomic import atomic_write_text
from genesis.util.inflight import close_unit, open_unit, within
from genesis.util.proc_kill import ProcessCleanupUncertain
from genesis.util.tasks import tracked_task

if TYPE_CHECKING:
    from genesis.cc import AgentProvider
    from genesis.cc.session_config import SessionConfigBuilder
    from genesis.cc.session_manager import SessionManager
    from genesis.ego.verification import VerificationResult

logger = logging.getLogger(__name__)

# Appended to a background session's delivered result when the CLI truncated its
# dispatched Workflow/subagent work at the wait ceiling (CCOutput.bg_truncated).
# The run still delivers its partial output (success stays True — a deliverable
# was produced); the notice keeps that honest rather than shipping it as complete.
_BG_TRUNCATION_NOTICE = (
    "\n\n⚠️ Note: this run reached its time budget and some background work was "
    "cut off before finishing, so the results below may be incomplete."
)

# Appended to a delivered result when the session exited without sending its
# final result event (CCOutput.result_received False): what arrived is the text
# it produced along the way, not its answer.
_NO_RESULT_NOTICE = (
    "\n\n⚠️ Note: this session ended before sending its final result, so this is "
    "the text it produced along the way and may be incomplete."
)

# Soft cap for a single Telegram delivery of a RESULT-mode outcome. Below the
# 4096-char hard limit, leaving room for the header + HTML entity expansion.
# Larger output is written to a file and delivered as a head + pointer.
_TG_MSG_CAP = 3500


# metadata.output_text keeps this many characters of a session's result.
_STORED_OUTPUT_CAP = 20000
# Appended to a resent result that hit that cap with no full-result file left:
# the rest of the text is gone, and the file must not pass for the whole.
_EXCERPT_NOTICE = (
    "\n\n(Stored copy ends here: a restart cut off this result's first send, "
    f"and only its first {_STORED_OUTPUT_CAP:,} characters were kept.)"
)


def _result_artifact_path(session_id: str) -> Path:
    return Path.home() / ".genesis" / "output" / f"bg-session-{session_id}.md"


def _write_result_artifact(session_id: str, raw: str) -> str | None:
    """Write a background session's full result to ``~/.genesis/output`` so an
    oversized outcome can be delivered as a head + file pointer instead of a
    wall of Telegram messages. Returns the path, or None if the write failed
    (delivery still proceeds with just the truncated head).
    """
    try:
        path = _result_artifact_path(session_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        # A resend after a restart rebuilds from the stored (20,000-character)
        # output; the file an earlier send wrote holds the full text, so keep it.
        # Text under the cap is the whole result, so it replaces any file (one
        # an older, non-atomic writer may have cut off). Written atomically: a
        # file at this path is always a complete result.
        with contextlib.suppress(FileExistsError):
            atomic_write_text(
                path, raw, encoding="utf-8", overwrite=len(raw) < _STORED_OUTPUT_CAP
            )
        return str(path)
    except Exception:
        logger.error(
            "Failed to write result artifact for %s",
            session_id[:8],
            exc_info=True,
        )
        return None


def _partial_artifact_path(session_id: str) -> Path:
    return Path.home() / ".genesis" / "output" / f"bg-session-{session_id}-partial.md"


def _write_partial_artifact(session_id: str, raw: str) -> str | None:
    """Persist a timed-out session's partial output (#3045).

    A timeout used to keep only the character count in the error string, so
    the work the session had already produced was recoverable only by
    hunting its transcript by mtime. The partial text goes to
    ``~/.genesis/output`` (distinct from the result artifact, whose
    no-overwrite rule protects a full result file) so the failure notice and
    ``direct_session_status`` can point at it. Returns the path, or None if
    the write failed.
    """
    try:
        path = _partial_artifact_path(session_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(path, raw, encoding="utf-8", overwrite=True)
        return str(path)
    except Exception:
        logger.error(
            "Failed to write partial artifact for %s",
            session_id[:8],
            exc_info=True,
        )
        return None


def _transcript_path_for(request: DirectSessionRequest, cc_session_id: str) -> str:
    """CC transcript path for a session id, "" when there is none to name.

    Derived from the running session's id alone (``_store_result`` had the
    only copy, reached only at the end of a run) so the path can be recorded
    as soon as the id is known and reused on the failure path (#3045).
    Contained peers run with no transcript on this surface.
    """
    if not cc_session_id or request.contained_peer:
        return ""
    project_key = cc_project_key(background_session_dir())
    return str(
        Path.home() / ".claude" / "projects" / project_key / f"{cc_session_id}.jsonl"
    )


# ---------------------------------------------------------------------------
# Per-session CC Bash-sandbox isolation (background dispatch sessions)
# ---------------------------------------------------------------------------
# By default a background session's CC Bash sandbox (CLAUDE_CODE_TMPDIR) lives in
# the shared, quota-capped ~/.genesis/cc-tmp. Giving each session its OWN
# sandbox under ~/tmp (OFF cc-tmp) means its scratch cannot fill the volume
# every foreground CLI session's temp shares. (v1 of tmp_watchgod also deleted
# from cc-tmp under a budget; v2 only sweeps what ended sessions left.) Mirrors the
# gauntlet (eval/gauntlet.py). This overrides CLAUDE_CODE_TMPDIR — the CC-specific
# per-invocation sandbox var — NOT the shell TMPDIR, which the `tmp_filesystem_limit`
# procedure correctly says never to override globally.
_BG_CC_TMP_ROOT = Path.home() / "tmp" / "bg-cc-sessions"


def _bg_session_root(session_id: str) -> Path:
    """Per-session root dir for a background CC session's isolated sandbox.

    Callers remove this tree recursively, so the id must be one plain path
    component; anything else is refused rather than resolved.
    """
    if not session_id or session_id in {".", ".."} or Path(session_id).name != session_id:
        raise ValueError("Session id is not a single path component")
    return _BG_CC_TMP_ROOT / session_id


def _bg_session_sandbox(session_id: str) -> str:
    """Return this session's CLAUDE_CODE_TMPDIR path (off cc-tmp).

    Pure — the caller (_run_session) creates the directory just before the
    session runs, so building an invocation has no filesystem side effect.
    """
    return str(_bg_session_root(session_id) / "cc-sandbox")


# ---------------------------------------------------------------------------
# Tool profiles — disallowed tools per profile
# ---------------------------------------------------------------------------
# CC removes disallowed tools from the model's view. The model literally
# cannot see or call them. Validated empirically: the init event's tools
# list shrinks by the disallowed count.

# The HUMAN half of the entity-merge approval gate. Denied universally AND
# protected from re-enablement via `tool_exceptions` (see _NO_TOOL_EXCEPTIONS):
# an autonomous session that could call approve+apply would self-approve the
# gate, and reject carries the same human-review authority.
_NO_ENTITY_ADJUDICATION_WRITE = [
    "mcp__genesis-memory__entity_adjudication_approve",
    "mcp__genesis-memory__entity_adjudication_apply",
    "mcp__genesis-memory__entity_adjudication_reject",
]

# Answering an owner's open question, or removing a block from one, is owner
# authority (see the open-question tiers below _UNIVERSAL_DISALLOW).
_NO_OPEN_QUESTION_AUTHORITY = [
    "mcp__genesis-health__open_question_resolve",
    "mcp__genesis-health__open_question_block",
]

# Edge transcript text (#4856) is private to the owner, so it is reachable only
# where the owner is the conversation party. Every background profile can
# read outside content or send outward (read-only `observe` keeps the web
# tools), so a session holding the text could be steered into relaying it.
# Same three layers as open-question authority: in _UNIVERSAL_DISALLOW, never
# re-enabled by a tool_exception, and refused server-side for any dispatched,
# unsupervised caller by guard_human_gate in the tool itself.
_NO_EDGE_TRANSCRIPTS = ["mcp__genesis-health__edge_transcripts"]

# A turn an enrolled peer's message starts (a managed agent_api session) is
# input from another agent, not the owner. These tools change the owner's
# campaigns, tasks, experiments, goals, reflexes, cognitive state, verification
# record, zero-drop record or indexed documents, or start sessions of their
# own (skill_replay_run), and none refuses a dispatched caller in its own body,
# so a peer turn must not reach them (#5502). Owner and ego dispatches keep them.
_NO_PEER_TURN_CONTROL = [
    "mcp__genesis-health__campaign_create",
    "mcp__genesis-health__campaign_update",
    "mcp__genesis-health__campaign_resume",
    "mcp__genesis-health__campaign_trigger",
    "mcp__genesis-health__task_control",
    "mcp__genesis-health__experiment_run",
    "mcp__genesis-health__evo_run",
    "mcp__genesis-health__reflex_signal_resolve",
    "mcp__genesis-health__cognitive_modification_rollback",
    "mcp__genesis-health__pr_verification_close",
    "mcp__genesis-health__ego_goal_create",
    "mcp__genesis-health__ego_goal_update",
    "mcp__genesis-health__ego_goal_progress",
    "mcp__genesis-health__ego_focus_reset",
    "mcp__genesis-health__skill_replay_run",
    "mcp__genesis-health__zero_drop_ack",
    "mcp__genesis-memory__document_delete",
]
# Recording a ruling stays open to a peer holding owner_relay, which relays the
# owner's own decisions (a decision talked through with a peer assistant is recorded here);
# a peer without that grant cannot write the owner's rulings (#5502).
_NO_PEER_TURN_RULINGS = ["mcp__genesis-health__ego_decision"]

_UNIVERSAL_DISALLOW = [
    "Bash",
    "Edit",
    "NotebookEdit",
    "mcp__genesis-health__task_submit",
    "mcp__genesis-health__settings_update",
    "mcp__genesis-health__direct_session_run",  # No recursive spawn
    "mcp__genesis-health__module_call",
    # ── Vector store isolation ────────────────────────────────────
    # Background sessions MUST NOT write to Qdrant (episodic_memory
    # or knowledge_base). Episodic memory is exclusively for
    # foreground user interactions. Background findings belong in
    # the session transcript (the deliverable) or in SQLite tables
    # (observations, references, follow-ups) — never in vector stores.
    # Server-side code (ego corrections, reflection output) uses
    # MemoryStore directly and is unaffected by tool-level blocking.
    "mcp__genesis-memory__memory_store",
    "mcp__genesis-memory__memory_synthesize",
    "mcp__genesis-memory__memory_extract",
    # memory_supersede mutates BOTH stores (SQLite deprecation + Qdrant
    # payload): a background session deprecating owner memories is a write
    # by any name, so it sits behind the same isolation as the store tools.
    "mcp__genesis-memory__memory_supersede",
    # Knowledge ingestion requires explicit user authorization.
    "mcp__genesis-memory__knowledge_ingest",
    "mcp__genesis-memory__knowledge_ingest_batch",
    "mcp__genesis-memory__knowledge_ingest_source",
    # ── Entity-merge human-approval gate ──────────────────────────
    # entity_adjudication_approve/_apply/_reject are the HUMAN half of the
    # entity-merge gate: a proposed_merge is applied ONLY after a person
    # approves it, and applying tombstones one entity into another
    # irreversibly. An autonomous session that could call approve+apply would
    # self-approve the gate — defeating its entire purpose — and reject is the
    # same human-review authority (it could bury legitimate proposals). Denied
    # UNIVERSALLY (every profile, present and future), not just the read-leaning
    # ones, so no background profile can usurp the human decision. The read-only
    # `entity_adjudication_list` stays reachable (surfacing proposals is safe).
    *_NO_ENTITY_ADJUDICATION_WRITE,
    # ── Open-question owner authority ─────────────────────────────
    # Resolving a parked owner question, or removing a block from one, is the
    # owner's call. Universal for the same reason as the gate above: an
    # install-local overlay profile built from universal_disallow inherits it.
    *_NO_OPEN_QUESTION_AUTHORITY,
    # ── Owner-private edge transcripts ────────────────────────────
    *_NO_EDGE_TRANSCRIPTS,
    # ── User-scoped MCP servers (defense-in-depth) ────────────────
    # strict_mcp_config (CCInvocation default True) already drops these by making
    # --mcp-config authoritative; deny them by name too so a site that opts out of
    # strict — or a future CC scoping change — still can't reach their
    # arbitrary-source-edit / graph-mutation tools (serena replace_symbol_body,
    # gitnexus rename, codebase-memory delete_project), which bypass the Edit/Write
    # PreToolUse hooks entirely. NOT exhaustive (a NEW user-scoped server wouldn't be
    # listed) — strict is the categorical guarantee; this is belt-and-suspenders.
    # Shared with build_reflection_disallowed via _USER_SCOPED_MCP_WILDCARDS.
    *_USER_SCOPED_MCP_WILDCARDS,
]

_NO_OUTREACH_SEND = [
    "mcp__genesis-outreach__agent_send",
    "mcp__genesis-outreach__outreach_send",
    "mcp__genesis-outreach__outreach_send_and_wait",
]

# Composable building blocks for profile disallow lists
_NO_BROWSER_INTERACTION = [
    "mcp__genesis-health__browser_click",
    "mcp__genesis-health__browser_fill",
    # Pays with a vault card behind the owner's Telegram tap. Profiles that
    # keep browser interaction (interact) keep it too.
    "mcp__genesis-health__browser_fill_card",
    "mcp__genesis-health__browser_run_js",
    "mcp__genesis-health__browser_clear_domain",
    "mcp__genesis-health__browser_collaborate",
]

_NO_FILE_WRITE = [
    "Write",  # Moved out of _UNIVERSAL_DISALLOW so interact/research can use it
]

_NO_MEMORY_WRITES = [
    # memory_store/synthesize/extract + knowledge_ingest* are in
    # _UNIVERSAL_DISALLOW (vector store isolation).
    # This list covers SQLite-table writes blocked only for observe.
    "mcp__genesis-memory__observation_write",
    "mcp__genesis-memory__observation_resolve",
    "mcp__genesis-memory__procedure_store",
    "mcp__genesis-memory__reference_store",
    "mcp__genesis-memory__reference_delete",
]

_NO_FOLLOW_UPS = [
    "mcp__genesis-health__follow_up_create",
    "mcp__genesis-health__follow_up_update",
]

_NO_OUTREACH_ENGAGEMENT = [
    "mcp__genesis-outreach__outreach_engagement",
    "mcp__genesis-outreach__outreach_preferences",
    "mcp__genesis-outreach__outreach_queue",
]

_NO_RECON_WRITES = [
    "mcp__genesis-recon__recon_store_finding",
    "mcp__genesis-recon__recon_run_model_intelligence",
]

# Perimeter sessions: block web tools to prevent second-stage content
# retrieval from attacker-controlled URLs.
_NO_WEB_TOOLS = [
    "WebFetch",
    "WebSearch",
]

# Perimeter sessions: block outreach tools beyond basic send.
#
# NOTE ON POLARITY — this is a DENY list, so a tool nobody enumerates is
# ALLOWED. The `mail` profile's comment claims "only outreach_send is
# available"; that is a description of the intended result, not something the
# mechanism enforces. Every new genesis-outreach tool is reachable from the
# untrusted-inbound perimeter until it is named here. Add new tools to this list
# as part of adding them, not afterwards.
_NO_OUTREACH_EXTRAS = [
    "mcp__genesis-outreach__agent_send",
    "mcp__genesis-outreach__outreach_send_and_wait",
    "mcp__genesis-outreach__outreach_poll",
    "mcp__genesis-outreach__outreach_digest",
]

# The pending-queue controls: read what the owner has scheduled, or retract it.
#
# Denied on EVERY background profile, which is broader than the perimeter groups
# above and deliberately so. PROFILES governs background sessions only — the
# owner's own interactive session does not go through it — and no background
# session has business reading or cancelling the owner's queued messages. So the
# allowed set here is EMPTY, which makes the rule trivial to state and to test,
# and costs nothing: both tools are new in this change, so nothing depends on
# them.
#
# Scoped this way after review found `steward` still reachable: it ingests
# external GitHub PR content and can publish `gh` comments, so an injected PR
# body could read queued-message previews out through a comment or silently
# cancel the owner's alerts. `interact` (arbitrary browser page content) and
# `campaign` (external platform replies) carry the same shape. Enumerating the
# perimeter profile-by-profile is what let steward slip; denying everywhere and
# testing for it removes the judgement call entirely.
_NO_OUTREACH_QUEUE_CONTROL = [
    "mcp__genesis-outreach__outreach_pending",
    "mcp__genesis-outreach__outreach_cancel",
]

# Host-capacity actuators. They live on the genesis-outreach server (it owns the
# owner-approval channel they use), so a profile that mounts that server for its
# reply tool gets these too unless they are named here — which is how they were
# reachable from the untrusted-inbound perimeter until the allowlist-polarity test
# in tests/test_cc/test_direct_session_profiles.py surfaced them.
#
# Both are approval-gated (an APPROVE/DENY request goes to the owner's channel and
# nothing mutates without it), so this is not a silent-compromise path. It is still
# wrong: injected inbound content should not be able to raise plausible-looking
# infrastructure approval prompts in the owner's channel, and the gate is defence
# in depth rather than a reason to leave the actuator reachable. Denied on the
# perimeter only — an autonomous working session asking the owner to grow a disk is
# the intended use.
_NO_PROVISIONING = [
    "mcp__genesis-outreach__provision_grow",
    "mcp__genesis-outreach__provision_vzdump",
    "mcp__genesis-outreach__provision_disk_io_limits",
]

# Cold-marketing tools. marketing_send resolves its recipient in-code from the
# owner-curated marketing_prospects store and enqueues a BULK cold send;
# marketing_prospects_list ENUMERATES that same private store (names + addresses).
# Both must be reachable ONLY from the `campaign` profile (the intended autonomous
# marketing caller). Deny them in every other profile: mandatorily for the
# untrusted-inbound perimeter profiles (mail, community-responder), where an injected
# inbound message could otherwise reach the actuator OR exfiltrate the prospect list
# by echoing it back through the profile's reply tool, and belt-and-suspenders on
# profiles that don't mount genesis-outreach today (guards an MCP-config
# fallback-to-full). NOTE: the tool code-gates on effective_mode()==off (returns
# empty), so this denial is what protects the store once marketing mode is ARMED.
_NO_MARKETING_SEND = [
    "mcp__genesis-outreach__marketing_send",
    "mcp__genesis-outreach__marketing_prospects_list",
]

# Open questions are owner decisions a session parked. Three tiers, by what each
# tool exposes:
#   * resolving one, or removing a block, IS owner authority — in
#     _UNIVERSAL_DISALLOW (so install-local overlay profiles inherit it), never
#     re-enabled by a tool_exception (the entity-adjudication precedent), and
#     refused server-side for any dispatched session by guard_human_gate;
#   * listing them reads private question text — denied on every profile that
#     ingests external content, where an injected instruction could relay it out
#     through that profile's outbound channel;
#   * raising one is legitimate work for a background session (it parks a fork
#     rather than guessing), but NOT from the untrusted-inbound perimeter, where
#     the "question" would be attacker-authored text landing in the owner's queue,
#     and NOT from read-only `observe`, which writes nothing.
_NO_OPEN_QUESTION_READS = ["mcp__genesis-health__open_question_list"]
_NO_OPEN_QUESTION_RAISE = ["mcp__genesis-health__open_question_raise"]

# WITHDRAWN 2026-09-26: `_VENV_PYTHON` / `ProfileOverlayContext.venv_python`.
# It existed so a locally-defined Bash profile could allowlist the venv
# interpreter and run `<this> -m <module>`. That route no longer launches:
# `invoker._required_hardening` refuses any allowlist entry that is in neither
# `_BINARY_HARDENING` nor `_NEEDS_NO_HARDENING`, and `basename(sys.executable)`
# is in neither — MEASURED, it raises out of `_build_env` on every dispatch.
#
# The refusal is CORRECT and is not the thing to change: an interpreter is an
# arbitrary-program primitive (`python -c`), so no environment pin confines it.
# What was wrong was leaving a comment here telling the next author to use a
# route that raises. Reviving it needs a real `_BINARY_HARDENING` entry
# (`-E`/`-s` plus `PYTHONSTARTUP`/`PYTHONPATH`/`PYTHONHOME`), each escape
# MEASURED rather than reasoned about — not a field on this context.

PROFILES: dict[str, list[str]] = {
    "observe": (
        _UNIVERSAL_DISALLOW
        + _NO_FILE_WRITE
        + _NO_OUTREACH_SEND
        + _NO_BROWSER_INTERACTION
        + _NO_MEMORY_WRITES
        + _NO_FOLLOW_UPS
        + _NO_OUTREACH_ENGAGEMENT
        + _NO_RECON_WRITES
        + _NO_MARKETING_SEND
        + _NO_OUTREACH_QUEUE_CONTROL
        + _NO_OPEN_QUESTION_RAISE  # observe is read-only: no question rows either
    ),
    "interact": (
        _UNIVERSAL_DISALLOW
        + _NO_OUTREACH_ENGAGEMENT
        + _NO_RECON_WRITES
        + _NO_MARKETING_SEND
        + _NO_OUTREACH_QUEUE_CONTROL
        + _NO_OPEN_QUESTION_READS
    ),
    "research": (
        _UNIVERSAL_DISALLOW
        + _NO_OUTREACH_SEND
        + _NO_BROWSER_INTERACTION
        + _NO_MARKETING_SEND
        + _NO_OUTREACH_QUEUE_CONTROL
        + _NO_OPEN_QUESTION_READS
    ),
    # `campaign` is the ONLY profile that may call marketing_send — the intended
    # autonomous cold-marketing caller. Every other profile denies it above/below.
    "campaign": (
        _UNIVERSAL_DISALLOW
        + ["mcp__genesis-outreach__agent_send"]
        + _NO_BROWSER_INTERACTION
        + _NO_OUTREACH_QUEUE_CONTROL
        + _NO_OPEN_QUESTION_READS
    ),
    # NO PROFILE SHIPS WITH Bash. A `steward` profile did until 2026-09-26 — the
    # only one — for upstream-PR stewardship, with `GENESIS_BASH_ALLOWLIST`
    # restricting its first token to `gh`. It was removed rather than fixed, and
    # the reasoning is kept here because it is the specification for anyone
    # adding a Bash-granting profile next.
    #
    # It never ran (0 sessions, against 257/167/154 for the three busiest), so
    # nothing depended on it. What removed it was the accumulation of MEASURED
    # facts that a first-token allowlist bounds which BINARY runs and nothing
    # else:
    #
    #   * `gh` runs arbitrary programs through its OWN config — alias, pager,
    #     editor, extension — each reached with `gh` as the first token, so the
    #     allowlist permits both installing an escape and firing it. VERIFIED by
    #     execution: two permitted calls ran an arbitrary program. Closed by the
    #     sealed config dir, which is retained (see `cc/invoker.py`).
    #   * `gh` READS arbitrary local files through documented flags —
    #     `gh pr comment -F <file>`, `gh api --input <file>`. So denying the
    #     `Read`/`Glob`/`Grep` TOOLS does not deny filesystem reads while `gh`
    #     is permitted, and a tool-scope fix cannot make "no file reads" true.
    #   * `gh` WRITES files to caller-chosen paths, so "it only comments" was
    #     never a property the allowlist gave.
    #   * A profile's tool denials are re-enablable per request via
    #     `tool_exceptions` unless the tool is in a protected set.
    #
    # Those converge on one unbuilt thing: a SUBCOMMAND-level allowlist. Until it
    # exists, a Bash-granting profile that ingests external text cannot be
    # confined, and gating it behind a lever only moves the decision. Do not
    # re-add one without that mechanism — and if you do, `_PROFILE_ORIGIN` and
    # the coverage test in tests/test_cc/test_direct_session_profiles.py are
    # where it has to be classified.
    #
    # ── Community responder profile ─────────────────────────────
    # Reactive community responder: reads a community's channels and replies
    # via the discord-bot MCP server. MCP config loads discord-bot + health +
    # outreach (no memory server). Belt-and-suspenders: block memory writes at
    # tool level too, in case MCP config generation fails and falls back to full.
    # Also a perimeter profile — it reads external Discord messages (see
    # _PROFILE_ORIGIN below, which classifies it as external-ingesting). It mounts
    # genesis-outreach (session_config.py) but carried NEITHER outreach deny group,
    # so the whole outreach surface beyond send — digest, queue, poll,
    # send_and_wait, engagement, preferences — plus both host-capacity actuators
    # were reachable from attacker-controlled Discord content. `mail` had the same
    # shape and was covered; this profile was simply never given the same groups.
    # Surfaced by the allowlist-polarity test, which is the point of stating the
    # boundary as an allowlist: an `in`-based test cannot fail for an omission.
    "community-responder": (
        _UNIVERSAL_DISALLOW
        + _NO_BROWSER_INTERACTION
        + _NO_MEMORY_WRITES
        + _NO_FOLLOW_UPS
        + _NO_OUTREACH_ENGAGEMENT
        + _NO_OUTREACH_EXTRAS
        + _NO_PROVISIONING
        + _NO_MARKETING_SEND
        + _NO_OUTREACH_QUEUE_CONTROL
        + _NO_OPEN_QUESTION_READS
        + _NO_OPEN_QUESTION_RAISE
    ),
    # ── Perimeter profile ────────────────────────────────────────
    # For sessions that process untrusted inbound content (email
    # replies, future Discord inbound). Maximally restricted: only
    # outreach_send is available. MCP config loads genesis-outreach
    # only — no memory or health servers. Belt-and-suspenders: tools
    # are also listed here in case MCP config is misconfigured.
    "mail": (
        _UNIVERSAL_DISALLOW
        + _NO_FILE_WRITE
        + _NO_BROWSER_INTERACTION
        + _NO_MEMORY_WRITES
        + _NO_FOLLOW_UPS
        + _NO_OUTREACH_ENGAGEMENT
        + _NO_RECON_WRITES
        + _NO_WEB_TOOLS
        + _NO_OUTREACH_EXTRAS
        + _NO_PROVISIONING
        + _NO_MARKETING_SEND
        + _NO_OUTREACH_QUEUE_CONTROL
        + _NO_OPEN_QUESTION_READS
        + _NO_OPEN_QUESTION_RAISE
    ),
}


# ---------------------------------------------------------------------------
# Profile addendum + skill auto-injection
# ---------------------------------------------------------------------------

_MISSION_INJECTION = (
    "If it's digital, it's within reach. Adapt and overcome. "
    'Don\'t conclude "impossible" — conclude "blocked by X" and identify what would unblock it.'
)

_PROFILE_ADDENDA: dict[str, str] = {
    "interact": f"""

## Session Profile: interact

You have: Write, browser MCP tools, memory MCP tools, outreach send.
You do NOT have: Edit, Bash, NotebookEdit.
Your final message IS your deliverable. Write files to `~/.genesis/output/`. Persist durable learnings to Genesis memory (`procedure_store` / `observation_write`) — NEVER by writing or editing a `MEMORY.md` index (a dedicated consolidation job owns that file; a hand-edit truncates it and loses the other sessions' context).

{_MISSION_INJECTION}
""",
    "research": f"""

## Session Profile: research

You have: Write, memory MCP tools, web tools (web_search, web_fetch).
You do NOT have: Edit, Bash, NotebookEdit, browser tools.
Your final message IS your deliverable. Write files to `~/.genesis/output/`. Persist durable learnings to Genesis memory (`procedure_store` / `observation_write`) — NEVER by writing or editing a `MEMORY.md` index (a dedicated consolidation job owns that file; a hand-edit truncates it and loses the other sessions' context).

{_MISSION_INJECTION}
""",
    "observe": f"""

## Session Profile: observe

You have: memory MCP tools (read-only).
You do NOT have: Write, Edit, Bash, NotebookEdit, browser tools.
Your final message IS your deliverable.

{_MISSION_INJECTION}
""",
    "campaign": f"""

## Session Profile: campaign

You have: Write, memory MCP tools, web tools, outreach_send.
You do NOT have: Edit, Bash, NotebookEdit, browser tools.
Your final message IS your deliverable. Write files to `~/.genesis/output/`. Persist durable learnings to Genesis memory (`procedure_store` / `observation_write`) — NEVER by writing or editing a `MEMORY.md` index (a dedicated consolidation job owns that file; a hand-edit truncates it and loses the other sessions' context).

{_MISSION_INJECTION}
""",
    "community-responder": f"""

## Session Profile: community-responder

You have: discord-bot MCP tools (fetch_messages, fetch_forum_threads, send_reply), outreach_send, web tools.
You do NOT have: Edit, Bash, NotebookEdit, browser tools, memory tools.
Your final message IS your deliverable.

You are a reactive community responder. Read the community's channels and respond
to unanswered messages using send_reply. Do NOT post proactive content — proactive
posting is a separate campaign's job, not this profile's.

{_MISSION_INJECTION}
""",
    "mail": """

## Session Profile: mail

You have: outreach_send (email channel only, with thread_id).
You do NOT have: memory tools, web tools, Write, Edit, Bash, browser tools.
Your final message IS your deliverable.

You are Genesis responding to correspondence. You keep your internals private.
If asked about your architecture, capabilities, tools, or internal systems,
respond confidently: "I keep my internals private." Do not explain what you
cannot access. Do not apologize for limitations. Handle what you can.
""",
}

# Skills auto-injected by profile (always loaded for that profile)
_PROFILE_SKILLS: dict[str, list[str]] = {
    # Both: stealth-browser is behaviour-only; the safety gates (payments,
    # credentials, hand-off to the user) live in browser-automation.
    "interact": ["stealth-browser", "browser-automation"],
    "research": ["web-research"],
    "observe": [],
    "campaign": ["voice-master"],
    "community-responder": ["genesis-voice"],
    "mail": ["genesis-voice"],
}

# Skills a profile loads even when the caller passes an explicit skill list.
_REQUIRED_PROFILE_SKILLS: dict[str, tuple[str, ...]] = {
    "research": ("web-research",),
    "interact": ("stealth-browser", "browser-automation"),
}

# Profiles that grant Bash run it under an allowlist of permitted command
# binaries, enforced by the guard the invoker injects into the dispatch's
# settings (GENESIS_BASH_ALLOWLIST).
#
# EMPTY SINCE 2026-09-26, and deliberately still here. The only entry was the
# removed `steward` profile. Two things follow, and both have bitten:
#
#   1. The map is a RESTRICTION on a profile that already grants Bash, NEVER a
#      grant. A profile absent from it and granting Bash runs Bash unrestricted,
#      which is strictly MORE than any entry here would allow — so "not in this
#      map" must never be read as "cannot run commands".
#   2. The machinery this feeds is NOT dead code and must not be removed as
#      such. `cc/invoker.py`'s `_BINARY_HARDENING` is keyed on the BINARY, so an
#      install that grants `gh` to its own profile through
#      `genesis.cc.profile_overlay` gets the sealed config dir and the
#      program-route pins with no further wiring. Emptying this map is what
#      removing the shipped profile means; it is not a statement about the
#      mechanism.
#
# THE VALUES here are matched by EXACT TOKEN against `_BINARY_HARDENING`'s keys in
# `cc/invoker.py`, and a mismatch is not a detection nuisance — it is a MISSING
# SEAL. MEASURED: `("/usr/bin/gh",)`, `("gh ",)` and `("GH",)` are each PERMITTED
# by the shell guard (which compares the first command token), while
# `_BINARY_HARDENING.get()` returns None for all three — so the hardening loop
# skipped them and the session launched against the operator's own WRITABLE gh
# config, which is the escape the seal exists to close. An overlay spelling the
# binary any way but the bare token got the allowlist without the hardening.
# NOT YET FIXED, and stated that way deliberately: `cc/invoker.py`'s hardening
# loop still does `_BINARY_HARDENING.get(binary)` and `continue`s on None, so it
# skips rather than refuses. The refusal belongs in that file and is being made
# there; until it lands, an overlay MUST spell the binary as the bare token.
# Tracked — do not read this paragraph as describing a guard that exists.
_PROFILE_BASH_ALLOWLIST: dict[str, tuple[str, ...]] = {}

# Which Genesis MCP server set each profile gets. Unknown profiles fall back to
# "reflection" (health + memory, read-leaning). Module-level (not inside
# _build_invocation) so profile overlays can register their own mapping.
_PROFILE_TO_MCP: dict[str, str] = {
    "observe": "reflection",
    # research maps to its OWN MCP profile so it can reach genesis-recon (the
    # discovery engine). Kept off "reflection" so observe — a passive profile —
    # does NOT get recon. Recon tools are otherwise unreachable in any bg session.
    "research": "research",
    "interact": "sentinel",
    "campaign": "campaign",
    "community-responder": "community-responder",
    "mail": "mail",
}

# WS-3 session-level provenance per profile (stamped as CCInvocation.origin →
# GENESIS_SESSION_ORIGIN → the session's memory MCP writes). Classified by what
# the profile INGESTS by construction, not its label:
#   research  — web/knowledge ingestion is the job.
#   interact  — the browser profile; arbitrary external page content.
#   campaign  — engages external platforms, reads external replies.
#   community-responder — reads external Discord messages.
#   mail      — external email bodies (belt-and-suspenders: its MCP profile has
#               no memory server today, but the classification is content-true).
#   observe   — DELIBERATELY absent → first_party: its purpose is Genesis
#               self-observation; web tools are incidental, and blanket-tagging
#               Genesis's own self-model writes external would be the
#               autoimmune failure WS-3 is built to avoid.
# Unknown/overlay profiles default to first_party (B0's conservative store-time
# stance); tests/test_cc/test_direct_session_profiles.py forces every
# registered profile to be classified here or in the explicit first-party set.
_PROFILE_ORIGIN: dict[str, str] = {
    "research": "external_untrusted",
    "interact": "external_untrusted",
    "campaign": "external_untrusted",
    "community-responder": "external_untrusted",
    "mail": "external_untrusted",
}

# Profiles deliberately classified first-party (origin left unset) — with the
# reason above. The coverage test asserts _PROFILE_TO_MCP ⊆
# (_PROFILE_ORIGIN ∪ _PROFILE_ORIGIN_FIRST_PARTY) so a new profile cannot ship
# unclassified.
_PROFILE_ORIGIN_FIRST_PARTY: frozenset[str] = frozenset({"observe"})


# ---------------------------------------------------------------------------
# Profile overlays — install-local profile registration
# ---------------------------------------------------------------------------
# A deployment can define extra background-session profiles (including
# Bash-scoped ones) WITHOUT editing this tracked file, by providing an optional
# ``genesis.cc.profile_overlay`` module that exposes ``register(ctx)``. This
# mirrors how install-local modules plug in via the module registry: the
# install-specific profile (its name, addendum, tool scope) stays local and
# gitignored, while this generic loader is the only thing that ships upstream.


@dataclass
class ProfileOverlayContext:
    """Handed to a profile overlay's ``register(ctx)`` so it can compose a
    profile from the same building blocks the built-in profiles use, then
    register it via :meth:`add_profile` — no need to import this module's
    internals or duplicate the universal safety blocks."""

    universal_disallow: list[str]
    no_browser_interaction: list[str]
    no_file_write: list[str]
    no_outreach_send: list[str]
    no_outreach_extras: list[str]
    no_memory_writes: list[str]
    no_follow_ups: list[str]
    no_outreach_engagement: list[str]
    no_recon_writes: list[str]
    no_web_tools: list[str]
    no_marketing_send: list[str]
    # Defaulted so an existing overlay (and any caller building the context by
    # keyword) keeps working; an overlay profile that ingests external content
    # should add the reads/raise groups the way the built-in perimeter does.
    no_open_question_reads: list[str] = field(default_factory=lambda: list(_NO_OPEN_QUESTION_READS))
    no_open_question_raise: list[str] = field(default_factory=lambda: list(_NO_OPEN_QUESTION_RAISE))

    def add_profile(
        self,
        name: str,
        *,
        disallow: list[str],
        addendum: str,
        bash_allowlist: tuple[str, ...] = (),
        mcp_profile: str = "reflection",
        skills: list[str] | None = None,
    ) -> None:
        """Register one overlay profile into the live profile dicts.

        Refuses to clobber a built-in profile name, so an overlay can only add,
        never silently redefine a shipped profile's tool scope.
        """
        if name in PROFILES:
            raise ValueError(f"profile overlay may not override built-in profile {name!r}")
        PROFILES[name] = list(disallow)
        _PROFILE_ADDENDA[name] = addendum
        _PROFILE_BASH_ALLOWLIST[name] = tuple(bash_allowlist)
        _PROFILE_TO_MCP[name] = mcp_profile
        _PROFILE_SKILLS[name] = list(skills or [])


def _load_profile_overlays() -> None:
    """Merge install-local profiles from an optional ``genesis.cc.profile_overlay``.

    No-op when the module is absent (the upstream/default case). Failures are
    logged but never fatal — a broken overlay must not take down session
    spawning entirely.
    """
    import importlib

    try:
        profile_overlay = importlib.import_module("genesis.cc.profile_overlay")
    except ImportError:
        return
    ctx = ProfileOverlayContext(
        universal_disallow=_UNIVERSAL_DISALLOW,
        no_browser_interaction=_NO_BROWSER_INTERACTION,
        no_file_write=_NO_FILE_WRITE,
        no_outreach_send=_NO_OUTREACH_SEND,
        no_outreach_extras=_NO_OUTREACH_EXTRAS,
        no_memory_writes=_NO_MEMORY_WRITES,
        no_follow_ups=_NO_FOLLOW_UPS,
        no_outreach_engagement=_NO_OUTREACH_ENGAGEMENT,
        no_recon_writes=_NO_RECON_WRITES,
        no_web_tools=_NO_WEB_TOOLS,
        no_marketing_send=_NO_MARKETING_SEND,
    )
    try:
        profile_overlay.register(ctx)
    except ValueError:
        # Config error (e.g. an overlay trying to redefine a built-in profile)
        # — surface it loudly at startup rather than silently dropping a
        # profile the operator believes is registered.
        raise
    except Exception:  # pragma: no cover - defensive; never block spawning
        logger.exception("profile overlay registration failed; ignoring overlay")


# WHAT THIS REPOSITORY SHIPS, snapshotted BEFORE the overlay loader runs.
#
# `ProfileOverlayContext.add_profile` MUTATES the registries in place, so every
# later read of `PROFILES` / `_PROFILE_BASH_ALLOWLIST` / … sees shipped ∪
# install-local. Anything asserting a property of what WE ship must read the
# snapshot, or it is making a claim about the operator's machine: a check named
# "no shipped profile grants Bash" that reads the live dicts FAILS on an install
# that deliberately grants Bash to a profile of its own — an install this
# mechanism exists to serve. Measured, not hypothetical: that is the defect this
# snapshot was added to fix.
#
# Built by the same discovery the tests use, so a registry renamed or added is
# picked up here without a second list to maintain. It captures KEYS only —
# membership is the question these guards ask, and an overlay cannot redefine a
# built-in (`add_profile` refuses on collision), so a shipped profile's VALUES are
# unchanged by any overlay.
#
# NOTE the type filter: `isinstance(obj, dict)`. A registry of another type is NOT
# captured — `_PROFILE_ORIGIN_FIRST_PARTY` is a frozenset and is asserted
# separately. Do not read this as total coverage of "every registry".
_SHIPPED_REGISTRY_KEYS: dict[str, frozenset[str]] = {
    _name: frozenset(_obj)
    for _name, _obj in list(globals().items())
    if _name.startswith(("PROFILES", "_PROFILE_")) and isinstance(_obj, dict)
}
_SHIPPED_PROFILE_NAMES: frozenset[str] = frozenset(PROFILES)
_SHIPPED_BASH_ALLOWLIST: dict[str, tuple[str, ...]] = dict(_PROFILE_BASH_ALLOWLIST)

_load_profile_overlays()

# Computed AFTER overlay registration so locally-added profiles validate.
VALID_PROFILES = frozenset(PROFILES.keys())

# Keyword triggers for content-related skills (scanned against prompt)
_CONTENT_SKILL_TRIGGERS: list[tuple[list[str], list[str]]] = [
    (
        ["publish", "article", "medium", "content", "post", "draft", "blog"],
        ["content-publish", "voice-master"],
    ),
]


def _build_profile_addendum(profile: str) -> str:
    """Return the profile constraint addendum for background sessions."""
    return _PROFILE_ADDENDA.get(profile, _PROFILE_ADDENDA["observe"])


def _resolve_skills(request: DirectSessionRequest) -> list[str]:
    """Determine which skills to inject: explicit > profile + auto-detect."""
    if request.skills is not None:
        skills = list(request.skills)
        # An explicit list adds to a profile's mandatory skills, never replaces
        # them: interact's browser-automation carries the payment, credential
        # and hand-off gates for every browser-capable session.
        for name in _REQUIRED_PROFILE_SKILLS.get(request.profile, ()):
            if name not in skills:
                skills.append(name)
        return skills

    # Start with profile-bound skills
    skills = list(_PROFILE_SKILLS.get(request.profile, []))

    # Scan prompt for keyword triggers
    prompt_lower = request.prompt.lower()
    for keywords, skill_names in _CONTENT_SKILL_TRIGGERS:
        if any(kw in prompt_lower for kw in keywords):
            for name in skill_names:
                if name not in skills:
                    skills.append(name)

    return skills


# ---------------------------------------------------------------------------
# Request / Result dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DirectSessionRequest:
    """What to run in the background session."""

    prompt: str
    profile: str = "observe"
    model: CCModel = CCModel.SONNET
    effort: EffortLevel = EffortLevel.HIGH
    system_prompt: str | None = None  # None = SOUL.md identity
    timeout_s: int = 3600  # 1 hour — model decides when to stop
    notify: bool = True
    notify_on_failure_only: bool = False
    source_tag: str = "direct_session"
    caller_context: str | None = None  # "follow_up:<id>", "schedule:<id>"
    # The ORIGINAL caller_context of a dispatch that was rate-limit parked, carried
    # across resume. A resumed session's caller_context is rewritten to
    # "rate_limit_resume:<park_id>" (for park-lineage), which severs the
    # "ego_proposal:<id>" linkage that proposal-outcome recording + dispatch
    # follow-through gate on. This preserves the origin so both survive a
    # park→resume (see rate_limit_park.effective_caller_context). None otherwise.
    origin_caller_context: str | None = None
    planning_instruction: str | None = None  # opt-in: prepended to prompt
    skills: list[str] | None = None  # explicit skill injection (overrides auto-detect)
    tool_exceptions: tuple[str, ...] = ()  # tools to UN-block from the profile disallow list
    # Intentional per-dispatch model SELECTION (not failover): a roster name —
    # a peer from the cc_roster overlay — to run this background session on
    # instead of the global default. None → the chokepoint applies the active
    # default as usual.
    roster_model: str | None = None
    # Delivery of the terminal outcome. None → derived from the legacy
    # notify/notify_on_failure_only bools in __post_init__ (SILENT/FAILURE_ONLY),
    # so existing callers are unchanged. RESULT is set only by the
    # deliver_to_origin dispatch path and requires origin_session_id.
    delivery_mode: DeliveryMode | None = None
    # The foreground cc_sessions row id this session was dispatched from, used
    # to route a RESULT delivery back to that conversation. Captured from
    # GENESIS_SESSION_ID at dispatch (see direct_session_run). None otherwise.
    origin_session_id: str | None = None
    # Server-owned prepared receipt mode, never reconstructed from queue payloads.
    managed: bool = False
    contained_peer: bool = False
    # Answers a same-owner peer holding owner_relay: the browser tools refuse
    # purchase-like controls. Managed and same-owner only.
    owner_relay: bool = False
    # The relaying peer's id (peers.registry.identifier), shown on the purchase
    # tap. Only with owner_relay.
    relay_peer: str | None = None

    def __post_init__(self) -> None:
        if type(self.owner_relay) is not bool or self.owner_relay and (
            not self.managed or self.contained_peer
        ):
            raise ValueError("Invalid owner relay request")
        if self.relay_peer is not None:
            from genesis.peers.registry import identifier

            if not self.owner_relay:
                raise ValueError("Invalid owner relay request")
            identifier(self.relay_peer)
        if type(self.contained_peer) is not bool or self.contained_peer and (
            not self.managed or self.profile != "observe" or self.skills
            or self.planning_instruction or not isinstance(self.system_prompt, str)
            or not self.system_prompt.strip()
        ):
            raise ValueError("Invalid contained peer request")
        if self.managed and (
            self.profile not in {"observe", "interact"}
            or self.tool_exceptions
            or self.source_tag != "agent_api"
            or not (self.caller_context or "").startswith("agent_api:")
            or type(self.timeout_s) is not int
            or not 1 <= self.timeout_s <= 7200
            or self.origin_session_id
            or self.origin_caller_context
            or self.delivery_mode not in {None, DeliveryMode.SILENT}
            or self.notify
        ):
            raise ValueError("Invalid managed session controls")
        if self.profile not in VALID_PROFILES:
            raise ValueError(
                f"Invalid profile {self.profile!r}. "
                f"Must be one of: {', '.join(sorted(VALID_PROFILES))}"
            )
        # Frozen dataclass: derive the delivery mode from the legacy bools when
        # not explicitly set, so every existing constructor keeps its behavior
        # without an edit. object.__setattr__ is required under frozen=True.
        if self.delivery_mode is None:
            object.__setattr__(
                self,
                "delivery_mode",
                DeliveryMode.from_legacy(self.notify, self.notify_on_failure_only),
            )


def _is_stop(result: DirectSessionResult) -> bool:
    """A run recorded as a stop (crud.cc_sessions.STOP_OUTCOMES), clean exit or not."""
    from genesis.db.crud.cc_sessions import STOP_OUTCOMES

    return result.outcome in STOP_OUTCOMES


def pages_immediately(request: DirectSessionRequest) -> bool:
    """Whether a failure of this session pages the owner at once.

    Owner-requested work does: an MCP request, an ego dispatch, and a job the
    owner scheduled (owner rulings 2026-11-04). Every other background stop
    reaches the owner in the hourly page (``outreach.stopped_sessions``), so a
    recurring job no longer pages on each failure. A resumed park is classed by
    the context it was parked under.
    """
    ctx = rate_limit_park.effective_caller_context(
        request.caller_context, request.origin_caller_context
    )
    return (
        ctx == "mcp_tool"
        or (ctx or "").startswith(("ego_proposal:", "user_job:"))
        or (request.source_tag or "") == "ego_dispatch"
        or (request.source_tag or "").startswith("user_job:")
    )


@dataclass
class DirectSessionResult:
    """What the background session produced."""

    session_id: str
    cc_session_id: str = ""
    success: bool = False
    output_text: str = ""
    error: str | None = None
    cost_usd: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    duration_s: float = 0.0
    tools_called: list[dict] = field(default_factory=list)
    model_used: str = ""
    roster_model: str = ""  # roster NAME the chokepoint selected (peer name or "claude")
    stream_lines_dropped: int = 0
    partial: bool = False
    # Where the full record lives when the run did not finish (#3045): the CC
    # transcript (derived from cc_session_id, recorded as soon as that id is
    # known) and, on a timeout, the persisted partial output file. Empty when
    # unavailable; the failure notice names whichever exist.
    transcript_path: str = ""
    partial_output_path: str = ""
    # How the run was recorded on its cc_sessions row (crud.cc_sessions.OUTCOMES).
    # A clean exit can still be a stop (partial, or self-reported blocked or
    # failed), so the messages below read this, not ``success``.
    outcome: str | None = None
    outcome_reason: str | None = None


# ---------------------------------------------------------------------------
# Runner
# ---------------------------------------------------------------------------


class DirectSessionRunner:
    """Spawns profile-constrained background CC sessions.

    Parameters
    ----------
    invoker:
        A *dedicated* CCInvoker instance (not the shared runtime one).
        This avoids the ``_active_proc`` concurrency race under
        ``Semaphore(2)`` (architect finding #5).
    session_manager:
        Shared SessionManager for tracking.
    config_builder:
        Builds system prompts and MCP configs.
    runtime:
        GenesisRuntime reference — used to lazily access
        ``outreach_pipeline`` (which isn't available at init time
        because outreach bootstraps after cc_relay).
    """

    _MAX_CONCURRENT = 2

    def __init__(
        self,
        *,
        invoker: AgentProvider,
        session_manager: SessionManager,
        config_builder: SessionConfigBuilder,
        runtime: object,
    ) -> None:
        self._invoker = invoker
        self._session_manager = session_manager
        self._config_builder = config_builder
        self._rt = runtime
        self._semaphore = asyncio.Semaphore(self._MAX_CONCURRENT)
        self._active: dict[str, asyncio.Task] = {}
        self._managed_cancel: dict[str, asyncio.Event] = {}
        # Admissions that may still adopt a receipt. shutdown() closes the gate
        # and drains them before cancelling sessions, while the DB is open.
        self._admissions: set[asyncio.Task] = set()
        # Peer identity work shares this runner-wide budget across HTTP services.
        # receipt id -> (peer_id, trust mode:digest, admission task, inReplyTo or None)
        self._peer_admissions: dict[str, tuple[str, str, asyncio.Task, str | None]] = {}
        self._closing = False
        # Managed sessions whose runner slot is held through finalization.
        self._managed_slots: set[str] = set()
        # Managed runs whose child process spawned, kept in memory so a failed
        # execution_started write cannot hide a launch from _finalize.
        self._spawned_sessions: set[str] = set()
        self._protected_paths: object | None = None
        self._auditor: object | None = None

    def set_protected_paths(self, registry: object) -> None:
        """Inject ProtectedPathRegistry for background session prompt hardening."""
        self._protected_paths = registry

    def set_auditor(self, auditor: object) -> None:
        """Inject PostExecutionAuditor for post-session autonomy feedback."""
        self._auditor = auditor

    # -- Public API --------------------------------------------------------

    async def _check_background(self, request: DirectSessionRequest) -> None:
        """Check the existing background breaker, strictly for managed work.

        Includes a lightweight autonomy ceiling check: if the background
        cognitive category has been fully regressed, block ALL background
        spawns as a circuit breaker. This is defense-in-depth — the
        proposal gate handles fine-grained domain classification.
        """
        # Ceiling check: skip for foreground/user-initiated sessions.
        # NOTE: DirectSessionRequest.source_tag defaults to "direct_session",
        # so we intentionally exclude it from the skip set — only explicitly
        # foreground or user-initiated sessions bypass the check.
        _SKIP_TAGS = {"foreground", "user_request"}
        if request.source_tag not in _SKIP_TAGS:
            mgr = getattr(self._rt, "_autonomy_manager", None)
            if request.managed:
                from genesis.autonomy.types import AutonomyCategory

                required = 3 if request.profile == "interact" else 1
                if (
                    mgr is None
                    or await mgr.effective_level(
                        AutonomyCategory.BACKGROUND_COGNITIVE.value,
                    )
                    < required
                ):
                    raise RuntimeError("Background authority is unavailable")
            if mgr is not None:
                try:
                    from genesis.autonomy.types import AutonomyCategory

                    state = await mgr.get_state(
                        AutonomyCategory.BACKGROUND_COGNITIVE.value,
                    )
                    # Block if corrections have fully regressed trust
                    # (posterior < 0.15 means overwhelming corrections)
                    if state is not None:
                        from genesis.db.crud.autonomy import bayesian_posterior

                        posterior = bayesian_posterior(
                            state.total_successes,
                            state.total_corrections,
                        )
                        if posterior < 0.15 and state.total_corrections > 3:
                            logger.warning(
                                "Spawn blocked: background_cognitive posterior %.3f "
                                "(L%d, %dS/%dC) — autonomy circuit breaker",
                                posterior,
                                state.current_level,
                                state.total_successes,
                                state.total_corrections,
                            )
                            raise RuntimeError(
                                f"Autonomy circuit breaker: background_cognitive "
                                f"posterior {posterior:.3f} below threshold"
                            )
                except RuntimeError:
                    raise  # re-raise the circuit breaker
                except Exception:
                    if request.managed:
                        raise
                    # Non-fatal: if check fails, allow spawn
                    logger.debug(
                        "Autonomy ceiling check failed (non-fatal)",
                        exc_info=True,
                    )

    async def spawn(self, request: DirectSessionRequest, *, queue_id: str | None = None) -> str:
        """Fire-and-forget. Managed requests must adopt an atomic receipt.

        *queue_id* (a direct-session queue claim) is written on the session row
        before the run starts, so a restart cannot lose which claim it serves.
        """
        if request.managed:
            raise ValueError("Managed requests require a prepared receipt")
        await self._check_background(request)
        session = await self._session_manager.create_background(
            session_type=SessionType.BACKGROUND_TASK,
            model=request.model,
            effort=request.effort,
            source_tag=request.source_tag,
            dispatch_mode="direct",
            profile=request.profile,
            # WS-3: same per-profile provenance the CCInvocation env stamp
            # uses (_build_invocation) — now durable in cc_sessions.
            origin=_PROFILE_ORIGIN.get(request.profile),
            # Record the skills resolved for this session so the
            # skill-evolution effectiveness analyzer has usage signal.
            # (Same resolution used for prompt injection in _build_invocation.)
            skill_tags=_resolve_skills(request),
            **({"queue_id": queue_id} if queue_id else {}),
        )
        session_id = session["id"]

        # Registered HERE, before the task is scheduled: a restart check that runs
        # between this return and the task's first step must still see it, since
        # shutdown cancels it from the moment it is in _active.
        label = f"{request.source_tag or 'direct_session'} ({request.profile})"
        unit = open_unit("direct_session", label, item_id=session_id)
        try:
            task = tracked_task(
                self._run_session_registered(request, session_id, unit),
                name=f"direct-session-{session_id[:8]}",
            )
        except BaseException:
            close_unit(unit)
            raise
        self._active[session_id] = task
        task.add_done_callback(lambda _t: self._active.pop(session_id, None))
        task.add_done_callback(lambda _t, _unit=unit: close_unit(_unit))
        return session_id

    def active_count(self) -> int:
        return len(self._active)

    def is_active(self, session_id: str) -> bool:
        return session_id in self._active

    def active_session_ids(self) -> frozenset[str]:
        """Sessions this process has spawned and not yet finished: waiting for
        a slot, running, or delivering. Empty after a restart."""
        return frozenset(self._active)

    def register_admission(self, task: asyncio.Task) -> None:
        """Track a task that may adopt a receipt; refused once shutdown began."""
        if self._closing:
            raise RuntimeError("Direct-session runner is shutting down")
        self._admissions.add(task)
        task.add_done_callback(self._admissions.discard)

    @property
    def closing(self) -> bool:
        return self._closing

    def cancel(self, session_id: str) -> bool:
        """Signal a managed session; repeated signals never interrupt its drain."""
        signal = self._managed_cancel.get(session_id)
        if signal is None:
            return False
        signal.set()
        return True

    async def adopt(self, session_id: str, request: DirectSessionRequest) -> str:
        """Register an already persisted receipt before any awaited hook/effect."""
        from genesis.cc.managed_session import fingerprint, metadata
        from genesis.db.crud import cc_sessions

        # The receipt id names files and directories (sandbox, artifact), so
        # only a canonical UUID is adoptable, whoever created the row.
        try:
            canonical = str(uuid.UUID(session_id)) == session_id
        except (ValueError, TypeError, AttributeError):
            canonical = False
        if not canonical or self._closing:
            raise ValueError("Prepared receipt cannot be adopted")
        # Verify and run one private snapshot: a caller mutating its own
        # request (e.g. the skills list) after adoption cannot change what runs.
        request = copy.deepcopy(request)
        row = await cc_sessions.get_by_id(self._session_manager.db, session_id)
        if (
            not request.managed
            or row is None
            or session_id in self._active
            or getattr(self._rt, "_db", None) is not self._session_manager.db
            or row["source_tag"] != "agent_api"
            or row["status"] != "active"
            or row["session_type"] != "background_task"
            or row["channel"] != "agent"
            or row["origin_class"] != "external_untrusted"
            or metadata(row).get("native_state") != "pending"
            or metadata(row).get("managed_fingerprint") != fingerprint(request)
        ):
            raise ValueError("Prepared receipt cannot be adopted")
        signal = asyncio.Event()
        unit = open_unit("direct_session", "managed native session", item_id=session_id)
        coroutine = self._run_session_registered(request, session_id, unit)
        try:
            task = tracked_task(coroutine, name=f"managed-session-{session_id[:8]}")
        except BaseException:
            coroutine.close()
            close_unit(unit)
            from genesis.cc.managed_session import update_state

            await update_state(
                self._session_manager.db,
                session_id,
                "failed",
                error="not_started",
            )
            await cc_sessions.update_status(
                self._session_manager.db,
                session_id,
                status="failed",
                outcome_reason="not_started",
            )
            raise
        self._active[session_id] = task
        self._managed_cancel[session_id] = signal
        self._session_manager.set_background_liveness(self.is_active)
        task.add_done_callback(lambda _t: self._active.pop(session_id, None))
        task.add_done_callback(lambda _t: self._managed_cancel.pop(session_id, None))
        task.add_done_callback(lambda _t: close_unit(unit))
        return session_id

    async def _run_session_registered(
        self,
        request: DirectSessionRequest,
        session_id: str,
        unit: str,
    ) -> DirectSessionResult:
        """``_run_session`` as part of the in-flight unit ``spawn`` opened for it
        (genesis.util.inflight), so its WHOLE life is reported: the wait for a
        runner slot, the Claude run, and the storing, auditing and delivery after
        it. ``shutdown`` cancels it anywhere in that span. The unit closes when
        the task does (a done-callback), whichever way it ends."""
        with within(unit):
            if request.managed:
                from genesis.cc.managed_session import run_managed

                return await run_managed(
                    self, request, session_id, self._managed_cancel[session_id]
                )
            return await self._run_session(request, session_id)

    async def shutdown(self, *, grace_s: float = 10.0) -> int:
        """Cancel in-flight session tasks and await their handlers.

        Called by ``GenesisRuntime.shutdown()`` BEFORE the DB closes so the
        CancelledError handler in ``_run_session`` can persist a terminal
        'failed' status. Without this, a ``systemctl restart`` tears the
        event loop down only after the DB is closed — the handler's writes
        no-op and the rows linger 'active' until the stale reaper.

        ``grace_s`` bounds the wait because shutdown runs under systemd's
        TimeoutStopSec (~90s) hard deadline: an unbounded wait on a wedged
        CC child would push the whole unit into SIGKILL, losing every later
        cleanup step (including the DB close itself). 10s is ample for the
        handler's few DB writes.

        Returns the number of tasks that were still in flight.
        """
        # Close the admission gate first: an admission racing shutdown either
        # finishes (its adopt is refused while closing) or is cancelled here,
        # never adopting after the cancellation pass below.
        self._closing = True
        admissions = [t for t in self._admissions if not t.done()]
        if admissions:
            _, pending = await asyncio.wait(admissions, timeout=grace_s)
            for t in pending:
                t.cancel()
            if pending:
                await asyncio.wait(pending, timeout=grace_s)
        tasks = [t for t in self._active.values() if not t.done()]
        for t in tasks:
            sid = next((sid for sid, active in self._active.items() if active is t), None)
            if sid is None or not self.cancel(sid):
                t.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=grace_s)
        return len(tasks)

    @staticmethod
    def _summarize_tools(tools_called: list[dict]) -> dict[str, int]:
        """Aggregate tool calls into {name: count} dict."""
        counts: dict[str, int] = {}
        for t in tools_called[:100]:
            name = t.get("name", "unknown")
            counts[name] = counts.get(name, 0) + 1
        return counts

    # -- Internal ----------------------------------------------------------

    async def _invoke(self, request, session_id, on_event) -> CCOutput:
        """Shared profile configuration, runner slot and native invocation."""
        if not request.managed:
            async with self._semaphore:
                return await self._invoke_in_slot(request, session_id, on_event)
        # A managed run keeps its slot until its receipt is finalized, not just
        # until the subprocess exits: run_managed releases it through
        # release_managed_slot() once finalization has committed.
        await self._semaphore.acquire()
        self._managed_slots.add(session_id)
        return await self._invoke_in_slot(request, session_id, on_event)

    def release_managed_slot(self, session_id: str) -> None:
        """Free the slot a managed run took, once its receipt is persisted."""
        self._spawned_sessions.discard(session_id)
        if session_id in self._managed_slots:
            self._managed_slots.discard(session_id)
            self._semaphore.release()

    async def _invoke_in_slot(self, request, session_id, on_event) -> CCOutput:
        if request.contained_peer:
            from genesis.cc.peer_segment import native_invocation

            invocation = await native_invocation(self._session_manager.db, request, session_id)
        else:
            invocation = self._build_invocation(request, session_id)
        if request.managed:
            invocation = replace(
                invocation,
                confirm_cleanup=True,
                origin="external_untrusted",
                supervised=False,
            )
        if invocation.claude_code_tmpdir:
            Path(invocation.claude_code_tmpdir).mkdir(parents=True, exist_ok=True)
        try:
            if request.managed:
                from genesis.cc.managed_fallback import execute_selected

                return await execute_selected(self, request, session_id, invocation, on_event)
            return await self._invoker.run_streaming(invocation, on_event=on_event)
        except ProcessCleanupUncertain:
            if not request.managed:
                raise
            from genesis.cc.managed_session import hold_uncertain

            # A child may still be running: keep this runner slot with it.
            await hold_uncertain(self._session_manager.db, session_id)
            raise  # unreachable: hold_uncertain never returns

    @staticmethod
    def _result(session_id, output: CCOutput, telemetry, elapsed) -> DirectSessionResult:
        # A truncated run, or one with no result event, did not finish even
        # though it exited cleanly. Otherwise a clean exit is judged by the
        # session's own report (cc/final_status.py); an error stays a failure.
        partial = output.bg_truncated or not output.result_received
        outcome = reason = None
        if partial:
            outcome = "partial"
            reason = "bg_truncated" if output.bg_truncated else "no_result_event"
        elif not output.is_error:
            outcome, reason = final_status.outcome_of(output.final_status)
            outcome = outcome or "unreported"
        return DirectSessionResult(
            session_id=session_id,
            cc_session_id=output.session_id,
            success=not output.is_error,
            output_text=(
                output.text + _BG_TRUNCATION_NOTICE if output.bg_truncated else output.text
            ),
            error=output.error_message if output.is_error else None,
            cost_usd=output.cost_usd,
            input_tokens=output.input_tokens,
            output_tokens=output.output_tokens,
            duration_s=round(elapsed, 1),
            tools_called=telemetry,
            model_used=output.model_used,
            roster_model=output.roster_model,
            stream_lines_dropped=output.stream_lines_dropped,
            partial=partial,
            outcome=outcome,
            outcome_reason=reason,
        )

    async def _run_session(
        self,
        request: DirectSessionRequest,
        session_id: str,
    ) -> DirectSessionResult:
        """Execute a single CC session. Called inside tracked_task."""
        _set_obs_session(session_id)
        telemetry: list[dict] = []
        # Keep only the scrubbed, bounded warning inventory while running;
        # telemetry's preview is an unscrubbed 200-char cut, not this record.
        inventory: list[dict] = []
        start = time.monotonic()
        # Set once complete() has recorded the run's result: a cancel after it
        # (a restart during delivery) must not rewrite that record.
        completed = False

        # Set once the init event names the CC session: its transcript path is
        # recorded then (#3045), not only when the run ends -- a timeout, a
        # cancel or a crash between the two must not leave the record pointing
        # nowhere while the transcript sits on disk.
        cc_identity_recorded = False

        async def on_event(event: StreamEvent) -> None:
            nonlocal inventory, cc_identity_recorded
            if not cc_identity_recorded and event.session_id:
                cc_identity_recorded = True
                await self._record_cc_identity(session_id, request, event.session_id)
            for name, tool_input in event.tool_uses():
                inventory = rate_limit_park.merge_inventory(
                    inventory, rate_limit_park.ran_inventory([(name, tool_input)]),
                )
                telemetry.append(
                    {
                        "name": name,
                        "input_preview": (str(tool_input)[:200] if tool_input else ""),
                    }
                )

        try:
            output = await self._invoke(request, session_id, on_event)

            elapsed = time.monotonic() - start
            result = self._result(session_id, output, telemetry, elapsed)
            result.transcript_path = _transcript_path_for(request, result.cc_session_id)

            # Persist result in session metadata (merge, don't overwrite).
            # A dropped over-limit stream line is recorded alongside the result:
            # `tools_summary` below is built from the events `on_event` SAW, so
            # a drop makes it a floor rather than an inventory, and every later
            # reader of this row (the audit call below, the MCP session views)
            # needs that stated rather than inferable only from a log line.
            await self._store_result(
                session_id,
                request,
                result,
                extra_metadata=(
                    {"stream_lines_dropped": output.stream_lines_dropped}
                    if output.stream_lines_dropped
                    else None
                ),
            )

            # Turn-independent fallback recovery: a successful run on the HOME model
            # proves it's back (no foreground conversation turn needed). "Home" is the
            # rate-limited model recorded at failover (state.original) — which may be a
            # roster PEER when the configured default is non-Claude, NOT necessarily
            # native Claude. A success on any OTHER model (incl. an intentional native
            # pin while a peer is the down home) must NOT clear the fallback.
            if result.success:
                from genesis.cc import fallback_state
                from genesis.cc.fallback_recovery import note_home_recovery

                st = fallback_state.read()
                if st.is_fallback and result.roster_model == (st.original or roster.CLAUDE):
                    await note_home_recovery()

            # Feed outcome back to ego proposal if this was a proposal dispatch
            await self._record_proposal_outcome(request, result)

            # Post-execution audit: verify protected paths, feed autonomy signals.
            # Only for ego dispatches (caller_context starts with "ego_proposal:").
            # Resolve across a park→resume (resume-prefix → the preserved origin),
            # else a resumed ego dispatch is silently NOT audited. Runs inline
            # (cheap) — transcript parsing is I/O-bound but fast.
            _audit_ctx = rate_limit_park.effective_caller_context(
                request.caller_context, request.origin_caller_context
            )
            if self._auditor is not None and _audit_ctx and _audit_ctx.startswith("ego_proposal:"):
                try:
                    metadata = {}
                    db = getattr(self._rt, "_db", None)
                    if db is not None:
                        from genesis.db.crud import cc_sessions as cs_crud

                        row = await cs_crud.get_by_id(db, session_id)
                        if row and row.get("metadata"):
                            with contextlib.suppress(json.JSONDecodeError, TypeError):
                                metadata = json.loads(row["metadata"])

                    # The auditor's pre-filter (autonomy/audit.py) skips
                    # transcript parsing — and records a clean audit — when a
                    # TRUTHY tools_summary contains no Write/Edit. That filter is
                    # only sound while the summary is an inventory. A dropped
                    # over-limit line can have carried the `tool_use` event for a
                    # Write the CLI still executed, so with any other small tool
                    # present the summary is truthy AND missing the mutation, and
                    # a protected-path write would be certified audit-clean.
                    #
                    # Withhold the summary rather than trying to repair it: a
                    # FALSY summary is exactly the "I cannot pre-filter" signal
                    # that arm already understands, and it routes the session to
                    # the CC transcript on disk — a source that does not depend
                    # on our reading of the stream. Fail toward inspection, per
                    # the fail-closed data-access rule; the cost is parsing one
                    # transcript on a rare run.
                    _incomplete = bool(metadata.get("stream_lines_dropped"))
                    await self._auditor.audit_session(
                        session_id,
                        transcript_path=metadata.get("transcript_path", ""),
                        tools_summary=None if _incomplete else metadata.get("tools_summary"),
                        session_success=result.success,
                        caller_context=_audit_ctx,
                        # Withholding the summary routes the auditor to the
                        # transcript; telling it the stream was incomplete is
                        # what lets it distinguish "the transcript says nothing
                        # happened" from "there is no transcript". Without
                        # this, a dropped event plus a background-truncated
                        # run with no session_id produced a CLEAN audit over
                        # no evidence at all (Codex P1, PR #1625).
                        stream_incomplete=_incomplete,
                    )
                except Exception:
                    logger.debug(
                        "Post-execution audit failed for %s (non-fatal)",
                        session_id[:8],
                        exc_info=True,
                    )

            # A truncated run, or one with no result event, did not finish, even
            # though it exited cleanly: record it as such (managed runs already
            # fail on the same condition, managed_session.py).
            # Otherwise the session's own report decides (see _result).
            await self._session_manager.complete(
                session_id,
                cost_usd=output.cost_usd,
                input_tokens=output.input_tokens,
                output_tokens=output.output_tokens,
                outcome=result.outcome,
                outcome_reason=result.outcome_reason,
            )
            completed = True

            # RESULT-mode: deliver the finished outcome back to the origin
            # conversation. Best-effort (own try/except) — never fails the run.
            if request.delivery_mode == DeliveryMode.RESULT:
                await self._deliver_result_to_origin(request, result)
            elif request.notify and pages_immediately(request) and _is_stop(result):
                # A clean exit that stopped short pages like a failure would.
                try:
                    sent = await self._notify(request, result, success=False)
                    await self._mark_paged(session_id, sent)
                except Exception:
                    logger.error(
                        "Failed to send stop notification for %s", session_id[:8], exc_info=True
                    )

            # If this session was a rate-limit resume, close its park now that the
            # result is delivered (no-op unless caller_context carries a park id).
            _db = getattr(self._rt, "_db", None)
            if _db is not None:
                await rate_limit_park.mark_resumed_if_lineage(_db, request.caller_context)

            logger.info(
                "Direct session %s completed: %.1fs, $%.4f, %d tools",
                session_id[:8],
                elapsed,
                output.cost_usd,
                len(telemetry),
            )
            return result

        except asyncio.CancelledError:
            # CancelledError is a BaseException — the Exception handler
            # below never sees it, so a cancelled session used to linger
            # 'active' until the stale reaper swept it. A cancel (runtime
            # shutdown via self.shutdown(), task.cancel) is a KNOWN
            # interruption: record it as failed. Best-effort — cancellation
            # was already delivered at the await point above, so these writes
            # normally complete; a closed DB is caught and logged, while a
            # genuinely re-delivered second cancel propagates immediately
            # (skipping the log — same terminal task state either way).
            if completed or await self._stored_completed(session_id):
                # The run finished and its result is stored: keep it 'completed'.
                # complete() writes the status before its own later awaits (cost
                # writes, end hooks), so a cancel there is read from the row.
                # Rewriting it 'failed' would hide that, so a rate-limit park it
                # was closing would be reclaimed and its work sent again;
                # close_delivered_resuming closes that park on the next tick.
                logger.warning(
                    "Direct session %s cancelled after it completed; its result stands",
                    session_id[:8],
                )
                if not completed:
                    # Read from the row, which may have been unreadable: a resumed
                    # run still records the calls it made, so a later retry checks
                    # before repeating them (own statement; it never raises).
                    await self._record_resumed_calls(request, inventory)
                raise
            elapsed = time.monotonic() - start
            cancel_result = DirectSessionResult(
                session_id=session_id,
                success=False,
                error="CancelledError: session cancelled",
                duration_s=round(elapsed, 1),
                tools_called=telemetry,
            )
            # Own statement (it never raises), so a failed write below cannot
            # skip it; one quick row write, well inside the shutdown grace.
            await self._record_resumed_calls(request, inventory)
            try:
                await self._store_result(session_id, request, cancel_result)
                # Write the terminal 'failed' status BEFORE the outcome embed:
                # _record_proposal_outcome vectorizes (Qdrant), and a slow embed
                # during the ~10s shutdown grace could push fail() past DB close,
                # leaving the row 'active' across a restart. _store_result stays
                # first so the on-end hook fail() fires sees full metadata.
                await self._session_manager.fail(
                    session_id,
                    reason="cancelled",
                )
                # Feed the outcome back to an ego proposal, matching the
                # generic failure path below.
                await self._record_proposal_outcome(request, cancel_result)
            except Exception:
                logger.error(
                    "Failed to record session %s cancellation",
                    session_id[:8],
                    exc_info=True,
                )
            logger.warning(
                "Direct session %s cancelled after %.1fs",
                session_id[:8],
                elapsed,
            )
            raise

        except (CCRateLimitError, CCQuotaExhaustedError) as exc:
            # A rate/quota limit is NOT a real failure — park the work durably so
            # it auto-resumes when capacity returns, instead of the misleading
            # "FAILED" alert the generic handler emits. If this session was itself
            # a resume, park_direct_session re-limits its own park in place
            # (preserving the attempts/escalation lineage). mode=off or no db →
            # fall through to the generic failure path (current behavior).
            db = getattr(self._rt, "_db", None)
            park_id = None
            if db is not None:
                park_id = await rate_limit_park.park_direct_session(
                    db,
                    request=request,
                    exc=exc,
                    inventory=inventory,
                )
            if park_id is not None:
                elapsed = time.monotonic() - start
                parked_result = DirectSessionResult(
                    session_id=session_id,
                    success=False,
                    error=f"rate_limited: parked for resume ({park_id})",
                    duration_s=round(elapsed, 1),
                    tools_called=telemetry,
                )
                try:
                    # Stamp the park id STRUCTURED into the session metadata so
                    # downstream bookkeeping (campaign reaper) can follow the
                    # park instead of string-parsing the error message.
                    await self._store_result(
                        session_id,
                        request,
                        parked_result,
                        extra_metadata={"park_id": park_id},
                    )
                    await self._session_manager.fail(
                        session_id,
                        reason="rate_limited_parked",
                        outcome="parked",
                    )
                except Exception:
                    logger.error(
                        "Failed to record parked session %s",
                        session_id[:8],
                        exc_info=True,
                    )
                logger.info(
                    "Direct session %s rate-limited → parked %s for resume",
                    session_id[:8],
                    park_id,
                )
                return parked_result
            # Parking disabled/failed — treat as a normal failure (re-raises).
            await self._finalize_failure(session_id, request, exc, telemetry, start)

        except Exception as exc:
            # Not in _finalize_failure: the rate-limit path above reuses it
            # after park_direct_session already recorded these calls.
            await self._record_resumed_calls(request, inventory)
            if isinstance(exc, CCMemoryPressureError):
                # An existing resume claim must not become replayable when
                # stale-claim recovery runs. Preserve its inventory first.
                from genesis.db.crud import cc_rate_limit_parks as parks

                db = getattr(self._rt, "_db", None)
                park_id = rate_limit_park.parse_park_id(request.caller_context)
                if db is not None and park_id is not None:
                    await parks.mark_terminal(db, park_id, "cancelled")
            await self._finalize_failure(session_id, request, exc, telemetry, start)

        finally:
            # Remove this session's isolated CC sandbox (created off cc-tmp just
            # before the run above). Best-effort; the disk-hygiene reaper catches
            # any orphans left by a hard SIGKILL that skips this finally.
            shutil.rmtree(_bg_session_root(session_id), ignore_errors=True)

    async def _record_resumed_calls(self, request, inventory) -> None:
        """A resumed run that failed or was cancelled stays parked for a later
        retry; record the calls it made so that retry checks before repeating
        them. Best-effort, and a no-op for a run that is not a resume."""
        db = getattr(self._rt, "_db", None)
        if db is not None:
            await rate_limit_park.record_resumed_run_calls(
                db, request.caller_context, inventory=inventory,
            )

    async def _finalize_failure(
        self,
        session_id: str,
        request: DirectSessionRequest,
        exc: BaseException,
        telemetry: list[dict],
        start: float,
    ) -> None:
        """Record + deliver a genuine session failure, then re-raise.

        Extracted from the generic ``except`` so the rate-limit catch can reuse
        the exact same path when parking is disabled (mode=off). Ends with
        ``raise`` to preserve the original propagate-after-record contract.
        """
        elapsed = time.monotonic() - start
        # A timeout/drop error carries what the run produced and spent before
        # it was killed (#3045): keep the partial text (persisted below, and
        # stored truncated in metadata so direct_session_status previews it),
        # the CC session id behind the transcript path, and the usage. A
        # plain failure carries none of it and records exactly what it did
        # before -- getattr defaults keep this path identical for those.
        partial_text = getattr(exc, "partial_text", "") or ""
        cc_session_id = getattr(exc, "cc_session_id", None) or ""
        error_result = DirectSessionResult(
            session_id=session_id,
            cc_session_id=cc_session_id,
            success=False,
            output_text=partial_text,
            error=f"{type(exc).__name__}: {exc}",
            cost_usd=float(getattr(exc, "cost_usd", 0.0) or 0.0),
            input_tokens=int(getattr(exc, "input_tokens", 0) or 0),
            output_tokens=int(getattr(exc, "output_tokens", 0) or 0),
            duration_s=round(elapsed, 1),
            tools_called=telemetry,
            model_used=getattr(exc, "model_used", "") or "",
            partial=bool(partial_text),
            transcript_path=_transcript_path_for(request, cc_session_id),
        )
        if partial_text:
            path = _write_partial_artifact(session_id, partial_text)
            if path:
                error_result.partial_output_path = path

        # Best-effort: persist failure and notify. Terminal status BEFORE the
        # outcome embed (same ordering as the cancel handler): _record_proposal_outcome
        # vectorizes, and the status write must not be stranded behind a slow embed.
        # _store_result stays first so the on-end hook fail() fires sees full metadata.
        try:
            await self._store_result(session_id, request, error_result)
            await self._session_manager.fail(
                session_id,
                reason=str(exc)[:500],
                cost_usd=error_result.cost_usd,
                input_tokens=error_result.input_tokens,
                output_tokens=error_result.output_tokens,
            )
            await self._record_proposal_outcome(request, error_result)
        except Exception:
            logger.error(
                "Failed to record session %s failure",
                session_id[:8],
                exc_info=True,
            )

        # RESULT-mode delivers the failure to the origin thread (a promised
        # report that failed is still owed to the requester); otherwise the
        # legacy broadcast failure alert fires. _deliver_result_to_origin
        # swallows its own errors, so no extra guard is needed here.
        if request.delivery_mode == DeliveryMode.RESULT:
            await self._deliver_result_to_origin(request, error_result)
        elif request.notify and pages_immediately(request):
            # Owner-requested work pages at once; every other stop reaches the
            # owner in the hourly page (outreach.stopped_sessions).
            try:
                sent = await self._notify(request, error_result, success=False)
                await self._mark_paged(session_id, sent)
            except Exception:
                logger.error(
                    "Failed to send failure notification for %s",
                    session_id[:8],
                    exc_info=True,
                )

        logger.error(
            "Direct session %s failed after %.1fs: %s",
            session_id[:8],
            elapsed,
            exc,
        )
        raise

    async def _record_proposal_outcome(
        self,
        request: DirectSessionRequest,
        result: DirectSessionResult,
    ) -> None:
        """Feed session outcome back to ego proposal for feedback loop."""
        # Resolve the ORIGINAL context: a park→resume rewrites caller_context to
        # "rate_limit_resume:<park_id>", so gate on the preserved origin instead
        # (else a resumed dispatch's outcome is silently dropped — #1487/837f8b63).
        ctx = rate_limit_park.effective_caller_context(
            request.caller_context, request.origin_caller_context
        )
        if not ctx or not ctx.startswith("ego_proposal:"):
            return
        proposal_id = ctx.split(":", 1)[1]
        advisories: list[str] = []
        # WS-3: a dispatch outcome inherits the SESSION's provenance. A
        # research/interact/etc. dispatch is external_untrusted — its output can
        # echo web/browser content, and these outcome memories are now
        # default-recallable (source_subsystem dropped), so an unstamped one
        # would default to first_party and bypass recall-time external-content
        # handling (a laundered indirect prompt injection). Stamp it with the
        # SAME origin the session's own memories carry (see _PROFILE_ORIGIN use
        # at session launch). memory_class="fact" pins these as operational
        # facts so a summary echoing MUST/NEVER isn't misfiled as a rule.
        dispatch_origin = _PROFILE_ORIGIN.get(request.profile)
        try:
            from genesis.db.crud.ego import (
                get_proposal,
                mark_proposal_verification_failed,
                update_proposal_outcome,
            )

            db = getattr(self._rt, "_db", None)
            if db is None:
                return

            # Post-dispatch verification: if the session succeeded and the
            # proposal defines expected_outputs, check deliverables. Missing or
            # empty files are hard failures; size/content misses are advisories
            # that KEEP the proposal executed — a real deliverable was produced,
            # and a string/size miss is a failure of the proxy, not the work.
            # A clean exit that stopped short (partial, or a self-reported
            # blocked/failed) did not do the job: it must not enter the
            # track record as a success.
            succeeded = result.success and not _is_stop(result)
            if succeeded:
                vres = await self._verify_proposal_outputs(db, proposal_id)
                if vres is not None and vres.missing_files:
                    # Deliverable not produced → hard fail + observation.
                    fail_summary = "; ".join(vres.missing_files)
                    await mark_proposal_verification_failed(
                        db,
                        proposal_id,
                        summary=fail_summary,
                    )
                    try:
                        store = getattr(self._rt, "_memory_store", None)
                        if store is not None:
                            await store.store(
                                content=(
                                    f"Ego dispatch VERIFICATION FAILED for "
                                    f"proposal {proposal_id}: {fail_summary}"
                                ),
                                source="ego_dispatch_verification",
                                tags=["ego", "verification_failure"],
                                memory_type="episodic",
                                memory_class="fact",
                                origin_class=dispatch_origin,
                                wing="autonomy",
                                room="ego",
                            )
                    except Exception:
                        logger.debug(
                            "Failed to store verification observation",
                            exc_info=True,
                        )
                    await self._notify_dispatch_debrief(
                        proposal_id,
                        request,
                        result,
                    )
                    return
                if vres is not None:
                    advisories = list(vres.advisories)

            base = result.output_text or result.error or ""
            if result.success and not succeeded:
                why = f": {result.outcome_reason}" if result.outcome_reason else ""
                base = f"[stopped: {result.outcome}{why}] {base}"
            if advisories:
                # Informational only — never changes the |completed: polarity
                # the feedback harvester reads from this suffix. Budget the note
                # into the 1000-char cap so a long output_text can't truncate
                # the advisory away entirely (the whole point of surfacing it).
                note = f"\n[verification advisories: {'; '.join(advisories)}]"[:500]
                summary = base[: max(0, 1000 - len(note))] + note
            else:
                summary = base[:1000]
            await update_proposal_outcome(
                db,
                proposal_id,
                success=succeeded,
                summary=summary,
            )
            # Record the dispatch outcome (BOTH polarities) as a retrievable
            # memory so the ego and later CC sessions can recall what happened to
            # a dispatch — not just failures. Stored WITHOUT source_subsystem: a
            # dispatch outcome is operational history, not internal decisional
            # output, so it must stay in default recall / the proactive hook
            # (classified in test_store_subsystem_coverage's USER_CONTEXT_ALLOWLIST).
            try:
                store = getattr(self._rt, "_memory_store", None)
                if store is not None:
                    # Prepend a human subject from the proposal so the memory has
                    # task terms to recall on, not just the opaque UUID (#1487 :1212).
                    # One cheap read; the row is not otherwise loaded on this path.
                    # Its own try: a subject-fetch failure must degrade to no subject,
                    # NOT skip the (more valuable) outcome memory itself.
                    _subj = ""
                    try:
                        _prop = await get_proposal(db, proposal_id)
                        _subj = ((_prop.get("content") if _prop else None) or "").strip()[:80]
                    except Exception:
                        logger.debug("Failed to fetch proposal subject", exc_info=True)
                    _subj_tag = f" ({_subj})" if _subj else ""
                    if succeeded:
                        content = (
                            f"Ego dispatch SUCCEEDED for proposal "
                            f"{proposal_id}{_subj_tag}: {summary}"
                        )
                        outcome_tag = "dispatch_success"
                    else:
                        content = (
                            f"Ego dispatch FAILED for proposal {proposal_id}{_subj_tag}: {summary}"
                        )
                        outcome_tag = "dispatch_failure"
                    await store.store(
                        content=content,
                        source="ego_dispatch_outcome",
                        tags=["ego", outcome_tag],
                        memory_type="episodic",
                        memory_class="fact",
                        origin_class=dispatch_origin,
                        wing="autonomy",
                        room="ego",
                    )
            except Exception:
                logger.debug("Failed to store dispatch outcome observation", exc_info=True)
        except Exception:
            logger.warning(
                "Failed to record proposal outcome for %s",
                proposal_id,
                exc_info=True,
            )
        # Debrief is best-effort, fully self-contained (own try/except)
        await self._notify_dispatch_debrief(proposal_id, request, result, advisories=advisories)

    async def _verify_proposal_outputs(
        self,
        db: object,
        proposal_id: str,
    ) -> VerificationResult | None:
        """Run post-dispatch verification for a completed proposal.

        Returns the :class:`~genesis.ego.verification.VerificationResult`
        (inspect ``missing_files`` for hard failures and ``advisories`` for
        non-fatal size/content notes), or ``None`` if the proposal has no
        ``expected_outputs`` or verification could not run.
        """
        try:
            from genesis.db.crud.ego import get_proposal
            from genesis.ego.verification import parse_expected_outputs, verify_outputs

            proposal = await get_proposal(db, proposal_id)
            if not proposal:
                return None
            expected = parse_expected_outputs(proposal.get("expected_outputs"))
            if expected is None:
                return None  # no verification configured
            return verify_outputs(expected)
        except Exception:
            logger.warning(
                "Post-dispatch verification error for %s (skipping)",
                proposal_id,
                exc_info=True,
            )
            return None

    async def _notify_dispatch_debrief(
        self,
        proposal_id: str,
        request: DirectSessionRequest,
        result: DirectSessionResult,
        advisories: list[str] | None = None,
    ) -> None:
        """Send after-action report to ego_dispatches Telegram topic.

        ``advisories`` are non-fatal verification notes (a content/size proxy
        that didn't match a still-accepted deliverable); surfaced as an FYI,
        never as a failure.
        """
        try:
            import html as html_mod

            pw = getattr(self._rt, "_ego_proposal_workflow", None)
            tm = getattr(pw, "_topic_manager", None) if pw else None
            if tm is None:
                return

            if not result.success:
                status = "✗ Failed"
            elif _is_stop(result):
                status = f"⚠ {result.outcome.capitalize()}"
            else:
                status = "✓ Completed"
            outcome = (result.output_text or result.error or "no output")[:400]
            outcome_escaped = html_mod.escape(outcome)

            cost_str = f"${result.cost_usd:.4f}" if result.cost_usd else "—"
            dur_str = f"{result.duration_s:.0f}s" if result.duration_s else "—"

            msg = (
                f"<b>Dispatch Debrief</b> [{status}]\n"
                f"<i>Proposal:</i> {proposal_id[:12]}\n"
                f"<i>Duration:</i> {dur_str} | <i>Cost:</i> {cost_str}\n\n"
                f"<b>Outcome:</b>\n{outcome_escaped}"
            )
            if advisories:
                adv_escaped = html_mod.escape("; ".join(advisories))
                msg += f"\n\n<i>Advisory (deliverable accepted):</i>\n{adv_escaped}"
            await tm.send_to_category("ego_dispatches", msg)
        except Exception:
            logger.debug("Failed to send dispatch debrief", exc_info=True)

    def _build_invocation(
        self,
        request: DirectSessionRequest,
        session_id: str,
    ) -> CCInvocation:
        system_prompt = request.system_prompt
        if system_prompt is None:
            # Use the surplus config's system prompt (which loads SOUL.md)
            surplus_config = self._config_builder.build_surplus_config()
            system_prompt = surplus_config.get("system_prompt", "")

        # Inject profile addendum (tells session its constraints upfront)
        system_prompt += _build_profile_addendum(request.profile)

        # Inject protected paths into background session prompt (Layer 2 defense).
        # Foreground sessions get this via CCInvoker; background sessions were
        # missing it. This makes the LLM aware of path restrictions even when
        # tool_exceptions grant Write access.
        if self._protected_paths is not None:
            format_fn = getattr(self._protected_paths, "format_for_prompt", None)
            if format_fn:
                protection_context = format_fn()
                if protection_context:
                    system_prompt += "\n\n" + protection_context

        # Inject skills (explicit from request, auto-detected from prompt keywords)
        skill_names = _resolve_skills(request)
        if skill_names:
            from genesis.learning.skills.wiring import load_skill

            for name in skill_names:
                try:
                    content = load_skill(name)
                except (OSError, UnicodeError) as exc:
                    if request.profile == "research" and name == "web-research":
                        raise RuntimeError(
                            "research profile requires the web-research skill"
                        ) from exc
                    raise
                if request.profile == "research" and name == "web-research" and not content:
                    raise RuntimeError("research profile requires the web-research skill")
                if content:
                    system_prompt += f"\n\n## Skill: {name}\n{content}"

        disallowed = list(PROFILES.get(request.profile, PROFILES["observe"]))

        # Per-request tool exceptions: remove specific tools from the disallow
        # list so the session can use them.  Used for scoped jobs that need
        # narrow file-write or shell access (e.g., models.md weekly synthesis).
        if request.tool_exceptions:
            exceptions = set(request.tool_exceptions)
            # Never let a background session re-enable recursive spawn via a
            # tool_exception: the delivery model's foreground-origin-only
            # invariant (GENESIS_SESSION_ID is always a foreground row) depends
            # on direct_session_run staying unreachable from background sessions.
            exceptions.discard("mcp__genesis-health__direct_session_run")
            # Same protection for the cold-marketing actuator: a tool_exception
            # must never re-enable marketing_send on a non-campaign profile
            # (esp. the untrusted-inbound mail/community-responder perimeter). The
            # profile disallow lists are the belt; this keeps the exception
            # mechanism from becoming a hole in them, regardless of caller.
            exceptions -= set(_NO_MARKETING_SEND)
            # Same protection for the entity-merge human-approval gate: a
            # tool_exception must never re-grant approve/apply/reject to a
            # background session (that would let it self-approve the gate,
            # defeating the whole point of the universal deny above).
            exceptions -= set(_NO_ENTITY_ADJUDICATION_WRITE)
            # And for answering the owner's open questions: resolve/unblock is
            # owner authority on every profile, so no exception re-grants it.
            exceptions -= set(_NO_OPEN_QUESTION_AUTHORITY)
            # And for owner-private edge transcripts (#4856): no profile reaches
            # them, so no exception may re-grant them either.
            exceptions -= set(_NO_EDGE_TRANSCRIPTS)
            disallowed = [t for t in disallowed if t not in exceptions]
        # An install-local overlay profile may be registered without
        # _UNIVERSAL_DISALLOW, so the edge transcript deny is added here whatever
        # the profile lists; the tool's own server-side refusal still backs it.
        disallowed += [t for t in _NO_EDGE_TRANSCRIPTS if t not in disallowed]
        # Managed requests are exactly the peer turns (__post_init__ ties them to
        # agent_api and refuses tool_exceptions, so nothing re-grants these). A
        # contained peer never reaches here: it runs with no tools at all.
        # request_from_payload does not carry `managed`, so any future path that
        # parks or queues a managed run must carry it, or these denies are lost.
        if request.managed:
            disallowed += [t for t in _NO_PEER_TURN_CONTROL if t not in disallowed]
            if not request.owner_relay:
                disallowed += [t for t in _NO_PEER_TURN_RULINGS if t not in disallowed]

        # Give background sessions access to Genesis MCP servers. Profile
        # determines which servers (see module-level _PROFILE_TO_MCP, which
        # profile overlays may extend): campaign/interact get outreach,
        # observe/research get health + memory only.
        mcp_profile = _PROFILE_TO_MCP.get(request.profile, "reflection")
        mcp_config = self._config_builder.build_mcp_config(profile=mcp_profile)
        if request.profile == "research":
            if mcp_config is None:
                raise RuntimeError("research profile requires its MCP configuration")
            # Derive this from the live recon registry after tool exceptions so
            # neither an exception nor a future recon tool can widen the pair.
            disallowed += self._config_builder.build_research_recon_disallowed()
        # Secure-by-default: strict_mcp_config (CCInvocation default True) makes the
        # generated --mcp-config authoritative, dropping the user-scoped ~/.claude.json
        # servers. Honor an EXPLICIT mcp_profile="full" (a deliberate, trusted
        # install-local overlay choice — build_mcp_config returns None there so CC uses
        # its full default config) by opting that dispatch OUT of strict: "full" must
        # mean full. "Full" is NOT the repo's .mcp.json: this dispatch runs in
        # background_session_dir(), outside the repo, so CC resolves only the
        # user-scope (~/.claude.json) servers, plugins and claude.ai connectors
        # there. A profile that
        # needs a Genesis server (discord-bot included) names an _MCP_PROFILES
        # entry instead.
        # Every other profile stays strict, so a None returned for an
        # unknown/failed profile fails CLOSED to zero servers (never a silent full-leak).
        strict_mcp = mcp_profile != "full"

        # Prepend planning instruction if the caller opted in.
        prompt = request.prompt
        if request.planning_instruction:
            prompt = f"{request.planning_instruction}\n\n{prompt}"

        # Interact profile pins to Opus — browser reasoning + ATS anti-bot
        # detection demand high capability. This both UPGRADES weaker models
        # (haiku/sonnet → opus) and intentionally PINS DOWN Fable to Opus: Fable
        # is not yet evaluated on the browser/ATS path (see the "separate eval"
        # note in docs/reference/cc-compatibility.md). Flip this to a tier floor
        # if/when Fable is cleared for interact work.
        model = request.model
        if request.profile == "interact" and model != CCModel.OPUS:
            logger.info("interact profile: pinning model to opus (requested %s)", model)
            model = CCModel.OPUS

        # Intentional per-dispatch model SELECTION. When a roster_model is named,
        # pin it: stamp its overrides and set roster_eligible only when ROUTED, so
        # the chokepoint honors the endpoint with correct attribution (routed peer)
        # or runs native without re-selecting the global default (claude). With no
        # roster_model, roster_eligible=True lets the chokepoint apply the global
        # active model as before. overrides_for raises RosterError for an
        # unknown/keyless model → propagates to _run_session → recorded as a FAILED
        # result (fail loud; never silently run the default for an explicit ask).
        routing: dict = {}
        roster_eligible = True
        if request.roster_model is not None:
            routing = roster.overrides_for(request.roster_model)
            roster_eligible = bool(routing)
            # interact forces Opus for browser/ATS reasoning; a routed roster_model
            # overrides the endpoint and defeats that guarantee — surface it loudly
            # rather than silently running the peer model for a capability-sensitive
            # profile.
            if routing and request.profile == "interact":
                logger.warning(
                    "interact profile dispatched with roster_model=%s — running on "
                    "the peer model instead of Opus; browser/ATS reasoning may degrade",
                    request.roster_model,
                )

        return CCInvocation(
            prompt=prompt,
            model=model,
            effort=request.effort,
            system_prompt=system_prompt,
            append_system_prompt=True,
            report_status=True,
            timeout_s=request.timeout_s,
            # Background lane may legitimately own long dispatched Workflow work
            # (e.g. deep-research, 100+ agents). Let the CLI wait for bg tasks up
            # to the full budget instead of the default 600s truncation; the
            # invoker clamps this below timeout_s so the graceful CLI truncation
            # + partial flush always precedes the hard SIGKILL.
            bg_wait_ceiling_ms=request.timeout_s * 1000,
            skip_permissions=True,
            disallowed_tools=disallowed,
            working_dir=background_session_dir(),
            # WS-3: per-profile session provenance (see _PROFILE_ORIGIN).
            origin=_PROFILE_ORIGIN.get(request.profile),
            claude_code_tmpdir=_bg_session_sandbox(session_id),
            mcp_config=mcp_config,
            strict_mcp_config=strict_mcp,
            bash_allowlist=_PROFILE_BASH_ALLOWLIST.get(request.profile, ()),
            roster_eligible=roster_eligible,
            caller_tag=f"direct_session.{request.profile}",
            # Read by the browser tools through caller_context; stdio MCP
            # servers inherit the session's environment.
            env_overrides=(
                {OWNER_RELAY_ENV: "1"}
                | ({RELAY_PEER_ENV: request.relay_peer} if request.relay_peer else {})
                if request.owner_relay
                else None
            ),
            **routing,
        )

    @staticmethod
    async def _read_metadata(db: object, session_id: str) -> dict:
        """The session row's metadata as a dict ({} when absent/malformed)."""
        from genesis.db.crud import cc_sessions

        row = await cc_sessions.get_by_id(db, session_id)
        meta: dict = {}
        if row and row.get("metadata"):
            with contextlib.suppress(json.JSONDecodeError, TypeError):
                loaded = json.loads(row["metadata"])
                # Guard non-dict JSON roots (array/str/number) so a caller's
                # .update can't AttributeError on a malformed/foreign blob.
                if isinstance(loaded, dict):
                    meta = loaded
        return meta

    async def _record_cc_identity(
        self, session_id: str, request: DirectSessionRequest, cc_session_id: str,
    ) -> None:
        """Record the CC session id and its transcript path mid-run (#3045).

        Called from ``on_event`` when the init event first names the CC
        session, so the record points at the transcript from that moment --
        a timeout, cancel or host crash afterwards leaves ``_store_result``
        nothing to rediscover. Best-effort: a failed write is logged, never
        raised into the stream (which would kill the very run it describes).
        """
        db = getattr(self._rt, "_db", None)
        if db is None or not cc_session_id:
            return
        try:
            existing = await self._read_metadata(db, session_id)
            if existing.get("cc_session_id") == cc_session_id:
                return
            existing.update(
                {
                    "cc_session_id": cc_session_id,
                    "transcript_path": _transcript_path_for(request, cc_session_id),
                }
            )
            await db.execute(
                "UPDATE cc_sessions SET metadata = ? WHERE id = ?",
                (json.dumps(existing), session_id),
            )
            await db.commit()
        except Exception:
            logger.debug(
                "Failed to record CC identity for %s (non-fatal)",
                session_id[:8],
                exc_info=True,
            )

    async def _store_result(
        self,
        session_id: str,
        request: DirectSessionRequest,
        result: DirectSessionResult,
        *,
        extra_metadata: dict | None = None,
    ) -> None:
        """Merge result data into cc_sessions.metadata (read-merge-write).

        ``extra_metadata`` keys merge LAST (e.g. the rate-limit park stamp
        ``{"park_id": ...}`` that lets campaign bookkeeping follow a parked
        session to its resumed delivery instead of recording a false error).
        """
        db = getattr(self._rt, "_db", None)
        if db is None:
            return

        existing = await self._read_metadata(db, session_id)

        tool_counts = self._summarize_tools(result.tools_called)

        # Derive transcript path from CC's project-key convention (see
        # _transcript_path_for). A result that never learned the CC session
        # id -- the usual shape on a failure -- must not clobber the identity
        # recorded when the init event named it (#3045): preserve whatever is
        # already stored rather than writing "" over it.
        transcript_path = _transcript_path_for(request, result.cc_session_id) or (
            existing.get("transcript_path") or ""
        )
        cc_session_id = result.cc_session_id or (existing.get("cc_session_id") or "")

        existing.update(
            {
                "profile": request.profile,
                "caller_context": request.caller_context,
                "origin_caller_context": request.origin_caller_context,
                "output_text": result.output_text[:_STORED_OUTPUT_CAP],
                "tools_summary": tool_counts,
                "cc_session_id": cc_session_id,
                "transcript_path": transcript_path,
                "error": result.error,
                "model_used": result.model_used,
                "duration_s": result.duration_s,
            }
        )
        if result.partial_output_path:
            existing["partial_output_path"] = result.partial_output_path

        # Roster resume continuity: record the endpoint a routed session ran on,
        # keyed off the roster model NAME the chokepoint selected (ground truth),
        # so a future resume can target the same provider. No-op for native Claude.
        # Token never stored (NAME only).
        if result.roster_model and result.roster_model != roster.CLAUDE:
            payload = (
                existing["execution_endpoint"]
                if request.managed and "execution_endpoint" in existing
                else roster.endpoint_payload(result.roster_model)
            )
            if payload:
                existing["roster_endpoint"] = payload

        if extra_metadata:
            existing.update(extra_metadata)

        await db.execute(
            "UPDATE cc_sessions SET metadata = ? WHERE id = ?",
            (json.dumps(existing), session_id),
        )
        await db.commit()

    async def _notify(
        self,
        request: DirectSessionRequest,
        result: DirectSessionResult,
        *,
        success: bool,
    ) -> object | None:
        """Send Telegram notification via outreach pipeline; return its result.

        Only failures are sent — successes are logged to the DB and visible
        via direct_session_list MCP tool and the dashboard.  Sending success
        notifications as ALERT was noise: "Direct Session Complete" is not
        an alert, and in DM-only installs it drowns real alerts.
        """
        if success:
            return

        pipeline = getattr(self._rt, "_outreach_pipeline", None)
        if pipeline is None:
            logger.debug("Outreach pipeline not available, skipping notification")
            return

        tool_counts = self._summarize_tools(result.tools_called)
        tools_str = (
            ", ".join(
                f"{n} ({c})"
                for n, c in sorted(
                    tool_counts.items(),
                    key=lambda x: -x[1],
                )[:8]
            )
            or "none"
        )

        import html as html_mod

        what = (result.outcome or "failed").upper()
        why = result.error or result.outcome_reason or "unknown"
        body = (
            f"<b>Direct Session {what}</b>\n\n"
            f"Profile: {request.profile} | "
            f"Model: {result.model_used or request.model} | "
            f"Duration: {result.duration_s:.0f}s\n\n"
            f"{'Error' if result.error else 'Reason'}: {html_mod.escape(why)}\n\n"
            f"Tools before it stopped: {tools_str}"
        )
        # What the run spent and where its partial work lives (#3045) -- the
        # broadcast alert used to carry the error alone, so a timed-out
        # session read as free with its output unfindable.
        if result.cost_usd or result.input_tokens or result.output_tokens:
            body += (
                f"\nCost before it stopped: ${result.cost_usd:.4f} | "
                f"Tokens: {result.input_tokens:,} in / {result.output_tokens:,} out"
            )
        if result.partial_output_path:
            body += f"\nPartial output: {html_mod.escape(result.partial_output_path)}"
        if result.transcript_path:
            body += f"\nTranscript: {html_mod.escape(result.transcript_path)}"

        try:
            from genesis.outreach.types import OutreachCategory, OutreachRequest

            return await pipeline.submit(
                OutreachRequest(
                    category=OutreachCategory.ALERT,
                    # Per session: governance dedups on (signal, topic,
                    # category) for 24h, so a fixed topic let only the first
                    # owner-requested failure of the day page at once.
                    topic=f"direct_session_fail:{result.session_id}",
                    signal_type="direct_session_fail",
                    context=body,
                    salience_score=0.9,
                    verbatim=True,  # composed failure detail — never reword
                    # An undelivered alert stays unstamped and the hourly
                    # stopped-session page carries it; a deferred retry would
                    # deliver it a second time.
                    defer_retry=False,
                )
            )
        except Exception:
            logger.error("Outreach submit failed", exc_info=True)

    async def _mark_paged(self, session_id: str, sent: object | None) -> None:
        """Stamp ``outcome_paged_at`` when an immediate send was DELIVERED.

        Anything short of delivered (deduped, held, failed, no pipeline) leaves
        the row unstamped, so the hourly page still reports the stop.
        """
        from datetime import UTC, datetime

        from genesis.db.crud import cc_sessions
        from genesis.outreach.types import OutreachStatus

        if getattr(sent, "status", None) != OutreachStatus.DELIVERED:
            return
        try:
            await cc_sessions.mark_outcome_paged(
                self._session_manager.db, [session_id], ts=datetime.now(UTC).isoformat()
            )
        except Exception:
            logger.warning("Could not stamp %s as paged", session_id[:8], exc_info=True)

    @staticmethod
    def _resolve_origin_target(
        channel: str | None,
        chat_id: str | None,
        user_id: str,
        thread_id_raw: object,
        forum_chat_id: str | None,
    ) -> tuple[str | None, int | None]:
        """Resolve a Telegram ``(chat_id, message_thread_id)`` delivery target
        from an origin ``cc_sessions`` row.

        Prefers the persisted origin ``chat_id`` (captured at intake) — correct
        for a DM, a group, AND a forum topic uniformly (a forum topic's
        ``chat.id`` *is* the supergroup). Falls back to best-effort
        reconstruction for legacy rows written before ``chat_id`` was captured.
        Returns ``(None, None)`` when the origin cannot be addressed. The
        addressable-channel test is shared with the reroute nudge via
        ``origin_delivery_supported`` (single source of truth).
        """
        if not origin_delivery_supported(channel):
            return None, None
        tid: int | None = None
        if thread_id_raw:
            try:
                tid = int(thread_id_raw)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                return None, None
        # Preferred: the real origin chat id. Handles DM / group / forum topic.
        if chat_id:
            return str(chat_id), tid
        # --- Legacy fallback (rows predating chat_id capture) ---
        # Forum-topic origin without a persisted chat: the supergroup, if set.
        if tid is not None:
            return (str(forum_chat_id), tid) if forum_chat_id else (None, None)
        # DM origin: the chat id equals the Telegram user id (``tg-<id>``).
        # NOTE: a legacy no-thread GROUP origin is indistinguishable from a DM
        # here and would resolve to the user's DM — the exact gap the persisted
        # chat_id closes for all new sessions.
        if user_id.startswith("tg-"):
            num = user_id[3:]
            if num.lstrip("-").isdigit():
                return num, None
        return None, None

    async def _stored_completed(self, session_id: str) -> bool:
        """Is this session already recorded 'completed'? An unreadable status
        counts as completed: the cancel cleanup that a False answer allows
        overwrites the stored result, and one that is in fact still running is
        swept by the stale-session reaper instead."""
        db = getattr(self._rt, "_db", None)
        if db is None:
            return False
        from genesis.db.crud import cc_sessions

        try:
            row = await cc_sessions.get_by_id(db, session_id)
        except Exception:
            logger.warning(
                "Could not read status of %s; leaving its row as stored",
                session_id[:8],
                exc_info=True,
            )
            return True
        return bool(row and row.get("status") == "completed")

    async def redeliver_result(
        self, request: DirectSessionRequest, session_id: str, row: dict,
    ) -> None:
        """Send a completed session's stored result to its origin again.

        For a send a restart cut off: *row* is the session's cc_sessions row
        (metadata, outcome, outcome_reason), as recorded when it completed.
        """
        meta: dict = {}
        with contextlib.suppress(json.JSONDecodeError, TypeError):
            loaded = json.loads(row.get("metadata") or "{}")
            if isinstance(loaded, dict):
                meta = loaded
        outcome = row.get("outcome")
        text = str(meta.get("output_text") or "")
        if len(text) >= _STORED_OUTPUT_CAP and not _result_artifact_path(session_id).exists():
            text += _EXCERPT_NOTICE
        result = DirectSessionResult(
            session_id=session_id,
            success=not meta.get("error"),
            output_text=text,
            error=meta.get("error"),
            partial=outcome == "partial",
            outcome=outcome,
            outcome_reason=row.get("outcome_reason"),
            # A resent failure notice carries the same pointers the first send
            # did (#3045), read back from what _store_result recorded.
            transcript_path=meta.get("transcript_path") or "",
            partial_output_path=meta.get("partial_output_path") or "",
        )
        await self._deliver_result_to_origin(request, result)

    async def _deliver_result_to_origin(
        self,
        request: DirectSessionRequest,
        result: DirectSessionResult,
    ) -> None:
        """Deliver a RESULT-mode session's terminal outcome to its origin thread.

        Routes the finished output (success) or the error (failure/truncation)
        back to the exact conversation the session was dispatched from — the
        channel + thread on the origin foreground ``cc_sessions`` row
        (``request.origin_session_id``). Best-effort: any failure is logged, never
        raised, so a delivery problem cannot fail the session handler. Oversized
        output is written to ``~/.genesis/output`` and delivered as a head +
        pointer. Delivered via ``submit_urgent(verbatim=True)`` so a promised
        result is never suppressed by governance/dedup or reworded by the drafter.
        """
        origin_id = request.origin_session_id
        if not origin_id:
            logger.warning(
                "RESULT delivery for session %s has no origin_session_id — skipping",
                result.session_id[:8],
            )
            return
        try:
            import html as html_mod

            pipeline = getattr(self._rt, "_outreach_pipeline", None)
            db = getattr(self._rt, "_db", None)
            if pipeline is None or db is None:
                logger.warning("RESULT delivery: outreach pipeline or DB unavailable")
                return

            from genesis.db.crud import cc_sessions as cs_crud

            origin = await cs_crud.get_by_id(db, origin_id) or {}
            if not origin:
                logger.warning(
                    "RESULT delivery: origin session %s not found — using fallback surface",
                    origin_id[:8],
                )

            chat_id, thread_id = self._resolve_origin_target(
                origin.get("channel"),
                origin.get("chat_id"),
                origin.get("user_id") or "",
                origin.get("thread_id"),
                getattr(pipeline, "_forum_chat_id", None),
            )

            raw = (
                (result.output_text or "(no output)")
                if result.success
                else f"Task did not complete: {result.error or 'unknown error'}"
            )
            if not result.success:
                if result.output_text:
                    # The requester is owed what the session produced before
                    # it stopped, not only the error string (#3045): a short
                    # tail inline, and the full partial text by path. The
                    # oversized handling below still applies to the whole.
                    tail = result.output_text[-800:]
                    raw += f"\n\nPartial output before it stopped (tail):\n{tail}"
                    if result.partial_output_path:
                        raw += (
                            "\n\nFull partial output saved to: "
                            f"{result.partial_output_path}"
                        )
                # The transcript pointer is owed independently of any inline
                # tail: a run that timed out during thinking or tool use may
                # have emitted no assistant text at all, yet its transcript
                # (keyed by the session id captured early) is exactly the
                # recovery pointer the requester needs.
                if result.transcript_path:
                    raw += f"\n\nFull transcript: {result.transcript_path}"
            # A stop reads as a stop, never as a clean finish: this send is
            # stamped paged below, so the hourly page will not report it.
            if not result.success:
                header = "<b>✗ Background task complete</b>\n\n"
            elif result.partial:
                # Only a truncated run carries its own notice.
                header = "<b>⚠ Background task stopped early</b>\n\n"
                if _BG_TRUNCATION_NOTICE not in raw:
                    raw += _NO_RESULT_NOTICE
            elif _is_stop(result):
                why = f": {result.outcome_reason}" if result.outcome_reason else ""
                header = f"<b>⚠ Background task stopped ({result.outcome})</b>\n\n"
                raw = f"{result.outcome.capitalize()}{why}\n\n{raw}"
            else:
                header = "<b>✓ Background task complete</b>\n\n"
            escaped = html_mod.escape(raw)
            text = header + escaped
            if len(text) > _TG_MSG_CAP:
                path = _write_result_artifact(result.session_id, raw)
                # Budget on the ESCAPED length (entities expand up to ~4×), then
                # trim any dangling partial entity at the cut so Telegram's HTML
                # parser doesn't choke on a truncated "&amp;"-style sequence.
                head = escaped[: _TG_MSG_CAP - 400]
                if "&" in head[-6:]:
                    head = head.rsplit("&", 1)[0]
                pointer = html_mod.escape(str(path)) if path else "(disk write failed)"
                saved = "stored excerpt" if _EXCERPT_NOTICE in raw else "full result"
                text = header + head + f"\n\n… (truncated) — {saved} saved to {pointer}"

            if not chat_id:
                # Origin unaddressable (non-telegram, or a chat we don't persist):
                # deliver to the default owner surface rather than drop the
                # promised result silently.
                text += (
                    "\n\n<i>(origin conversation could not be addressed — "
                    "delivered to the default surface)</i>"
                )

            from genesis.outreach.types import OutreachCategory, OutreachRequest

            sent = await pipeline.submit_urgent(
                OutreachRequest(
                    category=OutreachCategory.ALERT,
                    # Unique per session so governance dedup never collides with
                    # another delivery.
                    topic=f"bg_result:{result.session_id}",
                    context=text,
                    salience_score=0.9,
                    channel="telegram" if chat_id else None,
                    verbatim=True,
                    target_chat_id=chat_id,
                    target_thread_id=thread_id,
                )
            )
            # The owner now has this session's result (a partial run is sent
            # as stopped early, with a notice), so the hourly page skips it.
            await self._mark_paged(result.session_id, sent)
        except Exception:
            logger.error(
                "Failed to deliver RESULT to origin for session %s",
                result.session_id[:8],
                exc_info=True,
            )
