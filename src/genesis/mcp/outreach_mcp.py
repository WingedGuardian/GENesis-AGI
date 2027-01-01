"""outreach-mcp server — proactive messaging, engagement tracking, user preferences."""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import re
import uuid
from datetime import UTC, datetime

import httpx
from fastmcp import FastMCP

from genesis.content.drafter import clean_header

logger = logging.getLogger(__name__)

mcp = FastMCP("genesis-outreach")

# Pragmatic RFC-shape email check (matches the codebase's contribution.sanitize
# pattern). Full RFC 5322 is not needed and no validator lib ships; this rejects
# the common invalids (blank, no @, no TLD, whitespace) that must never reach an
# adapter. Anchored + length-bounded; consecutive dots rejected.
_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")


def _is_valid_email(addr: str) -> bool:
    return bool(_EMAIL_RE.match(addr)) and ".." not in addr and len(addr) <= 254


def _discord_enqueue_refusal(channel: str) -> str | None:
    """Refusal JSON when a queued Discord send could never reach a webhook.

    A QUEUED Discord send bypasses the adapter's own named-channel refusal —
    it is written to pending_outreach, reported to the caller as queued, and
    only later dropped at the drain (without DISCORD_WEBHOOK_URL the adapter
    is not even registered). Check reachability BEFORE every enqueue instead,
    through the one predicate in runtime/init/outreach.py so this rule cannot
    drift from the adapter-registration rule. Returns None when deliverable.
    """
    from genesis.outreach.types import DISCORD_CHANNELS
    from genesis.runtime.init.outreach import (
        _discord_webhook_env,
        discord_webhook_configured,
    )

    if channel != "discord" and channel not in DISCORD_CHANNELS:
        return None
    if discord_webhook_configured(channel):
        return None
    # The predicate needs DISCORD_WEBHOOK_URL before any named webhook counts
    # (the adapter registers from it) — when THAT is the missing piece the
    # message must name it, or following the advice leaves the send refused.
    configure = (
        _discord_webhook_env(channel)
        if os.environ.get("DISCORD_WEBHOOK_URL")
        else "DISCORD_WEBHOOK_URL"
    )
    # Only an alternative that would actually go through is offered.
    alternative = (
        ", or send to channel 'discord'"
        if channel != "discord" and discord_webhook_configured("discord")
        else ""
    )
    return json.dumps({
        "status": "refused",
        "code": "discord_webhook_unconfigured",
        "message": (
            f"No Discord webhook configured for channel {channel!r} — refusing "
            f"to send to the default channel instead. Configure {configure}"
            f"{alternative}. Permanent until configured; do not retry."
        ),
    })

_pipeline = None
_engagement = None
_config = None
_db = None


def init_outreach_mcp(*, pipeline, engagement, config, db, activity_tracker=None) -> None:
    """Wire runtime dependencies. Called by GenesisRuntime."""
    from genesis.db.request_database import RequestDatabase

    global _pipeline, _engagement, _config, _db
    _pipeline = pipeline
    _engagement = engagement
    _config = config
    _db = db

    # Ensure pending_outreach table exists for standalone fallback. A
    # RequestDatabase is skipped: a task outside any unit cannot use it, and
    # initialize_request_service awaits ensure_table in its bootstrap unit.
    if db is not None and pipeline is None and not isinstance(db, RequestDatabase):
        import contextlib

        from genesis.db.crud.pending_outreach import ensure_table
        from genesis.util.tasks import tracked_task

        # Requires a running loop; suppress if we're called outside one
        # (standalone fallback). tracked_task surfaces a failed ensure_table()
        # via its error callback instead of letting it vanish, and avoids the
        # old get_event_loop() spawning an orphan-loop task that never runs.
        with contextlib.suppress(RuntimeError):
            tracked_task(ensure_table(db), name="outreach-ensure-pending-table", logger=logger)

    from genesis.observability.mcp_middleware import install_instrumentation

    install_instrumentation(mcp, activity_tracker, "outreach", db)


@mcp.tool()
async def agent_send(
    peer_id: str, message: str, context_id: str | None = None, message_id: str | None = None,
) -> str:
    """Send a conversation message to an explicitly enrolled same-owner peer.

    Returns queued_for_governance, queued_for_collection on retained retries,
    or refusal. The existing scheduler applies governance. Collection is not
    peer execution. Pass a
    stable message_id on retries. An omitted context_id starts an owned context;
    a supplied one must belong to this enrollment or match that message_id's
    server-issued retry context. message_id and context_id, when given, must be
    canonical lowercase UUID strings (str(uuid4())).

    A refusal is {"code": "outbound_refused", "status": "refused", "reason": R},
    R naming the rule that failed: invalid_peer_id, unknown_peer, not_permitted,
    not_configured, empty_message, invalid_message_id, invalid_context_id,
    unknown_context, message_id_conflict (same id, different text or context:
    use a new id), too_large (the JSON-encoded message exceeds 256 KiB; escaped
    non-ASCII text counts several bytes per character), disclosure_blocked (the disclosure scan refused
    the text or could not finish scanning it), malformed, or refused. The reason
    never quotes the text. Unavailability is {"code": "not_ready", "status":
    "refused"}, with no reason.
    """
    from genesis.peers.conversation import ConversationRefusal
    from genesis.peers.outbox import REFUSAL_REASONS, Outbox, registry_for_db

    if _db is None:
        return json.dumps({"code": "not_ready", "status": "refused"})
    try:
        envelope, existing = await Outbox(await registry_for_db(_db)).prepare(
            peer_id, message, context_id, message_id,
        )
        receipt = {"message_id": envelope.message_id, "context_id": envelope.context_id}
        if existing:
            return json.dumps({"status": "queued_for_collection", **receipt,
                               "acknowledged": bool(existing["acknowledged_at"])})
        pending_id, state = await Outbox(await registry_for_db(_db)).enqueue(envelope)
        return json.dumps({"status": state, **receipt,
                           **({"pending_id": pending_id} if pending_id else {})})
    except ConversationRefusal as exc:
        if exc.code == "not_ready":
            return json.dumps({"code": "not_ready", "status": "refused"})
        reason = exc.reason if exc.reason in REFUSAL_REASONS else "refused"
        return json.dumps({"code": "outbound_refused", "status": "refused", "reason": reason})
    except ValueError:
        return json.dumps({"code": "outbound_refused", "status": "refused", "reason": "refused"})
    except Exception:
        logger.warning("Peer send unavailable")
        return json.dumps({"code": "not_ready", "status": "refused"})


