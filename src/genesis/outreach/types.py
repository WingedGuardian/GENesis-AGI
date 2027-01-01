"""Outreach domain types — enums, requests, results."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from genesis.peers.outbox import PeerEnvelope


class OutreachCategory(StrEnum):
    """Outreach message categories. Must match DB CHECK constraint on outreach_history."""

    BLOCKER = "blocker"
    ALERT = "alert"
    SURPLUS = "surplus"
    DIGEST = "digest"
    # Autonomous CLI approval prompts. Routed to the "Approvals" supergroup
    # topic with inline ✅ buttons. Added via the outreach_history CHECK
    # constraint migration in db/schema/_migrations.py (_migrate_add_columns).
    APPROVAL = "approval"
    # Content pipeline drafts for user review. Routed to the "Content Review"
    # supergroup topic. User approves before external publishing.
    CONTENT = "content"
    # Ego notifications — informational messages that don't need user approval.
    # Routed through the outreach pipeline with governance (dedup, rate limit,
    # quiet hours) but no approval gate. Added in PR #530.
    NOTIFICATION = "notification"
    # Marketing campaign updates — the campaign's tick digest / reply pings.
    # Routed to a dedicated "Marketing" supergroup topic (never the shared
    # Morning Reports topic that 'digest' lands in). Must match the DB CHECK
    # constraint on outreach_history (see db/schema/_migrations.py — the
    # 'marketing' table-rebuild block) AND carry a delivery threshold (see
    # config/outreach.yaml thresholds.marketing) so an owner-facing digest is
    # never dropped by the default salience gate.
    MARKETING = "marketing"


class OutreachStatus(StrEnum):
    PENDING = "pending"
    REJECTED = "rejected"
    DRAFTED = "drafted"
    DELIVERED = "delivered"
    ENGAGED = "engaged"
    IGNORED = "ignored"
    FAILED = "failed"
    # Outbound external action held by the WS-8 autonomy capability gate —
    # not delivered, pending owner approval. Distinct from FAILED (this is not
    # an error) and PENDING (not queued for automatic retry).
    HELD = "held"


# Canonical set of engagement_outcome values that count as genuine POSITIVE
# engagement, for grading and metrics. Writers drifted this vocabulary over time:
# a reply writes 'useful', the dashboard /engage endpoint writes 'engaged', and
# behavioural signals write 'acted_on'/'acknowledged'. Every consumer that scores
# "did the user engage" MUST reference this ONE set — hardcoding it per-consumer is
# exactly what caused the drift (the reconciler and the awareness collector
# compared only 'engaged' and so mis-graded every real reply; harvest omitted
# 'engaged'; the dashboard snapshot omitted acted_on/acknowledged). This is
# deliberately NOT the inverse of the outreach spam-throttle, which counts
# 'ignored' (a 24h no-reply) and is governed separately.
POSITIVE_ENGAGEMENT_OUTCOMES: frozenset[str] = frozenset(
    {"useful", "engaged", "acted_on", "acknowledged"}
)

# SQL IN-list rendering of the positive set, sorted for deterministic queries.
# Values are trusted module constants (no user input) — safe to inline into a
# query string. Every SQL consumer references this instead of re-deriving it.
POSITIVE_ENGAGEMENT_SQL_IN: str = ", ".join(f"'{o}'" for o in sorted(POSITIVE_ENGAGEMENT_OUTCOMES))

# The FULL engagement_outcome vocabulary — must match the enforcing CHECK on
# outreach_history (WS-2 P1b rebuild; NULL is allowed via column nullability,
# not membership). Every writer that accepts an outcome from outside
# (MCP tool, dashboard endpoint) validates against THIS set before writing;
# with the CHECK now enforcing, an unvalidated passthrough would surface as
# an IntegrityError instead of a polite rejection.
ENGAGEMENT_OUTCOMES: frozenset[str] = POSITIVE_ENGAGEMENT_OUTCOMES | frozenset(
    {"not_useful", "ambivalent", "ignored"}
)

# Legacy/foreign outcome spellings accepted at the edges and normalized to
# the canonical vocabulary ('replied' predates the signal column; lifecycle
# values like 'delivered'/'opened' are NOT outcomes and are rejected).
ENGAGEMENT_OUTCOME_ALIASES: dict[str, str] = {"replied": "useful"}

# Signals stamped by AUTOMATION, not by a human judgment: the 24h timeout
# verdict, the implicit-activity upgrade, and the morning-report auto-ack.
# A real user reply is strictly stronger evidence than any of these, so the
# reply→engagement bridge may overwrite them; human-set outcomes (Telegram
# button presses → 'acted_on'/'acknowledged', manual MCP/dashboard sets)
# are never overwritten.
MECHANICAL_ENGAGEMENT_SIGNALS: frozenset[str] = frozenset(
    {"timeout", "implicit_activity", "auto_digest"}
)

# SQL IN-list rendering (same trusted-constant rationale as
# POSITIVE_ENGAGEMENT_SQL_IN above).
MECHANICAL_ENGAGEMENT_SIGNALS_SQL_IN: str = ", ".join(
    f"'{s}'" for s in sorted(MECHANICAL_ENGAGEMENT_SIGNALS)
)

# ── External-vs-owner outreach: which rows count toward engagement ───────────
# Engagement metrics ("how much of our outreach got a reaction") must measure
# EXTERNAL outreach only. If the denominator counts owner-facing housekeeping,
# the ratio collapses toward zero (the 2026-08 strategic-reflection artifact:
# ~71 of ~79 rows were relay housekeeping, so engagement read ~0% while real
# external content had normal reactions).
#
# CHANNEL — not category — is the reliable signal. Category is overloaded:
# 'notification' is an owner ping on Telegram but a genuine PROSPECT reply on
# email (MAIL_REPLY.md); 'content' spans Discord posts (external) and Telegram
# content-review drafts (owner-facing). But every message Genesis sends TO ITS
# OWNER — approvals, digests, blockers, alerts, reflections, review drafts —
# goes out over Telegram or voice (HA TTS spoken in the owner's home — the owner
# IS the recipient; see pipeline.py egress-gate + shadow_gate.py), while genuine
# external touches go to Discord / email / (future) other public channels. So the
# owner surface is the Telegram and voice channels.
#
# We EXCLUDE the owner-facing channels (rather than allowlist external ones), so
# a NEW external channel counts automatically. The tradeoff: a NEW OWNER-facing
# delivery channel (e.g. a future owner-directed email digest) MUST be added
# here, or its rows would be miscounted as external outreach.
# Same-owner machine conversations also stay outside human engagement scoring.
# This set is a metric exclusion, never an authority/origin classifier.
# The fixed subject of an owner-relay alert. With the ALERT category and the
# configured owner address, the autonomy gate lets it through
# (OutreachPipeline._owner_relay_alert); outreach_send refuses it for sessions.
OWNER_RELAY_ALERT_SUBJECT = "A relayed session acted on your behalf"
# The fixed subject of the remediation registry's disk notice (one per episode;
# runtime/init/autonomy.py queues it). The pending drain routes it as it does a
# relay alert: an available owner channel, and its queue row the one retry owner.
OWNER_DISK_NOTICE_SUBJECT = "Genesis disk cleanup"
# The owner alerts: each goes to the owner only, its email skips the autonomy
# gate when it is addressed to the configured owner, and no session may send
# one (outreach_send refuses these subjects).
OWNER_ALERT_SUBJECTS = (OWNER_RELAY_ALERT_SUBJECT, OWNER_DISK_NOTICE_SUBJECT)

OWNER_FACING_CHANNELS: frozenset[str] = frozenset({"telegram", "voice", "agent"})

# SQL IN-list rendering (same trusted-constant rationale as
# POSITIVE_ENGAGEMENT_SQL_IN above). Trusted module constant — safe to inline.
OWNER_FACING_CHANNELS_SQL_IN: str = ", ".join(f"'{c}'" for c in sorted(OWNER_FACING_CHANNELS))


class GovernanceVerdict(StrEnum):
    ALLOW = "allow"
    DENY = "deny"
    BYPASS = "bypass"


@dataclass(frozen=True)
class OutreachRequest:
    category: OutreachCategory
    topic: str
    context: str
    salience_score: float
    signal_type: str = ""
    channel: str | None = None
    drive_alignment: str | None = None
    labeled_surplus: bool = False
    source_id: str | None = None
    # When set, overrides the pipeline's default recipient for this
    # delivery. Used by thread-aware email routing to send replies
    # to the correct per-thread recipient.
    validated_recipient: str | None = None
    # Email thread this send belongs to, when known. Carried through to
    # _deliver so the WS-8 autonomy gate can classify reply-vs-cold for the
    # capability matrix. None for non-thread / cold sends.
    thread_id: str | None = None
    # An email's subject line: a short title, never derived from the body.
    # Set by the caller when it has one; otherwise the pipeline writes one
    # from the email before the autonomy gate, so the owner approves the
    # subject that is sent. Ignored on every other channel.
    email_subject: str | None = None
    # When True, `submit()` skips the LLM ContentDrafter and delivers
    # `context` verbatim (still governed, deduped, formatted). Use for
    # machine-generated FACTUAL notifications (task status, health) that must
    # be conveyed exactly and must never be creatively rewritten. Governance
    # runs before the drafter, so this only removes the LLM step. Invariant:
    # `context` should carry the message when verbatim=True; if it is empty,
    # submit() falls back to `topic` so an empty string is never delivered.
    verbatim: bool = False
    # When set, the voice (spoken-aloud) fan-out speaks THIS text instead of the
    # delivered `formatted.text`. Lets a notification carry a short, factual
    # TL;DR for the ear (no file paths / tokens / commands read aloud) while
    # the text channel keeps full detail. None → voice speaks the full text
    # (unchanged behavior for every existing caller).
    voice_text: str | None = None
    # WS-2 P1b: the originating pipeline's stated confidence that this send
    # gets a reply, in [0.01, 0.99]. Carried into the ledger prediction hook
    # at delivery; None → the prediction rides the policy_prior lane (a
    # measured base-rate seed, NOT 0.5 — see ledger/writers.py).
    stated_confidence: float | None = None
    # Per-request RECIPIENT OVERRIDE. ``_deliver`` resolves
    # ``validated_recipient or target_chat_id or self._recipients[channel]``
    # (pipeline.py) — that resolution is CHANNEL-AGNOSTIC, so this field is
    # meaningful on every channel, not just Telegram. Two live users:
    #
    #   TELEGRAM — origin-targeted delivery: a numeric chat id as a string (a DM
    #   user id, or the forum supergroup id), paired with ``target_thread_id``
    #   (the forum topic id; None for a DM), so a background session's result
    #   returns to the exact conversation that asked for it.
    #
    #   DISCORD — the SUB-CHANNEL name (``"announcements"``). This is the ONLY
    #   mechanism carrying it, on BOTH paths: ``outreach_send`` for a live send
    #   and ``scheduler.py`` for a drained ``pending_outreach`` row. Do not
    #   "simplify" the resolution in ``_deliver`` to a telegram-only branch —
    #   that silently reverts PR #1854 and every test still passes, because the
    #   tests assert on the OutreachRequest rather than on delivery.
    target_chat_id: str | None = None
    target_thread_id: int | None = None
    # False = on delivery failure, do NOT hand the retry to the deferred-work
    # queue. For callers that carry their OWN durable retry — the alert-queue
    # drain (14-day file queue, retried every awareness tick) and the recovery
    # worker's own re-submissions (the failing row stays open via
    # reset_to_pending) — a deferral makes TWO independent retriers own one
    # delivery, and each success is the other's duplicate. MEASURED incident
    # class: a double-paged OOM alert on 2026-09-05 (issue #1781 — recovery
    # delivered at 08:31:57, the kept queue entry resent at 08:35:42) and the
    # 2026-07 outage's 690 duplicate deferred rows. Deliberately NOT the
    # inverse design (unlink the queue entry on deferral): recovery's whole
    # retry budget is ~82 minutes before it discards the row, so that trade
    # swaps a duplicate for a DROPPED page on any outage longer than that.
    defer_retry: bool = True
    # Stable addressed identity survives the existing pending/deferred queues.
    peer_envelope: PeerEnvelope | None = None


@dataclass(frozen=True)
class GovernanceResult:
    verdict: GovernanceVerdict
    reason: str
    checks_passed: list[str] = field(default_factory=list)
    checks_failed: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class OutreachResult:
    outreach_id: str
    status: OutreachStatus
    channel: str
    message_content: str
    delivery_id: str | None = None
    governance_result: GovernanceResult | None = None
    error: str | None = None
    # Destination of the delivered message (Telegram): lets send-and-wait
    # scope standalone-text resolution to the prompt's own chat+topic.
    chat_id: str | None = None
    thread_id: int | None = None
    # Email: recipients the server refused on a partly accepted send (normalized).
    # The send still reads DELIVERED; per-recipient follow-ups skip these.
    refused_recipients: tuple[str, ...] = ()


@dataclass(frozen=True)
class FreshEyesResult:
    approved: bool
    score: float
    reason: str
    model_used: str


#: Discord SUB-CHANNEL names. The outreach pipeline routes by ADAPTER name
#: ("discord"); which channel inside the server a message lands in is the
#: *recipient*, and for the webhook adapter a recipient is a webhook name whose
#: env-var naming rule lives in `runtime/init/outreach.py` — spelled out ONLY
#: there, because `check_external_io.py` line-greps those names and this module
#: is not an egress door.
#:
#: Lives here rather than in scheduler.py because it now has two readers — the
#: campaign scheduler and `outreach_send` — and two copies of a list like this
#: is a defect waiting for someone to add a channel to one of them.
#:
#: Adding a name here is not enough on its own: with no per-channel webhook for
#: it the adapter falls back to the DEFAULT webhook, which posts to the DEFAULT
#: channel rather than failing — the reason a caller can believe it targeted one
#: channel and hit another.
DISCORD_CHANNELS: frozenset[str] = frozenset(
    {
        "announcements",
        "dev-discussion",
        "general",
        "showcase",
        "getting-started",
        "design",
        "bug-reports",
        "feature-requests",
        "troubleshooting",
    }
)