@mcp.tool()
async def outreach_send(
    message: str,
    category: str,
    channel: str,
    urgency: str = "low",
    preferred_timing: str | None = None,
    salience_score: float = 0.5,
    labeled_surplus: bool = False,
    thread_id: str | None = None,
    subject: str | None = None,
) -> str:
    """Queue a message for delivery. Returns outreach_id or a queued status.

    The message is delivered AS-IS — Genesis does not rewrite or rephrase it.
    Compose the exact text you want the recipient to see (this is the tool for
    reminders and literal notifications).

    For email, ``subject`` is REQUIRED: you wrote the email, so write its
    subject too, a short title that says what it is about. A new email
    without a subject is refused (code email_subject_required). A reply
    (``thread_id``) always goes out as Re: <the thread's subject>, so it
    stays in the same conversation; thread_id also maps to the registered
    email thread whose recipient is used for delivery.

    **Discord:** pass ``channel="announcements"`` (or any name in
    ``DISCORD_CHANNELS``) to reach that channel; ``channel="discord"`` uses
    the configured default. A named channel with no configured webhook is
    REFUSED — permanent until configured, do not retry.

    **preferred_timing** schedules delivery: ISO-8601 (naive = user's
    timezone), a clock time (``"9am"``, ``"at 9"``, ``"14:00"``), an
    elapsed time (``"in 2 hours"``, ``"1h30m"``), or a day and clock
    (``"tomorrow 9am"``, ``"next friday 3pm"``, ``"june 20 3pm UTC"``,
    ``"tomorrow noon"``, ``"in 2 days"``). A value resolving to
    the future enqueues with a UTC ``deliver_after`` — identically
    in-process and via the MCP child — returning
    ``{"status": "queued", "pending_id": ..., "deliver_after": <UTC ISO>}``.
    An unparseable value returns ``{"error": ...}`` and stores/delivers
    nothing. Note: the drain rebuilds queued sends with its fixed
    ``salience_score`` (0.7) — a caller-supplied ``salience_score`` is NOT
    preserved for scheduled sends.
    """
    # (The long-form rationale for the Discord refusal lives in git history /
    # the change record — a channel with no configured webhook used to fall
    # back to the default webhook silently, misrouting sends with no caller
    # visible error. The refusal is the fix; keep it.)
    # Discord sub-channel → adapter + recipient. `target_chat_id` is the
    # pipeline's existing per-request recipient override (it wins over the
    # configured default in _deliver), so this needs no new plumbing — only a
    # name the caller can actually pass.
    #
    # NOTE THE ORDERING, it is load-bearing. `channel` is NOT rewritten here,
    # because the queued path below enqueues it verbatim and the scheduler's
    # drain does its own sub-channel mapping from the RAW name. Rewriting it up
    # front would store "discord" in pending_outreach and lose which channel was
    # asked for — the exact bug this change exists to remove, reintroduced one
    # code path over. MEASURED: a first version of this fix did precisely that.
    if channel == "agent":
        return json.dumps({"status": "refused", "code": "use_agent_send"})
    from genesis.outreach.types import DISCORD_CHANNELS

    discord_channel: str | None = channel if channel in DISCORD_CHANNELS else None
    # Resolve the per-thread recipient for email sends BEFORE the
    # pipeline/fallback split — so a QUEUED follow-up (pipeline=None subprocess)
    # carries its thread recipient through pending_outreach instead of arriving
    # recipient-less and self-sending to the agent's own address on drain.
    validated_recipient: str | None = None
    if thread_id and channel == "email" and _db is not None:
        from genesis.db.crud import email_threads
        thread = await email_threads.get_thread(_db, thread_id)
        if thread:
            validated_recipient = thread.get("recipient")
            # A reply keeps the thread's subject as Re: <original>: mail clients
            # group a conversation by it, and this adapter sends no In-Reply-To
            # header, so a fresh title would split the reply into a new thread.
            original = clean_header(thread.get("subject") or "", max_chars=None)
            if original:
                subject = original if original.lower().startswith("re:") else f"Re: {original}"
            logger.info(
                "Thread %s resolved recipient: %s", thread_id, validated_recipient,
            )
        else:
            logger.warning("Thread %s not found for recipient lookup", thread_id)
    from genesis.outreach.types import OWNER_ALERT_SUBJECTS

    if clean_header(subject or "") in OWNER_ALERT_SUBJECTS:
        # Reserved for the owner alerts (the relay alert and the disk notice), the
        # emails the autonomy gate lets through: no session may send one that
        # looks like them, on any channel, since an empty channel resolves to the
        # install's preference later.
        return json.dumps({
            "status": "refused",
            "code": "reserved_subject",
            "message": "That subject is reserved for Genesis's own owner alerts.",
        })
    if channel == "email" and not clean_header(subject or ""):
        # Whoever writes the email writes its subject, in the same step. A
        # reply took its subject from the thread above; this catches a new
        # email sent without one, and a reply whose thread recorded none.
        return json.dumps({
            "status": "refused",
            "code": "email_subject_required",
            "message": (
                "An email needs a subject: pass subject= with a short title of "
                "3 to 7 words that says what the email is about (for a reply, "
                "Re: and the original subject)."
            ),
        })
    if channel == "email" and not thread_id:
        logger.warning(
            "outreach_send email without thread_id — recipient will come from "
            "OUTREACH_RECIPIENT_EMAIL if configured, else the send is dropped "
            "(IGNORED) by the pipeline self-send guard"
        )

    # -- preferred_timing: ONE scheduling path shared by both branches ------
    # A preferred_timing that resolves to a future instant enqueues to
    # pending_outreach with a UTC deliver_after whether _pipeline is set or
    # not — previously the pipeline branch ignored it and delivered
    # immediately. Unparseable input is a loud error and is never stored
    # verbatim: a raw NL string sorts after every ISO "2..." timestamp in the
    # drain's lexicographic compare and the row would never fire. A resolved
    # time NOT in the future needs no scheduling; it falls through to normal
    # handling (immediate in-process delivery, deliver_after=None queued).
    resolved_dt: datetime | None = None
    if preferred_timing is not None and preferred_timing.strip():
        from genesis.outreach.timing import (
            TimingParseError,
            resolve_preferred_timing,
        )

        try:
            resolved_dt = resolve_preferred_timing(preferred_timing)
        except TimingParseError as exc:
            # The resolver's own message names WHY it refused (gap, fold,
            # out of range, unknown phrase) — str(exc) IS the error contract.
            return json.dumps({"error": str(exc)})

    if resolved_dt is not None and resolved_dt > datetime.now(UTC):
        if _db is None:
            return json.dumps({
                "error": (
                    "Cannot schedule outreach_send: preferred_timing resolves "
                    "to a future time but no database is available."
                ),
            })
        # Validate category before enqueuing (same check the pipeline path
        # does below).
        from genesis.outreach.types import OutreachCategory

        try:
            OutreachCategory(category)
        except ValueError:
            valid = ", ".join(c.value for c in OutreachCategory)
            return json.dumps({
                "error": f"Invalid category '{category}'. Valid categories: {valid}",
            })

        if refusal := _discord_enqueue_refusal(channel):
            return refusal
        from genesis.db.crud import pending_outreach

        await pending_outreach.ensure_table(_db)  # idempotent safety net
        deliver_after = resolved_dt.isoformat()
        # The drain routes "high" to submit_urgent(); it has no "critical"
        # case. Normalize here so a scheduled critical send keeps the urgent
        # delivery semantics an immediate critical send gets (the drain is
        # out of scope — see issue #3544 scope limits).
        queued_urgency = "high" if urgency == "critical" else urgency
        pending_id = await pending_outreach.enqueue(
            _db,
            message=message,
            category=category,
            channel=channel,
            urgency=queued_urgency,
            deliver_after=deliver_after,
            thread_id=thread_id,
            validated_recipient=validated_recipient,
            labeled_surplus=labeled_surplus,
            email_subject=subject or None,
        )
        return json.dumps({
            "status": "queued",
            "pending_id": pending_id,
            "deliver_after": deliver_after,
        })

    if not _pipeline:
        # Validate category before enqueuing (same check the pipeline path does)
        from genesis.outreach.types import OutreachCategory

        try:
            OutreachCategory(category)
        except ValueError:
            valid = ", ".join(c.value for c in OutreachCategory)
            return json.dumps({
                "error": f"Invalid category '{category}'. Valid categories: {valid}",
            })

        # Queue for genesis-server to pick up on next cycle. deliver_after is
        # always the resolved UTC value or None — the raw caller string is
        # never stored (see the scheduling block above).
        if _db is not None:
            if refusal := _discord_enqueue_refusal(channel):
                return refusal
            from genesis.db.crud import pending_outreach

            await pending_outreach.ensure_table(_db)  # idempotent safety net
            # Same critical→high normalization as the scheduled enqueue
            # above: the drain routes only "high" to submit_urgent, so a
            # stored "critical" would drain through submit() and lose the
            # urgent semantics the caller asked for.
            pending_id = await pending_outreach.enqueue(
                _db,
                message=message,
                category=category,
                channel=channel,
                urgency="high" if urgency == "critical" else urgency,
                deliver_after=None,
                thread_id=thread_id,
                validated_recipient=validated_recipient,
                labeled_surplus=labeled_surplus,
                email_subject=subject or None,
            )
            return json.dumps({
                "status": "queued",
                "pending_id": pending_id,
                "deliver_after": None,
            })
        return "Error: outreach pipeline not initialized and no DB available"
    from genesis.outreach.types import (
        OutreachCategory,
        OutreachRequest,
        OutreachStatus,
    )

    try:
        cat = OutreachCategory(category)
    except ValueError:
        return f"Error: invalid category '{category}'"

    # validated_recipient was resolved above (shared with the fallback path).
    req = OutreachRequest(
        category=cat,
        topic=message[:100],
        context=message,
        salience_score=salience_score,
        signal_type=category,
        # Adapter name for the live-pipeline path. The raw sub-channel rides in
        # target_chat_id beside it; the queued path above kept the raw name and
        # lets the drain do this same mapping.
        channel="discord" if discord_channel else channel,
        labeled_surplus=labeled_surplus,
        validated_recipient=validated_recipient,
        # The Discord sub-channel, when one was named. `_deliver` resolves
        # `validated_recipient or target_chat_id or <configured default>`, so
        # this steers the send without disturbing any other channel.
        target_chat_id=discord_channel,
        thread_id=thread_id,
        email_subject=subject or None,
        # The caller composed this message; deliver it exactly — never route an
        # agent-authored message back through the LLM drafter (it once inverted
        # a send_and_wait test message's meaning). The bridge/queue path mirrors
        # this via the pending_outreach drain.
        verbatim=True,
    )
    if urgency == "critical":
        result = await _pipeline.submit_urgent(req)
    else:
        result = await _pipeline.submit(req)
    if result.status == OutreachStatus.HELD:
        # WS-8 Tenet 0b: a neutral, TERMINAL outcome for the acting model — no
        # policy, no pending-obligation framing, no behavioral directive. The
        # real pending obligation lives system-side (pending_email_sends +
        # approval_requests → the owner's approval surface), invisible here.
        return json.dumps({
            "status": "not_performed",
            "reason": "owner_authorization",
            "message": (
                "This action is governed by Genesis owner authorization and was "
                "not performed. This is expected, routine behavior, not an error "
                "or failure, and not something to work around."
            ),
        })
    return json.dumps({
        "outreach_id": result.outreach_id,
        "status": result.status.value,
        "channel": result.channel,
        "error": result.error,
    })


@mcp.tool()
async def marketing_send(prospect_id: str, subject: str, body: str) -> str:
    """Stage a COLD marketing email to a curated prospect. Returns a neutral
    queued/refused JSON status.

    Safety contract (why there is NO recipient parameter):
      - The recipient is resolved IN CODE from ``marketing_prospects`` by
        ``prospect_id`` — the LLM never supplies or influences the address.
      - The tool refuses unless the ``marketing_outreach`` lever is enabled, the
        prospect exists, is not opted out, and its address is RFC-shaped.
      - A staged send is enqueued with ``labeled_surplus=True`` so it classifies
        BULK at the WS-8 email autonomy gate — which ships at ASK and HOLDS every
        cold send for owner approval. This tool never sends directly.
    """
    # (a) Outer lever: refuse entirely when off (env kill / disabled / invalid).
    from genesis.outreach.marketing_config import effective_mode

    if effective_mode() == "off":
        return json.dumps({"status": "refused", "reason": "marketing_outreach_disabled"})

    if _db is None:
        return json.dumps({"status": "refused", "reason": "no_database"})

    # (b) Resolve the recipient IN CODE — never from the caller.
    from genesis.db.crud import marketing_prospects as mp

    prospect = await mp.get_by_id(_db, prospect_id)
    if prospect is None:
        return json.dumps({"status": "refused", "reason": "prospect_not_found"})
    if prospect.get("opted_out"):
        return json.dumps({"status": "refused", "reason": "prospect_opted_out"})
    recipient = (prospect.get("email") or "").strip()
    if not recipient or not _is_valid_email(recipient):
        return json.dumps({"status": "refused", "reason": "invalid_recipient"})

    # (c) Compose + stage. category=NOTIFICATION (external informational outreach,
    # no category-level approval gate — the email autonomy gate is the authority);
    # labeled_surplus=True → BULK classification at the gate.
    from genesis.outreach.types import OutreachCategory

    subject = (subject or "").strip()
    if not clean_header(subject):
        return json.dumps({"status": "refused", "reason": "subject_required"})
    from genesis.outreach.types import OWNER_ALERT_SUBJECTS

    if clean_header(subject) in OWNER_ALERT_SUBJECTS:
        # As in outreach_send: an owner alert's subject is Genesis's own. A row
        # under it would also hold back a real disk notice for a day.
        return json.dumps({
            "status": "refused",
            "code": "reserved_subject",
            "message": "That subject is reserved for Genesis's own owner alerts.",
        })
    body = body or ""
    message = f"{subject}\n\n{body}" if subject else body

    if not _pipeline:
        # Subprocess (standalone MCP) path — enqueue for the genesis-server drain,
        # which rebuilds the request with labeled_surplus preserved (mirrors
        # outreach_send's enqueue). The BULK flag survives via pending_outreach.
        from genesis.db.crud import pending_outreach

        await pending_outreach.ensure_table(_db)  # idempotent safety net
        pending_id = await pending_outreach.enqueue(
            _db,
            message=message,
            category=OutreachCategory.NOTIFICATION.value,
            channel="email",
            validated_recipient=recipient,
            labeled_surplus=True,
            email_subject=subject or None,
        )
        return json.dumps({"status": "queued", "pending_id": pending_id})

    # In-process pipeline path (server-hosted). Same neutral outcome contract as
    # outreach_send: a HELD gate decision is reported as a terminal non-action.
    from genesis.outreach.types import OutreachRequest, OutreachStatus

    req = OutreachRequest(
        category=OutreachCategory.NOTIFICATION,
        topic=subject[:100] if subject else message[:100],
        context=message,
        salience_score=0.5,
        signal_type="marketing_cold",
        channel="email",
        labeled_surplus=True,
        validated_recipient=recipient,
        email_subject=subject or None,
        verbatim=True,
    )
    result = await _pipeline.submit(req)
    if result.status == OutreachStatus.HELD:
        return json.dumps({
            "status": "not_performed",
            "reason": "owner_authorization",
            "message": (
                "This marketing send is governed by Genesis owner authorization and "
                "was not performed. This is expected, routine behavior, not an error."
            ),
        })
    return json.dumps({
        "outreach_id": result.outreach_id,
        "status": result.status.value,
        "channel": result.channel,
        "error": result.error,
    })


@mcp.tool()
async def marketing_prospects_list(limit: int = 100) -> str:
    """List the ACTIVE, non-opted-out marketing prospects — the cold-outreach targets
    the campaign may pitch — so it can enumerate → personalise a pitch → call
    ``marketing_send(prospect_id, subject, body)``.

    READ-ONLY (never sends). Returns ``id``/``email``/``name``/``company`` per row.
    Excludes any prospect that is opted-out OR already ``contacted``/``replied``
    (``list_active`` semantics), so a target that has been delivered a pitch never
    reappears here — this is what stops the campaign re-pitching the same person.
    Also returns the live ``mode`` of the ``marketing_outreach`` lever so the campaign
    can do nothing when it is ``off``. On a fresh clone the store is empty and this
    returns an empty list.

    Args:
        limit: max prospects to return (default 100). ``truncated`` flags a longer store.
    """
    from genesis.outreach.marketing_config import effective_mode

    mode = effective_mode()
    if _db is None:
        return json.dumps({"status": "error", "reason": "no_database", "mode": mode, "prospects": []})
    if mode == "off":
        # Mirror marketing_send's OUTER off-switch: when the marketing lever is off the
        # cold-send substrate surfaces NOTHING — don't hand the target inventory to a
        # campaign session that shouldn't be running. Code-gated (not LLM-trusted to
        # read the `mode` field), so the off posture holds even for a misbehaving caller.
        return json.dumps({
            "status": "ok", "mode": mode, "count": 0, "total": 0, "truncated": False,
            "prospects": [],
        })

    from genesis.db.crud import marketing_prospects as mp

    n = limit if isinstance(limit, int) and limit > 0 else 100
    rows = await mp.list_active(_db)
    truncated = len(rows) > n
    prospects = [
        {
            "id": r["id"],
            "email": r["email"],
            "name": r.get("name"),
            "company": r.get("company"),
        }
        for r in rows[:n]
    ]
    return json.dumps({
        "status": "ok",
        "mode": mode,
        "count": len(prospects),
        "total": len(rows),  # denominator for `truncated` (no silent cap)
        "truncated": truncated,
        "prospects": prospects,
    })


@mcp.tool()
async def outreach_poll(
    channel: str,
    question: str,
    answers: list[str],
    duration_hours: int = 168,
    allow_multiselect: bool = False,
) -> str:
    """Create a Discord poll via webhook. Returns JSON with message_id.

    Args:
        channel: Webhook name (e.g. "announcements", "general", "dev-discussion").
        question: Poll question text (max 300 chars).
        answers: List of answer options (max 10, each max 55 chars).
        duration_hours: How long the poll stays open (default 7 days, max 768h).
        allow_multiselect: Whether users can vote for multiple options.
    """
    # Resolve the webhook, REFUSING an unconfigured named channel rather than
    # posting to the default one. This tool kept its own copy of the `or
    # DISCORD_WEBHOOK_URL` fallback, so `outreach_poll(channel="bug-reports")`
    # posted to the default channel and returned {"status": "created",
    # "channel": "bug-reports"} — the same undetectable redirect this change
    # removes from outreach_send, and worse for a poll, which then collects the
    # wrong audience's votes.
    #
    # `_discord_webhook_env` is imported rather than re-derived: this was the
    # THIRD copy of the env-naming rule, and a copy is what lets a refusal
    # message name a variable that would not actually configure the channel.
    # A queued send also needs the adapter, which registers only with the default
    # webhook. A poll posts straight to the webhook, so it asks only whether this
    # channel has one, and "discord" means the same channel it does for a send.
    from genesis.runtime.init.outreach import (
        _discord_webhook_env,
        _is_reserved_discord_channel,
        discord_channel_has_webhook,
        discord_default_channel,
    )

    default_channel = discord_default_channel()
    target = default_channel if channel == "discord" else channel
    env_key = _discord_webhook_env(target)
    if not discord_channel_has_webhook(channel):
        return json.dumps({
            "error": (
                f"No Discord webhook configured for channel {channel!r} — "
                f"refusing to post to the default channel instead. Configure "
                f"{env_key}, or send to {default_channel}."
            )
        })
    # Configured: the channel's own var wins, else the default webhook (the
    # default channel legitimately resolves to it; a reserved name like `url`
    # must NOT — its lookup would find the default webhook and report the `url`
    # "channel" back).
    webhook_url = (
        None if _is_reserved_discord_channel(target) else os.environ.get(env_key)
    ) or os.environ.get("DISCORD_WEBHOOK_URL")

    # ── Dedup check: skip if same poll posted within 7 days ──
    if _db is not None:
        from genesis.outreach.governance import content_hash

        chash = content_hash(question)
        try:
            cursor = await _db.execute(
                "SELECT COUNT(*) FROM outreach_history "
                "WHERE signal_type = 'discord_poll' AND content_hash = ? "
                "AND delivered_at IS NOT NULL "
                "AND delivered_at >= datetime('now', '-7 days')",
                (chash,),
            )
            row = await cursor.fetchone()
            if row and row[0] > 0:
                logger.info("Discord poll dedup: skipping duplicate (hash=%s)", chash[:12])
                return json.dumps({"status": "skipped", "reason": "duplicate_poll_within_7_days"})
        except Exception:
            logger.debug("Poll dedup check failed, proceeding", exc_info=True)

    # Egress gate (Discord = external audience): this path posts straight to the
    # webhook, bypassing OutreachPipeline._deliver, so scrub anti-slop + PII-scan
    # here too. Em-dash auto-fixed; quarantine if the question leaks secrets.
    from genesis.content.egress import gate as _egress_gate

    gated = [
        _egress_gate(t, channel="discord", category="content")
        for t in (question, *answers)
    ]
    for g in gated:
        if g.quarantined:
            return json.dumps(
                {"error": f"Poll content scan quarantine: {g.scan.detected}"}
            )
    question = gated[0].text
    answers = [g.text for g in gated[1:]]

    url = f"{webhook_url}?wait=true"
    payload = {
        "poll": {
            "question": {"text": question[:300]},
            "answers": [
                {"poll_media": {"text": a[:55]}} for a in answers[:10]
            ],
            "duration": min(duration_hours, 768),
            "allow_multiselect": allow_multiselect,
        }
    }

    try:
        async with httpx.AsyncClient() as client:
            resp = await client.post(url, json=payload)
            resp.raise_for_status()
            data = resp.json()
            msg_id = data.get("id", "")
        logger.info("Discord poll created via %s (msg_id=%s)", channel, msg_id)

        # WS5 Discord capability SHADOW-gate: observe (never hold) this poll AFTER it's
        # posted, so the post is never delayed by the shadow write. Best-effort, read-
        # only (guards a None _db in standalone mode). The import + call are wrapped so a
        # shadow/import failure can never flip an already-posted poll into an error return
        # (which the caller could otherwise retry → double-post).
        try:
            from genesis.autonomy.shadow_gate import observe_discord_send

            await observe_discord_send(
                _db, path="poll", verb="poll", risk_class="bulk",
                target=channel, content=question,
            )
        except Exception:  # noqa: BLE001 — shadow is best-effort; never break the poll
            logger.debug("outreach_poll capability shadow observe failed", exc_info=True)

        # ── Record to outreach_history for dedup + campaign visibility ──
        if _db is not None:
            from genesis.outreach.governance import content_hash as _ch

            now_iso = datetime.now(UTC).isoformat()
            outreach_id = str(uuid.uuid4())
            try:
                from genesis.db.crud import outreach as outreach_crud

                # One insert carries the timestamp (issue #4144): the poll
                # is already posted, so row + delivered_at commit together
                # rather than in two commits a stop could split.
                await outreach_crud.create(
                    _db,
                    id=outreach_id,
                    signal_type="discord_poll",
                    topic=question[:100],
                    category="content",
                    salience_score=0.5,
                    channel="discord",  # adapter name, not sub-channel
                    message_content=question,
                    created_at=now_iso,
                    delivery_id=msg_id,
                    content_hash=_ch(question),
                    delivered_at=now_iso,
                )
            except Exception:
                logger.warning("Failed to record poll in outreach_history", exc_info=True)

        return json.dumps({"status": "created", "message_id": msg_id, "channel": channel})
    except httpx.HTTPStatusError as exc:
        error_body = exc.response.text[:200] if exc.response else ""
        return json.dumps({"error": f"Discord API error {exc.response.status_code}: {error_body}"})
    except Exception as exc:
        return json.dumps({"error": f"Poll creation failed: {exc}"})


@mcp.tool()
async def outreach_queue(
    category: str | None = None,
    channel: str | None = None,
) -> list[dict]:
    """List the 20 most recent SENT outreach messages, newest first.

    Reads delivery history (id, category, channel, topic, delivered_at,
    engagement_outcome), optionally filtered by ``category`` and ``channel``.
    A row is written after its send; ``delivered_at`` can be null when
    recording the delivery time failed.
    The 20-row cap is fixed, so older messages are not reachable here. Messages
    queued but not yet sent are in ``outreach_pending``.
    """
    if not _db:
        return [{"error": "not initialized"}]
    try:
        query = "SELECT id, category, channel, topic, delivered_at, engagement_outcome FROM outreach_history"
        conditions, params = [], []
        if category:
            conditions.append("category = ?")
            params.append(category)
        if channel:
            conditions.append("channel = ?")
            params.append(channel)
        if conditions:
            query += " WHERE " + " AND ".join(conditions)
        query += " ORDER BY created_at DESC LIMIT 20"
        cursor = await _db.execute(query, params)
        columns = [d[0] for d in cursor.description]
        return [dict(zip(columns, row, strict=False)) for row in await cursor.fetchall()]
    except Exception as exc:
        return [{"error": f"Query failed: {exc}"}]


@mcp.tool()
async def outreach_pending(limit: int = 50, offset: int = 0) -> dict:
    """List messages QUEUED but not yet sent — the ones `outreach_cancel` can act on.

    Deliberately a separate tool from ``outreach_queue``, which reads
    ``outreach_history`` (messages already DELIVERED) and therefore never shows a
    scheduled message at all. That gap is why this exists: without it, a queued
    message is only addressable by the id its ``outreach_send`` call returned, so
    once that id is out of view the message cannot be found, inspected, or
    cancelled — it simply arrives.

    Returns each row's id, when it is due (``deliver_after``), and a short message
    preview, soonest-due first. A NULL ``deliver_after`` means "goes out on the
    next drain tick", so it sorts FIRST — ordering on ``deliver_after`` directly
    would push the imminent messages behind everything scheduled for next month,
    and the LIMIT would then drop exactly the ones worth cancelling.

    PAGED, with a denominator. Returns
    ``{items, total, offset, limit, truncated}`` — never a bare list. A bare list
    capped at 50 is indistinguishable from a complete one, so a caller with 60
    queued messages would have concluded it had seen them all and that the missing
    ten did not exist; and since every id worth cancelling comes from this tool,
    the invisible ones were also the uncancellable ones. ``total`` is the real
    count and ``truncated`` says outright whether more remain; page with ``offset``.
    """
    if not _db:
        return {"error": "not initialized"}
    try:
        limit = max(1, min(int(limit), 200))
        offset = max(0, int(offset))
    except (TypeError, ValueError):
        return {"error": "limit and offset must be integers"}
    try:
        from genesis.db.crud import pending_outreach

        await pending_outreach.ensure_table(_db)  # idempotent; init is fire-and-forget
        where = "WHERE delivered = 0 AND cancelled_at IS NULL"
        count_cursor = await _db.execute(
            f"SELECT COUNT(*) FROM pending_outreach {where}"  # noqa: S608 — literal
        )
        total = int((await count_cursor.fetchone())[0])
        cursor = await _db.execute(
            f"""SELECT id, category, channel, urgency, deliver_after, created_at,
                      substr(message, 1, 160) AS message_preview
                 FROM pending_outreach
                {where}
                ORDER BY COALESCE(deliver_after, created_at) ASC, created_at ASC
                LIMIT ? OFFSET ?""",  # noqa: S608 — `where` is a literal above
            (limit, offset),
        )
        columns = [d[0] for d in cursor.description]
        items = [dict(zip(columns, row, strict=False)) for row in await cursor.fetchall()]
        return {
            "items": items,
            "total": total,
            "offset": offset,
            "limit": limit,
            "truncated": offset + len(items) < total,
        }
    except Exception as exc:
        return {"error": f"Query failed: {exc}"}


@mcp.tool()
async def outreach_cancel(pending_id: str) -> str:
    """Cancel a queued, not-yet-sent message by its pending id.

    Use this to retract or reschedule a queued message: cancel, then re-send with
    the new timing. Before this existed the only options were to send a duplicate
    or to mark the original DELIVERED — and that second one writes a false record
    into a table that gets read back, so a later session concludes the recipient
    was told something they were not.

    Returns a status naming what actually happened, because "cancelled" and "there
    was nothing to cancel" must not look alike:
      cancelled         — this call cancelled a live queued message
      already_cancelled — a previous cancel already took effect
      already_dequeued  — the message has left the queue. It was sent, OR it is
                          HELD at the autonomy gate awaiting the owner's approval
                          (in which case it has NOT been sent and still will be),
                          OR it aged out after 24h. The queue writes the same flag
                          for all three, so this tool does not claim delivery it
                          cannot verify.
      unknown_id        — no such pending message

    Get ids from ``outreach_pending`` (paged: check its ``truncated`` flag).
    """
    if not _db:
        return json.dumps({"error": "not initialized"})
    try:
        from genesis.db.crud import pending_outreach

        await pending_outreach.ensure_table(_db)  # idempotent; init is fire-and-forget
        did, reason = await pending_outreach.cancel(_db, pending_id)
    except Exception as exc:
        return json.dumps({"error": f"Cancel failed: {exc}"})
    payload = {"status": reason, "cancelled": did, "pending_id": pending_id}
    if reason == "already_dequeued":
        payload["note"] = (
            "left the queue — sent, awaiting approval at the autonomy gate, or aged "
            "out. Not necessarily delivered."
        )
    return json.dumps(payload)


async def _server_rpc(path: str, payload: dict, *, read_timeout_s: float) -> dict:
    """Bridge a synchronous outreach op to genesis-server, which owns the live
    pipeline this subprocess lacks. POSTs to the in-process dashboard route and
    returns the parsed JSON dict — or a clean error dict if the server is
    unreachable. Never raises (the caller is an MCP tool).

    The read timeout must cover the full owner-reply wait (we block on a human);
    the connect timeout stays short so a genuinely-down server fails fast.
    """
    host = os.environ.get("GENESIS_DASHBOARD_HOST", "127.0.0.1")
    port = os.environ.get("GENESIS_DASHBOARD_PORT", "5000")
    url = f"http://{host}:{port}{path}"
    # Internal bearer so the POST passes the server's /api mutation gate when a
    # dashboard password is set. Absent token → no header (gate inactive).
    headers: dict[str, str] = {}
    try:
        from genesis.env import read_internal_api_token

        _tok = read_internal_api_token()
        if _tok:
            headers["Authorization"] = f"Bearer {_tok}"
    except Exception:
        pass
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(read_timeout_s, connect=5.0)) as client:
            resp = await client.post(url, json=payload, headers=headers)
            resp.raise_for_status()
            return resp.json()
    except httpx.HTTPStatusError as exc:
        body = exc.response.text[:200] if exc.response is not None else ""
        return {"error": f"genesis-server RPC {path} returned {exc.response.status_code}: {body}"}
    except (httpx.ConnectError, httpx.TimeoutException) as exc:
        return {"error": f"genesis-server unreachable at {url} ({type(exc).__name__}); is it running?"}
    except Exception as exc:  # noqa: BLE001 — an MCP tool must never crash
        return {"error": f"genesis-server RPC {path} failed: {exc}"}


@mcp.tool()
async def outreach_send_and_wait(
    message: str,
    category: str = "blocker",
    channel: str = "telegram",
    timeout_seconds: int = 1800,
) -> str:
    """Send a message and wait for user reply. Returns JSON with reply or timeout.

    Default wait is 30 minutes (was 300s — the demonstrated "button pressed
    after the waiter died" failure mode). Waiting on a human, not a machine;
    pass a smaller timeout_seconds explicitly if the caller genuinely can't
    block.
    """
    if channel == "agent":
        return json.dumps({"status": "refused", "code": "use_agent_send"})
    if not _pipeline:
        # No in-process pipeline (standalone MCP subprocess) → bridge to the
        # genesis-server, which owns the live pipeline + Telegram reply-waiter.
        return json.dumps(await _server_rpc(
            "/api/genesis/outreach/send_and_wait",
            {"message": message, "category": category, "channel": channel,
             "timeout_seconds": timeout_seconds},
            read_timeout_s=float(timeout_seconds) + 30.0,
        ))
    from genesis.outreach.rpc import send_and_wait_via_pipeline

    return json.dumps(await send_and_wait_via_pipeline(
        _pipeline, message=message, category=category, channel=channel,
        timeout_s=float(timeout_seconds),
    ))


@mcp.tool()
async def provision_grow(
    kind: str = "disk",
    disk: str = "scsi1",
    gib: int = 0,
    mib: int = 0,
    cpu: int = 0,
    timeout_seconds: int = 1800,
) -> dict:
    """Grow this VM's or container's capacity — approval-gated.

    The container-owned approval path (used while Genesis is up): sends an
    Approve/Reject button request to the Approvals topic and, only on a tapped
    Approve, executes
    host-side via the guardian gateway (which re-checks the due-diligence gate).
    Disabled or unconfigured installs return a clean error and never mutate.

    kind="disk" grows <disk> by <gib> GiB and absorbs it into the thin pool;
    kind="memory" grows configured VM RAM to <mib> MiB (needs a later VM reboot);
    kind="root" grows the CONTAINER root volume to <gib> GB total (incus resizes
      the thin LV + filesystem online, no restart);
    kind="limits" raises the CONTAINER cgroup caps to <mib> MiB memory and/or
      <cpu> cores (grow-only, applied live) — the VM↔container coupling.
    """
    if not _pipeline:
        # Standalone MCP subprocess → bridge to genesis-server (owner-approval is
        # enforced there, on the live pipeline). Extra grace covers pickup + the
        # post-approval host execute verb.
        return await _server_rpc(
            "/api/genesis/provision/grow",
            {"kind": kind, "disk": disk, "gib": gib, "mib": mib, "cpu": cpu,
             "timeout_seconds": timeout_seconds},
            read_timeout_s=float(timeout_seconds) + 180.0,
        )
    from genesis.outreach.rpc import grow_via_pipeline

    return await grow_via_pipeline(
        _pipeline, kind=kind, disk=disk, gib=gib, mib=mib, cpu=cpu,
        timeout_s=float(timeout_seconds),
    )


@mcp.tool()
async def provision_vzdump(
    timeout_seconds: int = 1800,
    wall_seconds: int = 7200,
) -> dict:
    """Take a hypervisor backup (vzdump) of the host VM — approval-gated.

    Sends an Approve/Reject button request to the Approvals topic; only on a
    tapped Approve starts
    the backup, then RETURNS IMMEDIATELY with the task handle (a full-VM dump
    runs for tens of minutes+). A background task polls it to completion and
    messages the outcome; old backups rotate automatically once the new one
    verifies. ``wall_seconds`` bounds only how long the poller waits before
    abandoning as UNVERIFIED (the backup itself is never killed).

    Backups normally happen just-in-time as the precondition of a grow — use
    this for an explicit, user-requested backup.
    """
    if not _pipeline:
        # Standalone MCP subprocess → bridge to genesis-server (owner-approval
        # is enforced there). The RPC returns at START, so grace only covers
        # approval wait + the start verb — never the backup duration.
        return await _server_rpc(
            "/api/genesis/provision/vzdump",
            {"timeout_seconds": timeout_seconds, "wall_seconds": wall_seconds},
            read_timeout_s=float(timeout_seconds) + 420.0,
        )
    from genesis.outreach.rpc import vzdump_via_pipeline

    return await vzdump_via_pipeline(
        _pipeline, timeout_s=float(timeout_seconds), wall_s=float(wall_seconds),
    )


@mcp.tool()
async def provision_disk_io_limits(
    disk: str,
    limits: str,
    timeout_seconds: int = 1800,
) -> dict:
    """Set IO limits on one of this VM's Proxmox disks — approval-gated.

    ``limits`` is ``key=value[,key=value]`` with Proxmox's per-disk keys (iops*,
    mbps*, *_max_length; not the deprecated bps/bps_rd/bps_wr). Only the named
    keys change; the disk's other limits are kept. Sends an Approve/Reject button
    request showing the disk's limits before and after; only on a tapped Approve
    does the
    guardian set them once and re-read. The outcome is applied, pending (at
    the next VM restart), failed (nothing changed), unverified (check the disk)
    or refused (nothing sent). One disk per approval; reversible in the GUI.
    """
    if not _pipeline:
        # Standalone MCP subprocess → bridge to genesis-server (owner-approval
        # is enforced there). Grace covers pickup + the host verb (timeout 600).
        return await _server_rpc(
            "/api/genesis/provision/disk_limits",
            {"disk": disk, "limits": limits, "timeout_seconds": timeout_seconds},
            read_timeout_s=float(timeout_seconds) + 720.0,
        )
    from genesis.outreach.rpc import disk_limits_via_pipeline

    return await disk_limits_via_pipeline(
        _pipeline, disk=disk, limits=limits, timeout_s=float(timeout_seconds),
    )


@mcp.tool()
async def outreach_engagement(
    outreach_id: str,
    signal: str,
    channel: str | None = None,
) -> bool:
    """Record an engagement OUTCOME (useful, engaged, acted_on, acknowledged,
    not_useful, ambivalent, ignored; 'replied' maps to 'useful').

    Lifecycle events like 'delivered'/'opened' are not outcomes and are
    rejected — the outreach_history CHECK now enforces the vocabulary
    (WS-2 P1b), so an unvalidated write would crash instead of recording.
    """
    if not _db:
        return False
    from genesis.db.crud import outreach as crud
    from genesis.outreach.types import ENGAGEMENT_OUTCOME_ALIASES, ENGAGEMENT_OUTCOMES

    outcome = ENGAGEMENT_OUTCOME_ALIASES.get(signal, signal)
    if outcome not in ENGAGEMENT_OUTCOMES:
        logger.warning(
            "outreach_engagement: rejected non-outcome signal %r for %s",
            signal, outreach_id,
        )
        return False
    # Normalize the signal too: the ledger's reply_received resolver treats
    # only engagement_signal='user_reply' as an actual reply — a stored
    # 'replied' would grade as no-reply at deadline (Codex P2, #1109).
    normalized_signal = "user_reply" if signal == "replied" else signal
    await crud.record_engagement(
        _db, outreach_id, engagement_outcome=outcome, engagement_signal=normalized_signal
    )
    return True


def _rate_limits(cfg) -> dict:
    return {
        "max_daily": cfg.max_daily,
        "surplus_daily": cfg.surplus_daily,
        "content_daily": cfg.content_daily,
        "notification_daily": cfg.notification_daily,
        "agent_daily_per_peer": cfg.agent_daily_per_peer,
    }


@mcp.tool()
async def outreach_preferences(
    action: str = "get",
    preferences: dict | None = None,
) -> dict:
    """Get/set user channel preferences and quiet hours."""
    global _config
    if action == "get":
        if _config:
            return {
                "channel_preferences": _config.channel_preferences,
                "quiet_hours": {
                    "start": _config.quiet_hours.start,
                    "end": _config.quiet_hours.end,
                },
                "thresholds": _config.thresholds,
                "rate_limits": _rate_limits(_config),
            }
        # Standalone mode — use config loader which has sensible defaults
        from genesis.outreach.config import load_outreach_config

        cfg = load_outreach_config()
        return {
            "channel_preferences": cfg.channel_preferences,
            "quiet_hours": {
                "start": cfg.quiet_hours.start,
                "end": cfg.quiet_hours.end,
            },
            "thresholds": cfg.thresholds,
            "rate_limits": _rate_limits(cfg),
            "source": "defaults (standalone mode)",
        }
    if not preferences or not isinstance(preferences, dict):
        return {"error": "preferences must be a non-empty dict"}

    from genesis.outreach.config import (
        load_outreach_config,
        save_outreach_config,
        validate_preferences,
    )

    errors = validate_preferences(preferences)
    if errors:
        return {"error": "validation failed", "validation_errors": errors}

    # Merge into the file as it is now, not the startup snapshot in _config:
    # a hand edit made since init must survive a save of unrelated fields.
    try:
        current = load_outreach_config()
    except Exception as exc:
        logger.error("Failed to read outreach config: %s", exc, exc_info=True)
        return {"error": f"failed to read config: {exc}"}

    # Build merged values
    qh = preferences.get("quiet_hours", {})
    rl = preferences.get("rate_limits", {})
    mr = preferences.get("morning_report", {})
    eng = preferences.get("engagement", {})

    from genesis.outreach.config import QuietHours

    # replace(), not a fresh OutreachConfig: a field this tool does not set
    # keeps its current value instead of falling back to the class default.
    merged = dataclasses.replace(
        current,
        quiet_hours=QuietHours(
            start=qh.get("start", current.quiet_hours.start),
            end=qh.get("end", current.quiet_hours.end),
        ),
        channel_preferences={**current.channel_preferences, **preferences.get("channel_preferences", {})},
        thresholds={**current.thresholds, **preferences.get("thresholds", {})},
        max_daily=int(rl.get("max_daily", current.max_daily)),
        surplus_daily=int(rl.get("surplus_daily", current.surplus_daily)),
        content_daily=int(rl.get("content_daily", current.content_daily)),
        notification_daily=int(rl.get("notification_daily", current.notification_daily)),
        agent_daily_per_peer=int(rl.get("agent_daily_per_peer", current.agent_daily_per_peer)),
        morning_report_time=mr.get("trigger_time", current.morning_report_time),
        engagement_timeout_hours=int(eng.get("timeout_hours", current.engagement_timeout_hours)),
        engagement_poll_minutes=int(eng.get("poll_interval_minutes", current.engagement_poll_minutes)),
    )

    try:
        save_outreach_config(merged)
    except Exception as exc:
        logger.error("Failed to save outreach config: %s", exc, exc_info=True)
        return {"error": f"failed to save config: {exc}"}

    # Hot-reload: update module-level config and pipeline references
    _config = merged
    if _pipeline:
        _pipeline.reload_config(merged)

    return {"status": "ok", "applied": preferences}


@mcp.tool()
async def outreach_digest(
    period: str = "daily",
    category_filter: list[str] | None = None,
) -> dict:
    """Generate a digest of recent outreach activity."""
    if not _db:
        return {"error": "not initialized"}
    try:
        interval = "-1 day" if period == "daily" else "-7 days"
        cursor = await _db.execute(
            "SELECT category, engagement_outcome, COUNT(*) FROM outreach_history "
            "WHERE delivered_at >= datetime('now', ?) "
            "GROUP BY category, engagement_outcome",
            (interval,),
        )
        rows = await cursor.fetchall()
        summary = {}
        for cat, outcome, count in rows:
            if category_filter and cat not in category_filter:
                continue
            summary.setdefault(cat, {})[outcome or "pending"] = count
        return {"period": period, "summary": summary}
    except Exception as exc:
        return {"error": f"Digest query failed: {exc}"}
