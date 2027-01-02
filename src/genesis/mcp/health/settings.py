"""settings tools — read and modify Genesis configuration via conversation.

Exposes 3 generic tools: settings_list, settings_get, settings_update.
Each config domain has its own validator. Writable domains use atomic
YAML writes (tempfile + rename). Read-only domains are enforced by the
registry, not by filesystem permissions.
"""

from __future__ import annotations

import copy
import hashlib
import logging
import tempfile
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from genesis._config_overlay import ConfigWriteLockError, config_write_lock
from genesis.cc.types import VALID_EFFORT_NAMES, VALID_MODEL_NAMES
from genesis.mcp.health import mcp

logger = logging.getLogger(__name__)

_CONFIG_DIR = Path(__file__).resolve().parents[4] / "config"


# ── Domain registry ────────────────────────────────────────────────────


@dataclass(frozen=True)
class SettingsDomain:
    """Metadata for a configurable settings domain."""

    name: str
    description: str
    config_filename: str
    readonly: bool
    needs_restart: bool
    dedicated_tool: str | None = None
    readonly_reason: str = ""
    hidden_fields: frozenset[str] = frozenset()  # Fields excluded from UI


_DOMAIN_REGISTRY: dict[str, SettingsDomain] = {
    "codex_validator": SettingsDomain(
        name="codex_validator", description="Post-calibration validator ledger write gate",
        config_filename="codex_validator.yaml", readonly=False, needs_restart=False,
    ),
    "tts": SettingsDomain(
        name="tts",
        description="Text-to-speech voice settings (provider, voice, synthesis params)",
        config_filename="tts.yaml",
        readonly=False,
        needs_restart=False,
    ),
    "cc_roster": SettingsDomain(
        name="cc_roster",
        description=(
            "CC model roster — active model + roster members for running "
            "non-Anthropic models behind Claude Code. `default` selects the "
            "active model (Claude unless overridden)."
        ),
        config_filename="cc_roster.yaml",
        readonly=False,
        needs_restart=False,  # read live per-invocation by genesis.cc.roster
    ),
    "ws3_immunity": SettingsDomain(
        name="ws3_immunity",
        description=(
            "WS-3 immunity kill switch — master `enabled` + per-gate "
            "off/shadow/enforce for procedure/identity/autonomy/injection. "
            "Read live per-call by genesis.security.immunity (no restart); "
            "owner/first-party content is never blocked in any mode."
        ),
        config_filename="ws3_immunity.yaml",
        readonly=False,
        needs_restart=False,  # read live per-call by genesis.security.immunity
        hidden_fields=frozenset({"auto_demote_state"}),
    ),
    "memory_recall": SettingsDomain(
        name="memory_recall",
        description=(
            "Memory recall wiring — 1-hop graph expansion over memory_links "
            "(`graph_expansion.mode` off/shadow/live + neighbor caps) and the "
            "entity lane (PR-2, off/shadow for now), and the Voyage reranker on "
            "the recall tools (`reranker.mode` off/live, default live; kill via "
            "GENESIS_MEMORY_RERANK_OFF), and `proactive.trace` on/off (the "
            "per-recall retrieval trace, default on). Read live per recall by "
            "genesis.memory.graph_expansion (no restart); shadow only emits "
            "eval_events metrics, live appends linked neighbors after the "
            "organic results."
        ),
        config_filename="memory_recall.yaml",
        readonly=False,
        needs_restart=False,  # read live per-call by genesis.memory.graph_expansion
    ),
    "session_ledger_shadow": SettingsDomain(
        name="session_ledger_shadow",
        description=(
            "Ambient session-ledger extractor (session-manager PR-3) — "
            "master `enabled` + `mode` off/shadow/live. Shadow logs "
            "proposals only; `live` also promotes the qualifying ones "
            "into the real ledger as added_by='ambient_ledger_extractor'. "
            "Live requires BOTH mode=live and live_opt_in=true (renewed "
            "opt-in — legacy overlays persisted `live` while it was "
            "reserved). An invalid mode degrades to shadow, never to live. "
            "Read at worker startup — takes effect next compaction."
        ),
        config_filename="session_ledger_shadow.yaml",
        readonly=False,
        needs_restart=False,  # each worker run is a fresh process
    ),
    "ws2_ledger": SettingsDomain(
        name="ws2_ledger",
        description=(
            "WS-2 cognitive-ledger consumer levers — master `enabled` + "
            "`autonomy_feed` off/shadow/live (P2b grader→autonomy earn-back "
            "feed) + `arbitration` off/shadow/enforce (P4 ego-proposal "
            "calibration discount: shadow annotates digest badges only, "
            "enforce lets calibrated confidence drive digest sort; never "
            "suppresses a proposal). Invalid values degrade to shadow. Read "
            "live per use by genesis.ledger.ws2_ledger_config (no restart)."
        ),
        config_filename="ws2_ledger.yaml",
        readonly=False,
        needs_restart=False,  # read live per grading pass by ws2_ledger_config
    ),
    "learned_rules": SettingsDomain(
        name="learned_rules",
        description=(
            "Rules learned from the owner's corrections — `mode` off/shadow/live "
            "and `max_new_per_day` (0-50, default 10). Shadow (default) stores "
            "rules but no session sees them; live lets them reach sessions; off "
            "learns nothing. An invalid mode "
            "degrades to off. Read live by genesis.learning.learned_rules_config."
        ),
        config_filename="learned_rules.yaml",
        readonly=False,
        needs_restart=False,  # read live per use
    ),
    "lesson_builder": SettingsDomain(
        name="lesson_builder",
        description=(
            "Whole-session lesson builder — `mode` off/shadow/live. Live "
            "(default) builds and stores new lessons, at most 7 per source "
            "session in any rolling 24 hours; shadow runs the builder and "
            "appends each would-be lesson to "
            "~/.genesis/output/lesson_builder_shadow.jsonl, storing nothing; "
            "off skips the builder. "
            "`segment` whole/shadow/incremental: shadow (default) judges the "
            "whole session and logs what judging only its unjudged part would "
            "do; whole skips that; incremental judges only the unjudged part "
            "(needs mode live; runs as shadow otherwise). "
            "Invalid values degrade to shadow. Read live each extraction "
            "cycle by genesis.learning.procedural.lesson_builder_config."
        ),
        config_filename="lesson_builder.yaml",
        readonly=False,
        needs_restart=False,  # read live per extraction cycle
    ),
    "repo_pulse": SettingsDomain(
        name="repo_pulse",
        description=(
            "Repo-pulse annotator (session-manager PR-4a) — master `enabled` "
            "+ `mode` off/propose_only/live plus debounce/enumeration knobs. "
            "Live (default) lets exact `Ledger: <id>` marker hits auto-absorb "
            "open ledger rows; propose_only de-escalates them to proposals. "
            "The fuzzy tier is proposal-only in every mode. Read at worker "
            "startup — takes effect next session boundary."
        ),
        config_filename="repo_pulse.yaml",
        readonly=False,
        needs_restart=False,  # each worker run is a fresh process
    ),
    "zero_drop": SettingsDomain(
        name="zero_drop",
        description=(
            "Zero-drop stranded-work detector — master `enabled` + `mode` "
            "off/observe/alert plus the age gates, the recurrence threshold "
            "and the PR-history limit. Observe (default) fills the board, read "
            "via the `zero_drop_status` MCP tool; alert additionally maintains "
            "ONE superseding observation naming the open findings. Blindness "
            "is reported in both. Invalid mode degrades to observe — less "
            "egress, never a silent off (a silently-off detector answers "
            "'what fell through the cracks?' with a stale, confident zero). "
            "Read at worker startup — takes effect at the next sweep."
        ),
        config_filename="zero_drop.yaml",
        readonly=False,
        needs_restart=False,  # each sweep is a fresh process
    ),
    "contributor_worklog": SettingsDomain(
        name="contributor_worklog",
        description=(
            "Contributor Work-Log poster — master `enabled` + `mode` "
            "off/propose_only/live plus `retention_days`/`max_held` knobs. "
            "propose_only (default, shipped) proposes public GitHub issues + "
            "holds each for owner approval but NEVER auto-posts (dry-run); "
            "live posts approved issues via `gh issue create`. Invalid mode "
            "degrades to propose_only. Read live by the drain each tick — "
            "takes effect immediately, no restart."
        ),
        config_filename="contributor_worklog.yaml",
        readonly=False,
        needs_restart=False,  # drain re-reads each tick
        # require_approval is overlay-only (the validator rejects it): strip it from
        # the settings GET too, so a whole-config dashboard PUT can never echo it back
        # and 422 the entire save. Disabling this approval gate must be a deliberate
        # overlay-file edit, never a UI round-trip.
        hidden_fields=frozenset({"require_approval"}),
    ),
    "board": SettingsDomain(
        name="board",
        description=(
            "Work board (GitHub Projects v2 front end) — master `enabled` + "
            "`mode` off/propose_only/live. off (default, shipped) does nothing; "
            "propose_only reads the board and holds promotions but writes "
            "nothing to GitHub; live lets the reconciler and approved "
            "promotions write, and is armed ONLY by an owner edit of "
            "~/.genesis/config/board.local.yaml (settings_update rejects it). "
            "Invalid mode degrades to propose_only. Kill "
            "switch GENESIS_BOARD_DISABLED=1. A session may set enabled false or "
            "mode off/propose_only, never live or enabled true (owner edits). "
            "Read live per call by board promotion (board_promote and the drain), "
            "so a change takes effect at the next promotion — no restart."
        ),
        config_filename="board.yaml",
        readonly=False,
        needs_restart=False,  # every consumer re-reads per call
    ),
    "marketing_outreach": SettingsDomain(
        name="marketing_outreach",
        description=(
            "Autonomous COLD marketing-outreach substrate — master `enabled` + "
            "`mode` off/observe/live. Gates the `marketing_send` tool, which "
            "stages a cold email to a recipient resolved IN CODE from the "
            "owner-curated marketing_prospects store (never the LLM). off "
            "(default, shipped) refuses to stage any send; every staged send "
            "still holds at the WS-8 email autonomy gate (BULK cell at ASK). "
            "Invalid mode degrades to off (least authority). Read live per tool "
            "call — no restart. Kill switch: GENESIS_MARKETING_OUTREACH_DISABLED=1."
        ),
        config_filename="marketing_outreach.yaml",
        readonly=False,
        needs_restart=False,  # read live per tool call by marketing_config
    ),
    "memory_integrity": SettingsDomain(
        name="memory_integrity",
        description=(
            "Memory integrity — master `enabled` + `mode` off/passive/active "
            "plus checker/probe/repair knobs. Passive runs two read-only jobs: "
            "a cross-backend consistency check (memory_metadata <-> Qdrant <-> "
            "memory_fts) and a recall-health probe over an install-local golden "
            "set, surfacing findings via a posture alert + dashboard tile. "
            "Active (default) adds the Phase-1 nightly reconcile job that "
            "drains delete-intent tombstones and repairs aged drift (ghost "
            "vectors deleted with payload export; lying mirrors re-queued for "
            "re-embed) — knobs repair_min_age_seconds / max_repairs_per_run. "
            "Repair is serialized against deletes from every process (per-id "
            "lock in-process; tombstones + atomic requeue guard "
            "cross-process). Read live per run — takes effect next scheduled "
            "run. Kill switch: GENESIS_MEMORY_INTEGRITY_DISABLED=1."
        ),
        config_filename="memory_integrity.yaml",
        readonly=False,
        needs_restart=False,  # read live per scheduled run
    ),
    "pr_watch": SettingsDomain(
        name="pr_watch",
        description=(
            "PR-watch inline surface — master `enabled` plus lookback/resurface/"
            "max_surface knobs. Mirrors the GitHub-steward owner notifications "
            "(written by recon/account_activity.py and the github-activity-digest "
            "campaign) into foreground CC sessions as a one-line nudge, so a "
            "tracked-PR status change missed on Telegram still reaches the "
            "user next session. Read live by the SessionStart hook — takes effect "
            "next session start. Hook kill switch: GENESIS_PR_WATCH_DISABLED=1."
        ),
        config_filename="pr_watch.yaml",
        readonly=False,
        needs_restart=False,  # read fresh by each SessionStart hook invocation
    ),
    "skill_evolution_gate": SettingsDomain(
        name="skill_evolution_gate",
        description=(
            "Skill-evolution gates (WS1) — master `enabled`, the static Critic "
            "`mode` off/shadow, and the held-out `replay` gate "
            "(replay.mode off/shadow + epsilon/min_pairs). Shadow (default) "
            "screens self-proposed SKILL.md edits — the Critic by static diff, "
            "the replay by re-running a golden suite against OLD vs NEW — and "
            "LOGS a verdict observation without blocking the auto-apply; off "
            "skips a gate. No `enforce` mode yet. Read live per pass by "
            "genesis.learning.skills.skill_gate_config (no restart); kill both "
            "via GENESIS_SKILL_EVOLUTION_GATE_OFF."
        ),
        config_filename="skill_evolution_gate.yaml",
        readonly=False,
        needs_restart=False,  # read live per pass by skill_gate_config
    ),
    "graphstore": SettingsDomain(
        name="graphstore",
        description=(
            "Which backend answers memory-graph traversals — `enabled` plus "
            "`mode` networkx/falkordb. falkordb (shipped default) is a "
            "long-lived server over a unix socket that needs the engine armed "
            "and a projection built; on an install with no engine unit the "
            "shipped default reads quietly from networkx, the in-process "
            "projection that depends on nothing else. Anything unreadable or "
            "unrecognised degrades to networkx, and the facade falls back to it "
            "at runtime rather than answering empty. Betweenness centrality "
            "always stays on networkx — FalkorDB cannot compute it. Read live "
            "on every traversal — takes effect immediately, no restart."
        ),
        config_filename="graphstore.yaml",
        readonly=False,
        needs_restart=False,  # load_config() is a fresh read per traversal
    ),
    "entity_adjudication": SettingsDomain(
        name="entity_adjudication",
        description=(
            "Entity adjudication drainer — master `enabled` + `mode` "
            "off/propose_only/live, plus drain/sweep knobs. propose_only "
            "(default) records merge verdicts without applying them; live "
            "would apply double-agreed merges unattended, but is FENCED until "
            "#2742 (refused here, run as propose_only if set by hand). "
            "Approved merges apply via entity_adjudication_apply. "
            "Read live each hourly run — takes effect next run, no restart."
        ),
        config_filename="entity_adjudication.yaml",
        readonly=False,
        needs_restart=False,  # re-read every drain run
    ),
    "cc_rate_limit_resume": SettingsDomain(
        name="cc_rate_limit_resume",
        description=(
            "Rate-limit park + auto-resume — master `enabled` + `mode` "
            "off/propose_only/live, plus cadence/backoff/escalation knobs. "
            "live (default) auto-resumes parked work at its reset time and "
            "delivers to origin; propose_only pings to resume; off records only. "
            "Read live each engine tick — takes effect next tick, no restart."
        ),
        config_filename="cc_rate_limit_resume.yaml",
        readonly=False,
        needs_restart=False,  # re-read every resume tick
    ),
    "cc_foreground_reaper": SettingsDomain(
        name="cc_foreground_reaper",
        description=(
            "Foreground-session liveness reaper (D3) — master `enabled` + `mode` "
            "off/observe/notify, plus idle_hours/max_per_tick and the "
            "pid-evidence fast path (close_dead, dead_process_minutes). "
            "notify (default) "
            "reaps abandoned foreground sessions to 'checkpointed' and tells the "
            "origin user their request was interrupted (crisp unanswered-user "
            "signal only); observe reaps + records without notifying; off does "
            "nothing. Read live each reaper pass — takes effect next pass, no "
            "restart. ONE exception: `dead_process_minutes` is read live for "
            "candidate ELIGIBILITY but also bounds the dead-pid sweep's poll "
            "interval, which is fixed when the job is registered — so the "
            "eligibility half changes on the next pass and the cadence half "
            "needs a server restart."
        ),
        config_filename="cc_foreground_reaper.yaml",
        readonly=False,
        needs_restart=False,  # re-read every reaper pass
    ),
    "youtube_fetch": SettingsDomain(
        name="youtube_fetch",
        description=(
            "YouTube fetch (yt-dlp, behind web_fetch and knowledge ingestion) — "
            "`tls`: verify | auto_fallback | off. auto_fallback (default) verifies "
            "certificates and retries a call once unverified ONLY on a "
            "certificate-verification error, logged at warning and flagged "
            "tls_verified=false in the result; verify never skips; off always skips. "
            "Unverified calls carry no cookies or config-file options. "
            "`audio_max_minutes` (default 120; knowledge ingestion only, web_fetch "
            "never transcribes audio): the audio-transcription fallback for "
            "a captionless video runs only up to this length (0 = never). Read fresh "
            "per fetch — takes effect immediately, no restart."
        ),
        config_filename="youtube_fetch.yaml",
        readonly=False,
        needs_restart=False,  # read per fetch
    ),
    "mcp_staleness_guard": SettingsDomain(
        name="mcp_staleness_guard",
        description=(
            "MCP stale-code guard — master `enabled` + `mode` block/warn/off. "
            "A CC session's MCP subprocess runs code from its start commit and "
            "never reloads; after a deploy it goes stale. block (default) refuses "
            "overwrite/refine-class tools (procedure_store) on a stale subprocess "
            "with a 'restart this session' error; warn logs and allows; off "
            "disables. Read live per guarded call — takes effect immediately, no "
            "restart. Env kill switch GENESIS_MCP_STALENESS_GUARD=1 forces off."
        ),
        config_filename="mcp_staleness_guard.yaml",
        readonly=False,
        needs_restart=False,  # read live per guarded call
    ),
    "headless_background": SettingsDomain(
        name="headless_background",
        description=(
            "Background work in headless Claude Code launches — `mode` prevent/allow. "
            "prevent (default): every headless launch Genesis makes runs one turn: "
            "Claude Code's background tasks and workflows off, a 2-hour per-call "
            "shell maximum, and ScheduleWakeup, CronCreate, CronDelete, "
            "RemoteTrigger, Monitor and PushNotification denied (the Ego window "
            "session is exempt). allow: launch as before, where a run can take "
            "more turns after its first answer and only one is recorded. Read by "
            "every launch — takes effect at the next one, no restart. "
            "GENESIS_HEADLESS_BACKGROUND (prevent|allow) in the environment of "
            "the process that starts a launch outranks this setting. The host Guardian follows only its "
            "own environment and overlay. An unattended session may set only prevent."
        ),
        config_filename="headless_background.yaml",
        readonly=False,
        needs_restart=False,  # read by every launch
    ),
    "worktree_ownership": SettingsDomain(
        name="worktree_ownership",
        description=(
            "Worktree ownership — live, nonblocking advice before Edit/Write/"
            "MultiEdit/NotebookEdit and a claim after the first successful edit "
            "in a linked worktree of the hook's repository. Claims record the "
            "actual session PID/start identity in a git worktree lock; existing "
            "foreign locks are preserved. The daily disk-hygiene stale-claim "
            "pass releases claims whose session is gone, independently of this "
            "setting. Disabling enabled or selecting mode off stops new claims "
            "and advice; it does not disable that cleanup. Nothing is ever "
            "blocked. Read live per call — takes effect immediately, no restart. "
            "Env kill switch GENESIS_WORKTREE_OWNERSHIP=1 forces off."
        ),
        config_filename="worktree_ownership.yaml",
        readonly=False,
        needs_restart=False,  # read live per call
    ),
    "tz_align": SettingsDomain(
        name="tz_align",
        description=(
            "Clock alignment — master `enabled` + `mode` off/live (default live). "
            "live: scripts/tz_align.sh sets the host clock (guardian gateway "
            "set-timezone) and the container clock to genesis.yaml's zone, at "
            "12:20 local daily and after a dashboard zone change; host jobs then "
            "follow local time. off: leaves both clocks alone. An invalid mode "
            "reads as off. Read fresh per run, no restart. Env kill switch "
            "GENESIS_TZ_ALIGN_DISABLED=1 forces off."
        ),
        config_filename="tz_align.yaml",
        readonly=False,
        needs_restart=False,  # read fresh by every run of the script
    ),
    "main_checkout_guard": SettingsDomain(
        name="main_checkout_guard",
        description=(
            "Main-checkout guard — master `enabled` (default true). Keeps a Claude "
            "Code session's hand edits out of this install's primary checkout (the "
            "deploy root hooks, scripts and the server run from). REFUSES a "
            "Write/Edit/MultiEdit/NotebookEdit of a TRACKED file there. Never refuses "
            "Bash: it snapshots the deploy root before each command and, after it, "
            "tells the session which tracked files changed (or that HEAD moved) and "
            "how to restore them. Untracked files, linked worktrees, other "
            "repositories, the deploy scripts' known-ephemeral paths and the dashboard "
            "update pipeline's sessions are left alone; anything it cannot evaluate is "
            "allowed. Applies to foreground and dispatched sessions alike. Only "
            "`enabled: false` turns it off; an invalid value keeps it ON. Read live "
            "per tool call — takes effect immediately, no restart. Env kill switch "
            "GENESIS_MAIN_CHECKOUT_GUARD=0 forces off."
        ),
        config_filename="main_checkout_guard.yaml",
        readonly=False,
        needs_restart=False,  # read live per tool call by the hook
    ),
    "ego_reconcile": SettingsDomain(
        name="ego_reconcile",
        description=(
            "Ego reconcile stage (PR-5) — master `enabled` + `mode` off/shadow/live, "
            "plus revision_retention_days. After the ego drafts proposals it matches "
            "them against the pending board (ego-scoped) + a deterministic covered-work "
            "snapshot and emits verdicts (new/reaffirm/revise/withdraw). shadow "
            "(default) logs verdicts and applies nothing (drafting goes blind, the "
            "realist backstops); live applies verdicts + widens the realist history; "
            "off disables the stage. Only flip to live once PR-6's resolve-side revision "
            "guards are wired. Read live each cycle — takes effect next cycle, no restart."
        ),
        config_filename="ego_reconcile.yaml",
        readonly=False,
        needs_restart=False,  # re-read every ego cycle
    ),
    "surplus_ideation_promotion": SettingsDomain(
        name="surplus_ideation_promotion",
        description=(
            "Surplus ideation → follow_ups 'idea' review lane promotion (WS-M PR-2). "
            "master `enabled` + `cap_per_run`. When on, the surplus maintenance GC "
            "graduates pending staged brainstorm ideas into the cockpit 'idea' lane, "
            "capped per pass (FIFO). off (or env "
            "GENESIS_SURPLUS_IDEATION_PROMOTION_DISABLED=1) stops promotion — staged "
            "ideas just TTL-decay. Read live each GC pass — no restart."
        ),
        config_filename="surplus_ideation_promotion.yaml",
        readonly=False,
        needs_restart=False,  # re-read every GC pass
    ),
    "follow_up_watchdog": SettingsDomain(
        name="follow_up_watchdog",
        description=(
            "Follow-up hygiene watchdog (awareness hourly band) — master `enabled` "
            "+ `grace_hours` / `max_listed` / `alert_priority`. Flags hot-lane rows "
            "stuck invisible (status='scheduled' with no linked task) or undispatched "
            "(past-due scheduled_task) as one deduped, self-resolving "
            "infrastructure_alert → morning report. Read-and-alert only (mutates "
            "nothing). off (or env GENESIS_FOLLOW_UP_WATCHDOG_DISABLED=1) silences it. "
            "Read live each hourly tick — no restart."
        ),
        config_filename="follow_up_watchdog.yaml",
        readonly=False,
        needs_restart=False,  # re-read every hourly tick
    ),
    "ledger_escalation": SettingsDomain(
        name="ledger_escalation",
        description=(
            "Undisposed-ledger escalation sweep (learning scheduler, hourly) — "
            "master `enabled` + `stale_days` / `quiet_days` / `max_per_run` / "
            "`priority` / `escalate_added_by`. A session_ledger row untouched >= "
            "stale_days whose owning session has been quiet >= quiet_days becomes "
            "a `user_input_needed` follow-up asking for a disposition; disposing "
            "the row auto-completes that follow-up. BOTH thresholds must pass — a "
            "stale row in a LIVE session is that session's to dispose. WRITES "
            "(creates follow-ups), never to session_ledger. `escalate_added_by` "
            "is a provenance allow-list of owner commitments — foreground and "
            "relayed (the owner's request written by a dispatched session) by "
            "default — so the ambient extractor's proposals cannot ask the "
            "owner to dispose of something nobody committed to. off (or env "
            "GENESIS_LEDGER_ESCALATION_DISABLED=1) silences it. Read live each "
            "tick — no restart."
        ),
        config_filename="ledger_escalation.yaml",
        readonly=False,
        needs_restart=False,  # re-read every hourly tick
    ),
    "context_injection_watch": SettingsDomain(
        name="context_injection_watch",
        description=(
            "Context-injection watcher (awareness hourly band) — master `enabled` + "
            "`lookback_hours` / `max_listed` / `alert_priority`. Watches the GROUND "
            "TRUTH of the silent-context-loss class: a hook-stdout file the Claude "
            "Code harness persisted instead of injecting (the session then ran "
            "without that hook's content, invisibly). Scoped to this install's "
            "checkouts and attributed per producer, so another hook's filing is "
            "reported too, with its own remedy. One deduped, self-resolving "
            "infrastructure_alert; "
            "default priority critical (~5-min Telegram path — this class ran "
            "unnoticed for a month). Read-and-alert only. off (or env "
            "GENESIS_CONTEXT_INJECTION_WATCH_DISABLED=1) silences it. Read live each "
            "hourly tick — no restart."
        ),
        config_filename="context_injection_watch.yaml",
        readonly=False,
        needs_restart=False,  # re-read every hourly tick
    ),
    "callsite_outage_notify": SettingsDomain(
        name="callsite_outage_notify",
        description=(
            "Call-site outage page (awareness 5-min band) — `enabled` + `mode` "
            "off/propose_only/live, plus `window_minutes`, `min_calls`, "
            "`exhausted_share`, `recent_minutes` and `cooldown_hours`. A call site "
            "is failing when most of its calls in the window exhausted every "
            "provider (429-only outages included), or when a rarely called "
            "site's latest attempts in a day are `min_calls` or more failures "
            "in a row spanning `window_minutes - recent_minutes` (45 by "
            "default). live (default) "
            "writes ONE critical observation per outage (one Telegram), a "
            "reminder a day while it lasts and one message once no site has been "
            "failing for `cooldown_hours`; propose_only writes it at high and "
            "sends nothing; off ends an open outage silently. Invalid mode, or "
            "an unreadable config file, degrades to propose_only. Env kill "
            "switch GENESIS_CALLSITE_OUTAGE_NOTIFY_DISABLED=1. "
            "Read live each tick — no restart."
        ),
        config_filename="callsite_outage_notify.yaml",
        readonly=False,
        needs_restart=False,  # re-read every 5-min tick
    ),
    "provider_outage_notify": SettingsDomain(
        name="provider_outage_notify",
        description=(
            "Dead-provider notification sweep (awareness 5-min band) — master "
            "`enabled` + `mode` off/propose_only/live. Once an unresolved "
            "provider outage passes 1h: live (default) writes the ONE critical "
            "observation that becomes a Telegram; propose_only writes it at "
            "high (no immediate page; dashboard, ego and the next morning "
            "report); off disables the sweep "
            "AND resolves open notification rows — so off→on re-notifies a "
            "still-dead provider, deliberately. Invalid mode degrades to "
            "propose_only. Env kill switch GENESIS_PROVIDER_NOTIFY_DISABLED=1. "
            "Read live each tick — no restart."
        ),
        config_filename="provider_outage_notify.yaml",
        readonly=False,
        needs_restart=False,  # re-read every 5-min tick
    ),
    "egress_scrub": SettingsDomain(
        name="egress_scrub",
        description=(
            "Egress scrub before a model call to a provider that may keep what it "
            "receives (data_policy `trains`, or a free provider that is not "
            "`local`). `mode`: `enforce` (default) sends scrubbed text and does not "
            "send a call whose scrub fails; `report_only` logs what it would "
            "replace and sends the text unchanged; `off` does nothing. An invalid "
            "value enforces. Env kill switch GENESIS_EGRESS_SCRUB_DISABLED=1 reads "
            "as off. Read on every call — no restart."
        ),
        config_filename="egress_scrub.yaml",
        readonly=False,
        needs_restart=False,  # read on every scrubbed call
    ),
    "session_observer": SettingsDomain(
        name="session_observer",
        description=(
            "Session observer (tool activity → memory notes). "
            "`attempt_timeout_s`: seconds one provider attempt may take before "
            "the call moves to the next provider; a number from 10 to 70, "
            "default 60. `backlog_max_age_days`: a waiting line older than this "
            "many days is dropped when a run settles, and the run's summary "
            "counts it; a whole number, 0 = no limit, default 14. An invalid "
            "value falls back to the default and is logged once. Read at the "
            "start of each observer run — no restart."
        ),
        config_filename="session_observer.yaml",
        readonly=False,
        needs_restart=False,  # re-read at the start of every observer run
    ),
    "voice_act": SettingsDomain(
        name="voice_act",
        description=(
            "Voice ACT — the s2s model's remember/remind tools. master `enabled` "
            "+ `mode` off/live. live offers remember(fact) → episodic memory and "
            "remind(text, when) → scheduled owner reminder; off (default) hides "
            "the tools and refuses their handlers (ask_genesis recall unaffected). "
            "Ship dark, arm after live E2E. Read live per tool call — no restart."
        ),
        config_filename="voice_act.yaml",
        readonly=False,
        needs_restart=False,  # re-read every tool call
    ),
    "voice_recency_resume": SettingsDomain(
        name="voice_recency_resume",
        description=(
            "Voice cross-session recency resume — inject the tail of the user's "
            "most-recent prior voice conversation into the S2S system prompt as "
            "reference-only context (used only when the user explicitly asks about it or "
            "says something directly related, never proactively resumed). master `enabled` + `mode` off/live "
            "(off = no injection, the default). Tuning: `scope` global/per_device, "
            "`max_turns`, `max_chars`, `max_age_hours` (null = no limit). Ship dark, "
            "arm after live E2E. Read live at every voice session start — no restart."
        ),
        config_filename="voice_recency_resume.yaml",
        readonly=False,
        needs_restart=False,  # re-read at every voice session start
    ),
    "file_viewer_secrets": SettingsDomain(
        name="file_viewer_secrets",
        description=(
            "Dashboard file viewer and the install's secrets.env — master `enabled` "
            "+ `mode` off/on. off (default) refuses it like every credential file. "
            "on lists, reads and edits the ONE file genesis.env.secrets_path() names "
            "(after resolving symlinks): every credential in it becomes visible and "
            "editable to anyone with dashboard access. Other credential files and "
            "download/rename/delete stay refused. Invalid values degrade to off. "
            "Env kill switch GENESIS_FILE_VIEWER_SECRETS_DISABLED (any value but "
            "empty/0/false/no/off); an unreadable config layer also means off. Read live per "
            "request — no restart."
        ),
        config_filename="file_viewer_secrets.yaml",
        readonly=False,
        needs_restart=False,  # re-read on every file-viewer request
    ),
    "resilience": SettingsDomain(
        name="resilience",
        description="Resilience thresholds (flapping detection, recovery, CC rate limits)",
        config_filename="resilience.yaml",
        readonly=False,
        needs_restart=True,
    ),
    "inbox_monitor": SettingsDomain(
        name="inbox_monitor",
        description="Inbox monitor (watch path, batch size, model, effort)",
        config_filename="inbox_monitor.yaml",
        readonly=False,
        needs_restart=True,
        hidden_fields=frozenset({"timezone"}),
    ),
    "autonomy": SettingsDomain(
        name="autonomy",
        description="Autonomy levels, ceilings, approval policy, watchdog",
        config_filename="autonomy.yaml",
        readonly=True,
        needs_restart=True,
        readonly_reason="Controls autonomous action limits and approval requirements. Ask Genesis to review and adjust.",
    ),
    "guardian": SettingsDomain(
        name="guardian",
        description="Host VM guardian health monitoring thresholds",
        config_filename="guardian.yaml",
        readonly=True,
        needs_restart=True,
        readonly_reason="Configured on the host VM during Guardian installation. Not editable from the container.",
    ),
    "autonomy_rules": SettingsDomain(
        name="autonomy_rules",
        description="Data-driven autonomy decision rules evaluated by RuleEngine",
        config_filename="autonomy_rules.yaml",
        readonly=True,
        needs_restart=False,
        readonly_reason="Decision rules that gate autonomous actions. Ask Genesis to review changes.",
    ),
    "content_sanitization": SettingsDomain(
        name="content_sanitization",
        description="Content sanitization and injection detection patterns",
        config_filename="content_sanitization.yaml",
        readonly=True,
        needs_restart=True,
        readonly_reason="Security filters for prompt injection detection. Changes require careful review — ask Genesis.",
    ),
    "model_profiles": SettingsDomain(
        name="model_profiles",
        description="Model intelligence tiers, costs, and capabilities",
        config_filename="model_profiles.yaml",
        readonly=True,
        needs_restart=False,
        readonly_reason="System reference data — model capabilities, costs, and intelligence tiers.",
    ),
    "model_routing": SettingsDomain(
        name="model_routing",
        description="Model routing call sites, provider chains, retry profiles",
        config_filename="model_routing.yaml",
        readonly=True,
        needs_restart=False,
        readonly_reason="Managed in the Routing panel on the Internals tab.",
    ),
    "outreach": SettingsDomain(
        name="outreach",
        description="Outreach preferences (quiet hours, rate limits, channels, voice alert IDs)",
        config_filename="outreach.yaml",
        readonly=False,
        needs_restart=False,
    ),
    "recon_schedules": SettingsDomain(
        name="recon_schedules",
        description="Recon gathering cron schedules",
        config_filename="recon_schedules.yaml",
        readonly=False,
        needs_restart=False,
        dedicated_tool="recon_config",
    ),
    "recon_watchlist": SettingsDomain(
        name="recon_watchlist",
        description="Recon project watchlist",
        config_filename="recon_watchlist.yaml",
        readonly=True,
        needs_restart=False,
        dedicated_tool="recon_config",
        readonly_reason="Editable via the recon_config tool — ask Genesis to add or remove items.",
    ),
    "recon_sources": SettingsDomain(
        name="recon_sources",
        description="Recon dynamic watch sources",
        config_filename="recon_sources.yaml",
        readonly=False,
        needs_restart=False,
        dedicated_tool="recon_config",
    ),
    "confidence_gates": SettingsDomain(
        name="confidence_gates",
        description="Confidence gating thresholds for observations, memory, and reflection",
        config_filename="confidence_gates.yaml",
        readonly=False,
        needs_restart=False,
    ),
    "autonomous_cli_policy": SettingsDomain(
        name="autonomous_cli_policy",
        description="Autonomous Claude Code fallback policy (global fallback, approval, channel, shared export)",
        config_filename="autonomous_cli_policy.yaml",
        readonly=False,
        needs_restart=False,
    ),
    "updates": SettingsDomain(
        name="updates",
        description="Update checking, notification, and auto-apply settings",
        config_filename="updates.yaml",
        readonly=False,
        needs_restart=False,
    ),
    "surplus": SettingsDomain(
        name="surplus",
        description="Surplus compute scheduler (dispatch intervals, job frequencies, task defaults)",
        config_filename="surplus.yaml",
        readonly=False,
        needs_restart=True,
    ),
    "ego": SettingsDomain(
        name="ego",
        description="Ego cycle settings (model, cadence, budget, effort)",
        config_filename="ego.yaml",
        readonly=False,
        needs_restart=True,
        hidden_fields=frozenset({"morning_report_timezone"}),
    ),
    "channels": SettingsDomain(
        name="channels",
        description="Channel defaults (model and effort for new Telegram sessions)",
        config_filename="channels.yaml",
        readonly=False,
        needs_restart=True,
    ),
    "reflection_models": SettingsDomain(
        name="reflection_models",
        description=(
            "Reflection depth → model/effort (light/deep/strategic) for "
            "reflections that run on the Claude Code CLI path. Deep and strategic "
            "run on the CLI by design (dispatch: cli in model_routing.yaml), so "
            "these are their PRIMARY model/effort; light runs primarily via the "
            "API free-model chain and uses its value (Haiku) only on CLI fallback. "
            "Read live per reflection (no restart). An effort control shows only "
            "for effort-capable models — Haiku ignores --effort."
        ),
        config_filename="reflection_models.yaml",
        readonly=False,
        needs_restart=False,  # read live per reflection by reflection_models_config
    ),
    "contribution": SettingsDomain(
        name="contribution",
        description="Contribution offer pipeline (proactive upstream fix offers)",
        config_filename="contribution.yaml",
        readonly=False,
        needs_restart=False,
    ),
    "observability": SettingsDomain(
        name="observability",
        description="Tracing/spans capture switch + retention (needs restart to toggle capture)",
        config_filename="observability.yaml",
        readonly=False,
        needs_restart=True,
    ),
}


# ── YAML utilities ─────────────────────────────────────────────────────


def _load_yaml(filename: str) -> dict:
    """Read a base YAML file from the config dir. Returns empty dict if missing.

    This reads ONLY the base (git-tracked) config file. For the merged
    view (base + local overrides), use ``_load_yaml_merged()``.
    """
    if filename == "ego.yaml":
        from genesis.ego.config import load_ego_settings_base

        return load_ego_settings_base()
    path = _CONFIG_DIR / filename
    if not path.is_file():
        return {}
    with open(path) as f:
        return yaml.safe_load(f) or {}


def _local_filename(filename: str) -> str:
    """Derive the .local.yaml filename from a base config filename."""
    stem = Path(filename).stem
    return f"{stem}.local.yaml"


def _load_yaml_local(filename: str) -> dict:
    """Read the .local.yaml overlay for a config file. Returns {} if none.

    Checks user config dir first (~/.genesis/config/), falls back to
    repo config/ for backwards compatibility with existing installs.
    """
    if filename == "ego.yaml":
        from genesis.ego.config import load_ego_settings_overlay

        return load_ego_settings_overlay()
    local_name = _local_filename(filename)
    user_path = _USER_CONFIG_DIR / local_name
    path = user_path if user_path.is_file() else _CONFIG_DIR / local_name
    if not path.is_file():
        return {}
    try:
        with open(path) as f:
            return yaml.safe_load(f) or {}
    except Exception:
        logger.warning("Failed to read local overlay %s", path, exc_info=True)
        return {}


def _load_yaml_merged(filename: str) -> dict:
    """Read base config + local overlay, deep-merged.

    The local overlay (``{stem}.local.yaml``) contains user customizations
    that survive git updates. The base file is upstream-tracked defaults.
    """
    base = _load_yaml(filename)
    local = _load_yaml_local(filename)
    if not local:
        return base
    return _deep_merge(base, local)


_USER_CONFIG_DIR = Path.home() / ".genesis" / "config"


def _settings_write_lock():
    return config_write_lock(_USER_CONFIG_DIR)


# Provenance header lines preserved across rewrites (newest last, capped so
# the header can't grow unboundedly on a frequently-edited domain).
_PROVENANCE_HISTORY_MAX = 5


def _atomic_yaml_write(
    filename: str,
    data: dict,
    *,
    provenance: str | None = None,
) -> Path:
    """Write YAML atomically to user config dir (~/.genesis/config/).

    Runtime config writes go to the user directory, not the repo tree,
    so git status stays clean and user settings don't leak into PRs.

    ``provenance`` stamps a ``# set-by: <actor> @ <utc>`` header comment and
    PRESERVES prior stamps (last ``_PROVENANCE_HISTORY_MAX``). This is the
    durable answer to "is this user-set config an anomaly?": any future
    session reading the overlay sees who set it and when, so a deliberate
    user choice (e.g. disabling the approval gate from the dashboard) is
    never mistaken for drift and "fixed" back. yaml.safe_load ignores the
    comments, so readers are unaffected.
    """
    from datetime import UTC, datetime

    _USER_CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    path = _USER_CONFIG_DIR / filename

    # Preservation is UNCONDITIONAL — a caller that forgets `provenance` must
    # never become a delete path for the hand-written operator rationale or
    # prior stamps this feature exists to protect. Only the machine-stamped
    # '# set-by:' history is capped; only the NEW stamp is conditional.
    set_by: list[str] = []
    other_comments: list[str] = []
    try:
        for line in path.read_text().splitlines():
            if line.startswith("# set-by: "):
                set_by.append(line)
            elif line.startswith("#"):
                other_comments.append(line)
            elif line.strip():
                break
    except OSError:
        pass
    if provenance:
        # Defense-in-depth: a newline in the actor string would write raw
        # lines BELOW the comment prefix — top-level YAML injected above the
        # real mapping in the same document. All current callers pass fixed
        # strings; sanitize anyway so a future caller can't become a vector.
        clean = provenance.replace("\r", " ").replace("\n", " ")
        set_by.append(
            f"# set-by: {clean} @ {datetime.now(UTC).isoformat()}",
        )
    header_lines: list[str] = other_comments + set_by[-_PROVENANCE_HISTORY_MAX:]

    tmp_fd, tmp_path = tempfile.mkstemp(
        dir=str(path.parent),
        suffix=".yaml.tmp",
    )
    try:
        with open(tmp_fd, "w") as f:
            if header_lines:
                f.write("\n".join(header_lines) + "\n")
            yaml.dump(data, f, default_flow_style=False, sort_keys=False)
        Path(tmp_path).replace(path)
    except Exception:
        Path(tmp_path).unlink(missing_ok=True)
        raise
    return path


def gate_disable_error(
    domain: str,
    changes: dict,
    *,
    confirmed: bool,
) -> str | None:
    """Error message when disabling the mandatory approval gate unconfirmed.

    ``manual_approval_required: false`` turns off the approval gate for ALL
    autonomous CC sessions — a single unconfirmed API call must not do that
    silently (2026-08-18: a dashboard PUT flipped it with zero friction and
    zero notification). The user remains sovereign: with explicit
    confirmation the write proceeds (and the caller sends a Telegram notice).
    """
    if domain != "autonomous_cli_policy":
        return None
    if changes.get("manual_approval_required") is not False:
        return None
    if confirmed:
        return None
    return (
        "Disabling manual_approval_required turns OFF the mandatory approval "
        "gate for ALL autonomous Claude Code sessions. If this is deliberate, "
        "repeat the request with confirm_disable_approval_gate=true — the "
        "change is then applied, provenance-stamped, and announced via "
        "Telegram."
    )


def _deep_merge(base: dict, overlay: dict) -> dict:
    """Recursively merge overlay into base. Lists are replaced, not appended."""
    merged = copy.deepcopy(base)
    for key, val in overlay.items():
        if key in merged and isinstance(merged[key], dict) and isinstance(val, dict):
            merged[key] = _deep_merge(merged[key], val)
        else:
            merged[key] = val
    return merged


# ── Domain validators ──────────────────────────────────────────────────


def _validate_tts(changes: dict) -> list[str]:
    """Validate TTS config changes."""
    errors: list[str] = []
    valid_providers = {"elevenlabs", "fish_audio", "cartesia"}
    valid_top_keys = {
        "provider",
        "elevenlabs",
        "fish_audio",
        "cartesia",
        "sanitization",
        "voice_gate",
    }

    for key in changes:
        if key not in valid_top_keys:
            errors.append(f"Unknown key '{key}'. Valid: {', '.join(sorted(valid_top_keys))}")

    if "provider" in changes and changes["provider"] not in valid_providers:
        errors.append(
            f"provider must be one of {sorted(valid_providers)}, got '{changes['provider']}'"
        )

    el = changes.get("elevenlabs", {})
    if isinstance(el, dict):
        _validate_float_range(el, "stability", 0.0, 1.0, errors)
        _validate_float_range(el, "similarity_boost", 0.0, 1.0, errors)
        _validate_float_range(el, "style", 0.0, 1.0, errors)
        _validate_float_range(el, "speed", 0.7, 1.2, errors)

    san = changes.get("sanitization", {})
    if isinstance(san, dict) and "max_chars" in san:
        _validate_positive_int(san, "max_chars", errors)

    return errors


def _validate_resilience(changes: dict) -> list[str]:
    """Validate resilience config changes."""
    errors: list[str] = []
    valid_top_keys = {"flapping", "recovery", "cc", "status", "notifications", "network"}

    for key in changes:
        if key not in valid_top_keys:
            errors.append(f"Unknown key '{key}'. Valid: {', '.join(sorted(valid_top_keys))}")

    flapping = changes.get("flapping", {})
    if isinstance(flapping, dict):
        for field in ("transition_count", "window_seconds", "stabilization_seconds"):
            _validate_positive_int(flapping, field, errors)

    recovery = changes.get("recovery", {})
    if isinstance(recovery, dict):
        for field in (
            "confirmation_probes",
            "confirmation_interval_s",
            "drain_pace_s",
            "embedding_pace_per_min",
            "queue_overflow_threshold",
        ):
            _validate_positive_int(recovery, field, errors)

    cc = changes.get("cc", {})
    if isinstance(cc, dict):
        _validate_positive_int(cc, "max_sessions_per_hour", errors)
        _validate_float_range(cc, "throttle_threshold_pct", 0.0, 1.0, errors)

    network = changes.get("network", {})
    if isinstance(network, dict):
        from genesis.resilience.network_config import BACKUP_RETRY_MODES, PARKING_MODES

        pm = network.get("parking_mode")
        if pm is not None and pm not in PARKING_MODES:
            errors.append(f"network.parking_mode must be one of {PARKING_MODES}")
        bpr = network.get("backup_push_retry")
        if bpr is not None and bpr not in BACKUP_RETRY_MODES:
            errors.append(f"network.backup_push_retry must be one of {BACKUP_RETRY_MODES}")
        for field in (
            "probe_port",
            "probe_timeout_s",
            "fast_cadence_s",
            "steady_cadence_s",
            "offline_all_fail_rounds",
            "online_clean_rounds",
            "stable_online_s",
            "merge_gap_s",
        ):
            _validate_positive_int(network, field, errors)

    return errors


def _validate_inbox_monitor(changes: dict) -> list[str]:
    """Validate inbox monitor config changes."""
    errors: list[str] = []

    # The YAML has a top-level `inbox_monitor:` wrapper — auto-wrap flat changes
    if "inbox_monitor" not in changes:
        changes = {"inbox_monitor": changes}
    section = changes["inbox_monitor"]
    if not isinstance(section, dict):
        errors.append("inbox_monitor must be a mapping")
        return errors

    if "enabled" in section and not isinstance(section["enabled"], bool):
        errors.append("inbox_monitor.enabled must be a boolean")
    if "second_opinion_enabled" in section and not isinstance(
        section["second_opinion_enabled"], bool,
    ):
        errors.append("inbox_monitor.second_opinion_enabled must be a boolean")

    _validate_positive_int(section, "check_interval_seconds", errors)
    _validate_positive_int(section, "timeout_s", errors)
    # #1953: these two were never bounded here, and 0 is harmful for both —
    # items_per_eval=0 divides a drop into nothing, max_retries=0 parks on the
    # first miss. config.py floors them too, for the paths this never sees.
    _validate_positive_int(section, "items_per_eval", errors)
    _validate_positive_int(section, "max_retries", errors)

    # Same integer rule as every other numeric key here (#2447 review): the
    # hand-written int() branch accepted `true` and 2.7 and raised on inf.
    if _validate_int(section, "batch_size", errors) and not (
        1 <= int(section["batch_size"]) <= 10
    ):
        errors.append("inbox_monitor.batch_size must be 1-10")
    # 0 means "no cooldown", so the floor is 0, not 1 (config.py agrees).
    _validate_int(section, "evaluation_cooldown_seconds", errors, minimum=0)

    valid_models = VALID_MODEL_NAMES
    model = section.get("model")
    if "model" in section and (
        not isinstance(model, str) or model not in valid_models
    ):
        errors.append(
            f"inbox_monitor.model must be one of {sorted(valid_models)}, got {model!r}"
        )

    valid_efforts = VALID_EFFORT_NAMES
    effort = section.get("effort")
    if "effort" in section and (
        not isinstance(effort, str) or effort not in valid_efforts
    ):
        errors.append(
            f"inbox_monitor.effort must be one of {sorted(valid_efforts)}, "
            f"got {effort!r}"
        )

    # timezone removed — uses system timezone from genesis.env.user_timezone()

    # The monitor reads this as `!= "enforce"`, so ANY unrecognised value runs in
    # shadow. That direction is safe, but it is silent: a typo ("enfoce",
    # "ENFORCE", True) would leave the gate observing forever while the operator
    # believed it was live — and the operator only touches this lever at the one
    # moment they have decided to act on the shadow measurement.
    valid_coverage_modes = {"shadow", "enforce"}
    coverage_mode = section.get("url_coverage_mode")
    if "url_coverage_mode" in section and (
        not isinstance(coverage_mode, str)
        or coverage_mode not in valid_coverage_modes
    ):
        errors.append(
            "inbox_monitor.url_coverage_mode must be one of "
            f"{sorted(valid_coverage_modes)}, got {coverage_mode!r}"
        )

    # The inbox sync refuses an invalid remote (and the staleness alert then
    # fires); rejecting it here keeps a typo from ever stopping the sync.
    # watch_path is the inbox sync's mirror target, and `rclone sync` deletes
    # whatever the vault lacks there every 5 minutes: refuse the catastrophic
    # targets here (the sync applies the stricter inside-home rule itself).
    if "watch_path" in section:
        from pathlib import Path

        from genesis.inbox.sync_config import mirror_target_problem

        wp = section.get("watch_path")
        if not isinstance(wp, str) or not wp.strip():
            errors.append("inbox_monitor.watch_path must be a non-empty path")
        elif why := mirror_target_problem(Path(wp.strip()), require_inside_home=False):
            errors.append(f"inbox_monitor.watch_path {wp!r}: {why}")

    sync_remote = section.get("sync_remote")
    if "sync_remote" in section and sync_remote is not None:  # null = off, as config.py reads it
        from genesis.inbox.sync_config import remote_is_valid

        if not isinstance(sync_remote, str) or (
            sync_remote.strip() and not remote_is_valid(sync_remote.strip())
        ):
            errors.append(
                # No value: a remote can embed a credential.
                "inbox_monitor.sync_remote must be empty or an rclone remote like 'name:path'"
            )

    return errors


def _validate_autonomous_cli_policy(changes: dict) -> list[str]:
    """Validate autonomous CLI policy changes."""
    errors: list[str] = []
    valid_top_keys = {
        "autonomous_cli_fallback_enabled",
        "manual_approval_required",
        "reask_interval_hours",
        "reask_overrides",
        "approval_channel",
        "shared_export_enabled",
    }
    for key in changes:
        if key not in valid_top_keys:
            errors.append(
                f"Unknown key '{key}'. Valid: {', '.join(sorted(valid_top_keys))}",
            )

    for key in (
        "autonomous_cli_fallback_enabled",
        "manual_approval_required",
        "shared_export_enabled",
    ):
        if key in changes and not isinstance(changes[key], bool):
            errors.append(f"{key} must be a boolean")

    def _whole_hours(value: object) -> int | None:
        """Strict whole-hours parse: bools and fractional values are invalid.

        int(0.9) would silently truncate to the 0 = never-re-ask sentinel on
        an approval-adjacent surface — reject instead of rounding.
        """
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        return value

    if "reask_interval_hours" in changes:
        value = _whole_hours(changes["reask_interval_hours"])
        if value is None:
            errors.append("reask_interval_hours must be a whole number of hours")
        elif value < 0 or value > 168:
            errors.append(
                "reask_interval_hours must be between 0 (never re-ask) and 168",
            )

    if "reask_overrides" in changes:
        overrides = changes["reask_overrides"]
        if not isinstance(overrides, dict):
            errors.append("reask_overrides must be a mapping of policy_id -> hours")
        else:
            for pid, hours in overrides.items():
                v = _whole_hours(hours)
                if v is None:
                    errors.append(
                        f"reask_overrides.{pid} must be a whole number of hours",
                    )
                elif v < 0 or v > 168:
                    errors.append(
                        f"reask_overrides.{pid} must be between 0 (never) and 168",
                    )

    if "approval_channel" in changes:
        channel = str(changes["approval_channel"] or "").strip().lower()
        if channel not in {"telegram"}:
            errors.append("approval_channel must currently be 'telegram'")

    return errors


def _validate_updates(changes: dict) -> list[str]:
    """Validate updates config changes."""
    errors: list[str] = []
    valid_top_keys = {"check", "notify", "auto_apply", "backup_before_update"}

    for key in changes:
        if key not in valid_top_keys:
            errors.append(f"Unknown key '{key}'. Valid: {', '.join(sorted(valid_top_keys))}")

    if "check" in changes:
        check = changes["check"]
        if not isinstance(check, dict):
            errors.append("check must be a mapping")
        else:
            if "enabled" in check and not isinstance(check["enabled"], bool):
                errors.append("check.enabled must be a boolean")
            if "interval_hours" in check:
                try:
                    val = int(check["interval_hours"])
                    if val < 1 or val > 168:
                        errors.append("check.interval_hours must be between 1 and 168")
                except (TypeError, ValueError):
                    errors.append("check.interval_hours must be an integer")

    if "notify" in changes:
        notify = changes["notify"]
        if not isinstance(notify, dict):
            errors.append("notify must be a mapping")
        else:
            if "enabled" in notify and not isinstance(notify["enabled"], bool):
                errors.append("notify.enabled must be a boolean")
            if "channel" in notify and notify["channel"] not in {"telegram"}:
                errors.append("notify.channel must currently be 'telegram'")

    if "auto_apply" in changes:
        auto_apply = changes["auto_apply"]
        if not isinstance(auto_apply, dict):
            errors.append("auto_apply must be a mapping")
        else:
            if "enabled" in auto_apply and not isinstance(auto_apply["enabled"], bool):
                errors.append("auto_apply.enabled must be a boolean")
            # Only safe impacts can be auto-applied. action_needed and
            # breaking ALWAYS require manual approval — enforced here so
            # the validator matches the config comment, even if a user
            # tries to override via settings_update.
            safe_impacts = {"none", "informational"}
            if "allowed_impacts" in auto_apply:
                impacts = auto_apply["allowed_impacts"]
                if not isinstance(impacts, list):
                    errors.append("auto_apply.allowed_impacts must be a list")
                else:
                    for impact in impacts:
                        if impact not in safe_impacts:
                            errors.append(
                                f"auto_apply.allowed_impacts: '{impact}' not allowed for "
                                f"auto-apply. Only {sorted(safe_impacts)} may be auto-applied; "
                                "action_needed and breaking always require manual approval."
                            )

    if "backup_before_update" in changes and not isinstance(changes["backup_before_update"], bool):
        errors.append("backup_before_update must be a boolean")

    return errors


def _validate_surplus(changes: dict) -> list[str]:
    errors: list[str] = []
    if "dispatch" in changes:
        d = changes["dispatch"]
        if isinstance(d, dict):
            _validate_positive_int(d, "interval_minutes", errors)
            _validate_positive_int(d, "task_expiry_hours", errors)
            _validate_positive_int(d, "max_iterations_per_cycle", errors)
    if "jobs" in changes:
        j = changes["jobs"]
        if isinstance(j, dict):
            for key in j:
                _validate_positive_int(j, key, errors)
    if "telegram" in changes:
        tg = changes["telegram"]
        if not isinstance(tg, dict):
            errors.append("telegram must be a mapping")
        else:
            for key, value in tg.items():
                if key != "post_insights":
                    errors.append(f"Unknown key 'telegram.{key}'. Valid: post_insights")
                elif not isinstance(value, bool):
                    errors.append("telegram.post_insights must be true or false")
    if "task_defaults" in changes:
        td = changes["task_defaults"]
        if isinstance(td, dict):
            valid_tiers = {"free_api", "cheap_paid", "local_30b", "never"}
            valid_drives = {"competence", "cooperation", "curiosity", "preservation"}
            for task_name, cfg in td.items():
                if not isinstance(cfg, dict):
                    errors.append(f"task_defaults.{task_name} must be a dict")
                    continue
                if "priority" in cfg:
                    _validate_float_range(cfg, "priority", 0.0, 1.0, errors)
                if "tier" in cfg and cfg["tier"] not in valid_tiers:
                    errors.append(f"task_defaults.{task_name}.tier must be one of {valid_tiers}")
                if "drive" in cfg and cfg["drive"] not in valid_drives:
                    errors.append(f"task_defaults.{task_name}.drive must be one of {valid_drives}")
    return errors


def _validate_ego(changes: dict) -> list[str]:
    from genesis.ego.config import validate_ego_config

    return validate_ego_config(changes)


def _prepare_ego_settings_write(changes: dict) -> tuple[dict, dict, list[str]]:
    """Read strict inputs once and validate the same overlay the caller writes."""
    from genesis._config_overlay import ConfigOverlayError
    from genesis.ego.config import (
        load_ego_settings_base,
        load_ego_settings_overlay,
        validate_ego_config,
    )

    try:
        base = load_ego_settings_base()
        overlay = load_ego_settings_overlay(strict=True)
    except (OSError, ValueError, yaml.YAMLError, ConfigOverlayError):
        return {}, {}, ["Cannot update Ego settings until the base and active overlay are readable mappings"]
    proposed = _deep_merge(overlay, changes)
    effective = _deep_merge(base, proposed)
    return base, proposed, validate_ego_config(changes, effective_after_write=effective)


def _validate_channels(changes: dict) -> list[str]:
    """Validate channel defaults config changes."""
    errors: list[str] = []
    valid_top_keys = {"telegram"}
    valid_models = VALID_MODEL_NAMES
    valid_efforts = VALID_EFFORT_NAMES

    for key in changes:
        if key not in valid_top_keys:
            errors.append(f"Unknown key '{key}'. Valid: {', '.join(sorted(valid_top_keys))}")

    tg = changes.get("telegram", {})
    if not isinstance(tg, dict):
        errors.append("telegram must be a mapping")
        return errors

    for key in tg:
        if key not in ("default_model", "default_effort"):
            errors.append(f"Unknown key 'telegram.{key}'. Valid: default_model, default_effort")

    if "default_model" in tg and tg["default_model"] not in valid_models:
        errors.append(
            f"telegram.default_model must be one of {sorted(valid_models)}, "
            f"got '{tg['default_model']}'"
        )

    if "default_effort" in tg and tg["default_effort"] not in valid_efforts:
        errors.append(
            f"telegram.default_effort must be one of {sorted(valid_efforts)}, "
            f"got '{tg['default_effort']}'"
        )

    return errors


def _validate_reflection_models(changes: dict) -> list[str]:
    """Validate reflection depth → model/effort config changes.

    Keys must be depths (light/deep/strategic); each a mapping with model and/or
    effort. Effort is additionally rejected when it exceeds the model's ceiling
    (via clamp_effort), so a nonsensical pairing can't be saved.
    """
    from genesis.cc.reflection_bridge.reflection_models_config import VALID_DEPTH_KEYS
    from genesis.cc.types import CCModel, EffortLevel, clamp_effort, model_supports_effort

    errors: list[str] = []
    valid_models = VALID_MODEL_NAMES
    valid_efforts = VALID_EFFORT_NAMES

    for depth_key, spec in changes.items():
        if depth_key not in VALID_DEPTH_KEYS:
            errors.append(
                f"Unknown depth '{depth_key}'. Valid: {', '.join(sorted(VALID_DEPTH_KEYS))}"
            )
            continue
        if not isinstance(spec, dict):
            errors.append(f"{depth_key} must be a mapping")
            continue
        for key in spec:
            if key not in ("model", "effort"):
                errors.append(f"Unknown key '{depth_key}.{key}'. Valid: model, effort")
        model = spec.get("model")
        if model is not None and model not in valid_models:
            errors.append(f"{depth_key}.model must be one of {sorted(valid_models)}, got '{model}'")
        effort = spec.get("effort")
        if effort is not None and effort not in valid_efforts:
            errors.append(
                f"{depth_key}.effort must be one of {sorted(valid_efforts)}, got '{effort}'"
            )
        # Ceiling check: reject an effort above the chosen model's supported max.
        if model in valid_models and effort in valid_efforts:
            m = CCModel(model)
            if model_supports_effort(m):
                clamped = clamp_effort(m, EffortLevel(effort))
                if clamped != EffortLevel(effort):
                    errors.append(
                        f"{depth_key}.effort '{effort}' exceeds {model}'s max '{clamped.value}'"
                    )
    return errors


def _validate_contribution(changes: dict) -> list[str]:
    """Validate contribution config changes."""
    errors: list[str] = []
    valid_keys = {"offer_enabled"}
    for key in changes:
        if key not in valid_keys:
            errors.append(f"Unknown key '{key}'. Valid: {', '.join(sorted(valid_keys))}")
    if "offer_enabled" in changes and not isinstance(changes["offer_enabled"], bool):
        errors.append("offer_enabled must be a boolean")
    return errors


def _validate_observability(changes: dict) -> list[str]:
    """Validate observability (spans) config changes."""
    errors: list[str] = []
    if set(changes) - {"spans"}:
        errors.append("Only the 'spans' key is configurable")
    spans = changes.get("spans", {})
    if not isinstance(spans, dict):
        errors.append("'spans' must be a mapping")
        return errors
    if set(spans) - {"enabled", "retention_days"}:
        errors.append("spans keys: enabled (bool), retention_days (int >= 1)")
    if "enabled" in spans and not isinstance(spans["enabled"], bool):
        errors.append("spans.enabled must be a boolean")
    if "retention_days" in spans and (
        not isinstance(spans["retention_days"], int)
        or isinstance(spans["retention_days"], bool)
        or spans["retention_days"] < 1
    ):
        errors.append("spans.retention_days must be an integer >= 1")
    return errors


def _validate_cc_roster(changes: dict) -> list[str]:
    """Validate cc_roster updates: a new `default` must be a known roster model,
    and — for a non-native model — must be actually usable (base_url/model_id set
    and its auth_env present in the environment).

    The runtime guardrail (roster.apply_active) degrades a misconfigured default to
    native Claude rather than going dark; this validator surfaces that misconfig
    LOUDLY at config-write time so a user never believes they're on GLM while
    silently running on Claude (no-silent-degrade)."""
    errors: list[str] = []
    if "default" in changes:
        default = changes["default"]
        if not isinstance(default, str):
            errors.append("default must be a string (a roster model name)")
        else:
            import os

            from genesis.cc.roster import load_roster

            model_defs = dict(load_roster().get("models") or {})
            chg_models = changes.get("models")
            if isinstance(chg_models, dict):
                model_defs.update(chg_models)
            if default not in model_defs:
                avail = ", ".join(sorted(model_defs)) or "(none)"
                errors.append(f"default '{default}' is not a roster model; available: {avail}")
            else:
                entry = model_defs[default] or {}
                native = bool(entry.get("native_subscription")) or default == "claude"
                if not native:
                    base_url = entry.get("anthropic_base_url")
                    model_id = entry.get("model_id")
                    auth_env = entry.get("auth_env")
                    if not (base_url and model_id and auth_env):
                        errors.append(
                            f"default '{default}' is missing anthropic_base_url/model_id/auth_env"
                        )
                    elif not os.environ.get(auth_env):
                        errors.append(
                            f"default '{default}' requires env var {auth_env}, "
                            "which is not set — set it before routing or Genesis "
                            "would silently run on native Claude"
                        )
    return errors


def _validate_ws3_immunity(changes: dict) -> list[str]:
    """Validate ws3_immunity kill-switch changes (see genesis.security.immunity)."""
    from genesis.security.immunity import ENFORCE_NOT_IMPLEMENTED, GATES, MODES

    errors: list[str] = []
    valid_top_keys = {"enabled", "auto_demote", "auto_demote_state", *GATES}
    for key, value in changes.items():
        if key not in valid_top_keys:
            errors.append(f"Unknown key '{key}'. Valid: {', '.join(sorted(valid_top_keys))}")
        elif key == "enabled":
            if not isinstance(value, bool):
                errors.append("'enabled' must be a boolean")
        elif key in GATES:
            if not isinstance(value, dict):
                errors.append(f"'{key}' must be a mapping like {{mode: shadow}}")
            elif value.get("mode") not in MODES:
                errors.append(
                    f"'{key}.mode' must be one of {', '.join(MODES)}; got {value.get('mode')!r}"
                )
            elif value.get("mode") == "enforce" and key in ENFORCE_NOT_IMPLEMENTED:
                # Honesty guard (B4): a gate with no enforce branch must not
                # accept mode=enforce — the config would LIE (rows relabel +
                # auto-demote arms while content still crosses). Remove each
                # gate from the set when its enforce lands.
                errors.append(
                    f"'{key}' does not implement enforce yet (WS-3 B4 ships "
                    "enforce for autonomy + injection only) — shadow/off only"
                )
        elif key == "auto_demote":
            if not isinstance(value, dict):
                errors.append("'auto_demote' must be a mapping")
            else:
                if "enabled" in value and not isinstance(value["enabled"], bool):
                    errors.append("'auto_demote.enabled' must be a boolean")
                for int_key in ("window_minutes", "would_block_threshold"):
                    if int_key in value and (
                        not isinstance(value[int_key], int)
                        or isinstance(value[int_key], bool)  # bool ⊂ int
                        or value[int_key] <= 0
                    ):
                        errors.append(f"'auto_demote.{int_key}' must be a positive int")
        # auto_demote_state: written by immunity.record_demotion via this
        # same overlay; accepted opaquely (hidden from the UI).
    return errors


def _validate_session_ledger_shadow(changes: dict) -> list[str]:
    """Validate ledger-shadow lever changes (see
    genesis.session_awareness.ledger_shadow_config)."""
    from genesis.session_awareness.ledger_shadow_config import MODES

    errors: list[str] = []
    for key, value in changes.items():
        if key not in ("enabled", "mode", "live_opt_in"):
            errors.append(f"Unknown key '{key}'. Valid: enabled, mode, live_opt_in")
        elif key in ("enabled", "live_opt_in"):
            if not isinstance(value, bool):
                errors.append(f"'{key}' must be a boolean")
        elif value not in MODES:
            errors.append(f"'mode' must be one of {', '.join(MODES)}; got {value!r}")
    return errors


def _validate_youtube_fetch(changes: dict) -> list[str]:
    """Validate the YouTube fetch lever (see
    genesis.knowledge.processors.youtube_config)."""
    from genesis.knowledge.processors.youtube_config import TLS_MODES

    errors: list[str] = []
    for key, value in changes.items():
        if key == "audio_max_minutes":
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                errors.append("'audio_max_minutes' must be a non-negative integer")
        elif key != "tls":
            errors.append(f"Unknown key '{key}'. Valid: tls, audio_max_minutes")
        elif value not in TLS_MODES:
            errors.append(f"'tls' must be one of {', '.join(TLS_MODES)}; got {value!r}")
    return errors


def _validate_mcp_staleness_guard(changes: dict) -> list[str]:
    """Validate MCP stale-code-guard lever changes (see
    genesis.observability.mcp_staleness_guard_config)."""
    from genesis.observability.mcp_staleness_guard_config import MODES

    errors: list[str] = []
    for key, value in changes.items():
        if key not in ("enabled", "mode"):
            errors.append(f"Unknown key '{key}'. Valid: enabled, mode")
        elif key == "enabled":
            if not isinstance(value, bool):
                errors.append("'enabled' must be a boolean")
        elif value not in MODES:
            errors.append(f"'mode' must be one of {', '.join(MODES)}; got {value!r}")
    return errors


def _validate_headless_background(changes: dict) -> list[str]:
    """Validate headless-background lever changes (see
    genesis.cc.headless_background_config). One key, `mode`."""
    from genesis.cc.headless_background_config import MODES

    errors: list[str] = []
    for key, value in changes.items():
        if key != "mode":
            errors.append(f"Unknown key '{key}'. Valid: mode")
        elif value not in MODES:
            errors.append(f"'mode' must be one of {', '.join(MODES)}; got {value!r}")
    return errors


def _validate_worktree_ownership(changes: dict) -> list[str]:
    """Validate worktree-ownership lever changes (see
    genesis.observability.worktree_ownership_config)."""
    from genesis.observability.worktree_ownership_config import MODES

    errors: list[str] = []
    for key, value in changes.items():
        if key not in ("enabled", "mode"):
            errors.append(f"Unknown key '{key}'. Valid: enabled, mode")
        elif key == "enabled":
            if not isinstance(value, bool):
                errors.append("'enabled' must be a boolean")
        elif value not in MODES:
            errors.append(f"'mode' must be one of {', '.join(MODES)}; got {value!r}")
    return errors


def _validate_tz_align(changes: dict) -> list[str]:
    """Validate clock-alignment lever changes (see genesis.tz_align_config)."""
    from genesis.tz_align_config import MODES

    errors: list[str] = []
    for key, value in changes.items():
        if key not in ("enabled", "mode"):
            errors.append(f"Unknown key '{key}'. Valid: enabled, mode")
        elif key == "enabled":
            if not isinstance(value, bool):
                errors.append("'enabled' must be a boolean")
        elif value not in MODES:
            errors.append(f"'mode' must be one of {', '.join(MODES)}; got {value!r}")
    return errors


def _validate_main_checkout_guard(changes: dict) -> list[str]:
    """Validate main-checkout guard lever changes (read by
    scripts/hooks/main_checkout_guard.py, which keeps the guard ON for any value
    other than the boolean false)."""
    errors: list[str] = []
    for key, value in changes.items():
        if key != "enabled":
            errors.append(f"Unknown key '{key}'. Valid: enabled")
        elif not isinstance(value, bool):
            errors.append("'enabled' must be a boolean")
    return errors


def _validate_ws2_ledger(changes: dict) -> list[str]:
    """Validate ws2_ledger consumer-lever changes (see
    genesis.ledger.ws2_ledger_config)."""
    from genesis.ledger.ws2_ledger_config import ARBITRATION_MODES, MODES

    errors: list[str] = []
    for key, value in changes.items():
        if key not in ("enabled", "autonomy_feed", "arbitration"):
            errors.append(f"Unknown key '{key}'. Valid: enabled, autonomy_feed, arbitration")
        elif key == "enabled":
            if not isinstance(value, bool):
                errors.append("'enabled' must be a boolean")
        elif key == "arbitration":
            if value not in ARBITRATION_MODES:
                errors.append(
                    f"'arbitration' must be one of {', '.join(ARBITRATION_MODES)}; got {value!r}"
                )
        elif value not in MODES:
            errors.append(f"'autonomy_feed' must be one of {', '.join(MODES)}; got {value!r}")
    return errors


def _validate_lesson_builder(changes: dict) -> list[str]:
    """Validate lesson_builder lever changes (see
    genesis.learning.procedural.lesson_builder_config)."""
    from genesis.learning.procedural.lesson_builder_config import MODES, SEGMENTS

    allowed = {"mode": MODES, "segment": SEGMENTS}
    errors: list[str] = []
    for key, value in changes.items():
        if key not in allowed:
            errors.append(f"Unknown key '{key}'. Valid: {', '.join(allowed)}")
        elif value not in allowed[key]:
            errors.append(f"'{key}' must be one of {', '.join(allowed[key])}; got {value!r}")
    return errors


def _validate_learned_rules(changes: dict) -> list[str]:
    """Validate learned_rules lever changes (see genesis.learning.learned_rules_config)."""
    from genesis.learning.learned_rules_config import MODES, valid_max_new_per_day

    errors: list[str] = []
    for key, value in changes.items():
        if key == "mode":
            if value not in MODES:
                errors.append(f"'mode' must be one of {', '.join(MODES)}; got {value!r}")
        elif key == "max_new_per_day":
            if not valid_max_new_per_day(value):
                errors.append(f"'max_new_per_day' must be an integer from 0 to 50; got {value!r}")
        else:
            errors.append(f"Unknown key '{key}'. Valid: mode, max_new_per_day")
    return errors


def _validate_skill_replay_subconfig(value, replay_modes) -> list[str]:
    """Validate the ``replay`` sub-config of the skill-evolution gate."""
    if not isinstance(value, dict):
        return ["'replay' must be a mapping (mode/epsilon/min_pairs)"]
    errors: list[str] = []
    for k, v in value.items():
        if k == "mode":
            if v not in replay_modes:
                errors.append(f"'replay.mode' must be one of {', '.join(replay_modes)}; got {v!r}")
        elif k == "epsilon":
            # bool is a subclass of int — reject it explicitly.
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not (0.0 <= v < 1.0):
                errors.append("'replay.epsilon' must be a number in [0.0, 1.0)")
        elif k == "min_pairs":
            if isinstance(v, bool) or not isinstance(v, int) or v < 1:
                errors.append("'replay.min_pairs' must be an integer >= 1")
        else:
            errors.append(f"Unknown key 'replay.{k}'. Valid: mode, epsilon, min_pairs")
    return errors


def _validate_skill_evolution_gate(changes: dict) -> list[str]:
    """Validate skill-evolution gate lever changes — the static Critic (mode)
    and the held-out replay gate (replay.*). See
    genesis.learning.skills.skill_gate_config."""
    from genesis.learning.skills.skill_gate_config import MODES, REPLAY_MODES

    errors: list[str] = []
    for key, value in changes.items():
        if key == "enabled":
            if not isinstance(value, bool):
                errors.append("'enabled' must be a boolean")
        elif key == "mode":
            if value not in MODES:
                errors.append(f"'mode' must be one of {', '.join(MODES)}; got {value!r}")
        elif key == "replay":
            errors.extend(_validate_skill_replay_subconfig(value, REPLAY_MODES))
        else:
            errors.append(f"Unknown key '{key}'. Valid: enabled, mode, replay")
    return errors


def _validate_repo_pulse(changes: dict) -> list[str]:
    """Validate repo-pulse lever changes (see
    genesis.session_awareness.repo_pulse_config)."""
    from genesis.session_awareness.repo_pulse_config import (
        _BOOL_KNOBS,
        _INT_KNOBS,
        MODES,
    )
    from genesis.session_awareness.repo_pulse_config import (
        OPEN_PR_MAX_SURFACE_CAP as _OPEN_PR_CAP,
    )

    errors: list[str] = []
    # Every BOOLEAN knob the config advertises must be listed here, or the
    # settings API rejects the key and the switch is reachable only by hand
    # editing the yaml — a lever that reads as operable and is not (Codex P2,
    # PR #1836, on `verification_enabled`). `_BOOL_KNOBS` is the single source
    # the config module already keeps, so a new knob cannot be added there and
    # silently miss this validator.
    valid_keys = ("mode", *_BOOL_KNOBS, *_INT_KNOBS, "inject_confidence_floor")
    for key, value in changes.items():
        if key not in valid_keys:
            errors.append(f"Unknown key '{key}'. Valid: {', '.join(valid_keys)}")
        elif key in _BOOL_KNOBS:
            if not isinstance(value, bool):
                errors.append(f"'{key}' must be a boolean")
        elif key == "mode":
            if value not in MODES:
                errors.append(f"'mode' must be one of {', '.join(MODES)}; got {value!r}")
        elif key == "open_pr_max_surface" and (
            not isinstance(value, bool)
            and isinstance(value, int)
            and value > _OPEN_PR_CAP
        ):
            # Same contract as pr_watch.max_surface — reject, never silently cap.
            errors.append(
                f"'open_pr_max_surface' must be <= {_OPEN_PR_CAP} (the surfacing "
                "hook caps at that; a larger value would be accepted and ignored)"
            )
        elif key == "inject_confidence_floor":
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not 0 <= value <= 1
            ):
                errors.append("'inject_confidence_floor' must be a number in 0..1")
        elif isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            errors.append(f"'{key}' must be a positive int")
    return errors


def _validate_zero_drop(changes: dict) -> list[str]:
    """Validate zero-drop detector lever changes (see
    genesis.session_awareness.zero_drop_config)."""
    from genesis.session_awareness.zero_drop_config import _INT_KNOBS, _PRIORITIES, MODES

    errors: list[str] = []
    valid_keys = ("enabled", "mode", "alert_priority", *_INT_KNOBS)
    for key, value in changes.items():
        if key not in valid_keys:
            errors.append(f"Unknown key '{key}'. Valid: {', '.join(valid_keys)}")
        elif key == "enabled":
            if not isinstance(value, bool):
                errors.append("'enabled' must be a boolean")
        elif key == "mode":
            if value not in MODES:
                errors.append(f"'mode' must be one of {', '.join(MODES)}; got {value!r}")
        elif key == "alert_priority":
            if value not in _PRIORITIES:
                errors.append(
                    f"'alert_priority' must be one of {', '.join(_PRIORITIES)}; got {value!r}"
                )
        elif isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            errors.append(f"'{key}' must be a positive int")
    return errors


def _validate_contributor_worklog(changes: dict) -> list[str]:
    """Validate Contributor Work-Log lever changes (see
    genesis.autonomy.contributor_worklog_config)."""
    from genesis.autonomy.contributor_worklog_config import _INT_KNOBS, MODES

    errors: list[str] = []
    _BOOL_KEYS = ("enabled",)
    # NOTE: `require_approval` is DELIBERATELY not settings-writable. It disables an
    # approval gate on irreversible public posting, so flipping it must be a
    # conscious config-file edit (the gitignored ~/.genesis overlay), never a single
    # unconfirmed settings_update() / dashboard PUT. Rejecting it here (as an unknown
    # key) closes both mutation paths; the overlay is read directly by require_approval().
    valid_keys = (*_BOOL_KEYS, "mode", *_INT_KNOBS)
    for key, value in changes.items():
        if key not in valid_keys:
            errors.append(f"Unknown key '{key}'. Valid: {', '.join(valid_keys)}")
        elif key in _BOOL_KEYS:
            if not isinstance(value, bool):
                errors.append(f"'{key}' must be a boolean")
        elif key == "mode":
            if value not in MODES:
                errors.append(f"'mode' must be one of {', '.join(MODES)}; got {value!r}")
        elif isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            errors.append(f"'{key}' must be a positive int")
    return errors


def _validate_board(changes: dict) -> list[str]:
    """Validate work-board lever changes (see genesis.board.config).

    ``mode`` accepts ``off``/``propose_only`` here, but ``live`` is REJECTED —
    arming the board's GitHub writes is deliberately overlay-file-only, exactly
    as ``_validate_marketing_outreach`` reserves its ``live``. A settings_update
    (MCP tool or dashboard PUT) is reachable by any session, including a
    dispatched one, so accepting ``live`` here would let a model arm public-repo
    writes for itself. The owner arms it by editing
    ``~/.genesis/config/board.local.yaml``, which ``board.config.load_config``
    merges. (Safe to reject unconditionally: ``board`` is not a dashboard FORM
    domain, so no whole-config PUT re-echoes an already-set ``live``.)
    """
    from genesis.board.config import MODES

    errors: list[str] = []
    valid_keys = ("enabled", "mode", "project_owner", "project_number")
    for key, value in changes.items():
        if key not in valid_keys:
            errors.append(f"Unknown key '{key}'. Valid: {', '.join(valid_keys)}")
        elif key == "enabled":
            if not isinstance(value, bool):
                errors.append("'enabled' must be a boolean")
            elif value:
                # Only an owner re-enables: `enabled: true` here would re-arm a
                # `mode: live` overlay the owner paused with `enabled: false`.
                errors.append(
                    "'enabled: true' cannot be set through settings_update — "
                    "re-enabling the board is an owner edit of "
                    "~/.genesis/config/board.local.yaml"
                )
        elif key in ("project_owner", "project_number"):
            # WHICH board the reconciler writes to is overlay-only, like `live`:
            # a session that could repoint it could send Genesis's card writes
            # to a project it controls. scripts/board_setup.py --write-config is
            # the writer; it edits the overlay file directly.
            errors.append(
                f"'{key}' cannot be set through settings_update — run "
                "scripts/board_setup.py --write-config, which records it in "
                "~/.genesis/config/board.local.yaml"
            )
        elif value == "live":
            errors.append(
                "'mode: live' cannot be set through settings_update — arming the "
                "board's GitHub writes is an owner edit of "
                "~/.genesis/config/board.local.yaml"
            )
        elif value not in MODES:
            errors.append(f"'mode' must be one of {', '.join(MODES)}; got {value!r}")
    return errors


def _validate_marketing_outreach(changes: dict) -> list[str]:
    """Validate marketing-outreach lever changes (see
    genesis.outreach.marketing_config).

    ``mode`` accepts ``off``/``observe`` here, but ``live`` is REJECTED — arming
    autonomous cold sending is deliberately overlay-file-only. A settings_update
    (MCP tool or dashboard PUT) is reachable by a foreground/injected model, so
    letting it flip ``mode`` to ``live`` would let the model self-elevate past the
    observe gate. The owner arms live by editing
    ``config/marketing_outreach.local.yaml`` directly (filesystem access, not
    model-reachable); ``marketing_config.load_config`` still merges that overlay so
    an owner-set ``live`` takes effect. Mirrors ``_validate_memory_recall``'s
    reservation of ``entity_lane.mode: live``. (Rejecting the value unconditionally
    is safe because ``marketing_outreach`` is not a dashboard FORM domain — there is
    no whole-config PUT that would re-echo an already-set ``live`` and 422 the save;
    if it is ever added to ``_FORM_DOMAINS``, make this transition-aware or hide
    ``mode`` first.)
    """
    from genesis.outreach.marketing_config import MODES

    errors: list[str] = []
    valid_keys = ("enabled", "mode")
    for key, value in changes.items():
        if key not in valid_keys:
            errors.append(f"Unknown key '{key}'. Valid: {', '.join(valid_keys)}")
        elif key == "enabled" and not isinstance(value, bool):
            errors.append("'enabled' must be a boolean")
        elif key == "mode":
            if value == "live":
                errors.append(
                    "'mode' cannot be set to 'live' via settings — the live gate is "
                    "overlay-file-only. Edit config/marketing_outreach.local.yaml "
                    "directly to arm autonomous cold sending. 'off' and 'observe' "
                    "are settable here."
                )
            elif value not in MODES:
                errors.append(f"'mode' must be one of {', '.join(MODES)}; got {value!r}")
    return errors


def _validate_pr_watch(changes: dict) -> list[str]:
    """Validate pr-watch lever changes (see
    genesis.session_awareness.pr_watch_config)."""
    from genesis.session_awareness.pr_watch_config import _INT_KNOBS, MAX_SURFACE_CAP

    errors: list[str] = []
    valid_keys = ("enabled", *_INT_KNOBS)
    for key, value in changes.items():
        if key not in valid_keys:
            errors.append(f"Unknown key '{key}'. Valid: {', '.join(valid_keys)}")
        elif key == "enabled":
            if not isinstance(value, bool):
                errors.append("'enabled' must be a boolean")
        elif isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            errors.append(f"'{key}' must be a positive int")
        elif key == "max_surface" and value > MAX_SURFACE_CAP:
            # REJECT rather than silently clamp. The surfacing hook applies
            # MAX_SURFACE_CAP regardless, so accepting 50 here meant reporting
            # 50 back to an operator whose config had no effect. A settings
            # surface that lies about what it accepted is worse than one that
            # refuses: the operator has no way to notice.
            errors.append(
                f"'max_surface' must be <= {MAX_SURFACE_CAP} (the surfacing hook "
                f"caps at that; a larger value would be accepted and ignored)"
            )
    return errors


def _validate_memory_recall(changes: dict) -> list[str]:
    """Validate memory_recall changes (see genesis.memory.graph_expansion).

    Rejects anything ``load_recall_config`` would misread so a
    ``settings_update`` can never land a config that only degrades-with-
    warning at recall time. ``entity_lane.mode`` accepts off/shadow only —
    ``live`` is reserved until the lane's live path ships (PR-2 flip
    criteria) — while ``graph_expansion.mode`` accepts the full
    ``graph_expansion.MODES``.
    """
    from genesis.memory.graph_expansion import MODES

    errors: list[str] = []
    _CAPS = ("max_neighbors", "proactive_max_neighbors")
    section_modes = {
        "graph_expansion": MODES,
        "entity_lane": ("off", "shadow"),
        # Reranker on the MCP recall tools — off | live (no shadow).
        "reranker": ("off", "live"),
    }
    for key, value in changes.items():
        if key == "enabled":
            if not isinstance(value, bool):
                errors.append("'enabled' must be a boolean")
        elif key == "proactive":
            # Only the trace kill switch is writable here; the rest of the
            # proactive section (engine enable, per-profile budgets) stays
            # file-edited until it gets its own validation.
            if not isinstance(value, dict):
                errors.append("'proactive' must be a mapping like {trace: off}")
                continue
            for sub_key, sub_value in value.items():
                if sub_key != "trace":
                    errors.append(
                        f"Unknown key 'proactive.{sub_key}'. Only 'proactive.trace' "
                        "is editable here; engine enablement and profile budgets "
                        "are file-edited in config/memory_recall.yaml"
                    )
                elif not (isinstance(sub_value, bool) or sub_value in ("on", "off")):
                    errors.append(f"'proactive.trace' must be on/off or a boolean; got {sub_value!r}")
        elif key in section_modes:
            if not isinstance(value, dict):
                errors.append(f"'{key}' must be a mapping like {{mode: shadow}}")
                continue
            allowed = section_modes[key]
            for sub_key, sub_value in value.items():
                if sub_key == "mode":
                    if sub_value not in allowed:
                        errors.append(
                            f"'{key}.mode' must be one of {', '.join(allowed)}; got {sub_value!r}"
                        )
                elif sub_key in _CAPS and key == "graph_expansion":
                    if (
                        not isinstance(sub_value, int)
                        or isinstance(sub_value, bool)  # bool ⊂ int
                        or not (0 <= sub_value <= 25)
                    ):
                        errors.append(f"'{key}.{sub_key}' must be an int in 0..25")
                elif sub_key == "exclude_link_types" and key == "graph_expansion":
                    if not isinstance(sub_value, list) or not all(
                        isinstance(t, str) for t in sub_value
                    ):
                        errors.append(f"'{key}.exclude_link_types' must be a list of strings")
                else:
                    errors.append(f"Unknown key '{key}.{sub_key}'")
        else:
            errors.append(
                f"Unknown key '{key}'. Valid: enabled, graph_expansion, entity_lane, reranker, "
                "proactive"
            )
    return errors


def _validate_graphstore(changes: dict) -> list[str]:
    """Validate graph-store lever changes (see genesis.memory.graphstore_config)."""
    from genesis.memory.graphstore_config import MODES

    errors: list[str] = []
    valid_keys = ("enabled", "mode")
    for key, value in changes.items():
        if key not in valid_keys:
            errors.append(f"Unknown key '{key}'. Valid: {', '.join(valid_keys)}")
        elif key == "enabled":
            if not isinstance(value, bool):
                errors.append("'enabled' must be a boolean")
        elif value not in MODES:
            errors.append(f"'mode' must be one of {', '.join(MODES)}; got {value!r}")

    # Precondition, not just shape validation: moving the lever to falkordb when
    # the engine is not armed points every memory-graph read at a store that
    # cannot answer. The facade does degrade back to NetworkX, loudly — but a
    # dashboard toggle whose real meaning is "log an error on every recall" is
    # not a setting anyone intends to make, so refuse it where the operator can
    # still see why.
    #
    # The socket is the SYNC-checkable half. An armed engine holding an EMPTY
    # projection needs an async query to detect, and is caught one layer down:
    # FalkorGraphStore.traverse raises rather than reporting every root as
    # neighbourless.
    #
    # JUDGE THE EFFECTIVE POST-UPDATE STATE, not the incoming keys. Testing
    # `changes` alone was wrong in BOTH directions, and the two callers hit one
    # each. The dashboard submits the whole current config, so an operator
    # turning `enabled` off while the stored mode is falkordb still sends
    # `mode: falkordb` — and if the socket has since disappeared, the check
    # refused the save, trapping the install in a mode it could no longer leave.
    # The MCP sends partial updates, so flipping `enabled` to true against a
    # stored `mode: falkordb` carried no `mode` key at all and skipped the check
    # entirely. The precondition belongs to the state the update RESULTS IN:
    # required only when the effective config both enables the lever and selects
    # falkordb, which also mirrors `effective_mode()`'s own `is True` test.
    #
    # And judge whether the result would actually DEPEND on the engine. The
    # shipped default is falkordb, but with no install overlay setting `mode` and
    # no engine unit rendered, reads stay quietly on networkx (the where-present
    # guard, graphstore_config.selection). Requiring the socket there would
    # refuse every save on an install that never provisioned the engine. The
    # result depends on it when this update or the stored overlay sets `mode`
    # (written to the overlay, it is loud), or the unit is enabled.
    from genesis.memory.graphstore_config import (
        engine_unit_present,
        load_config,
        mode_set_by_overlay,
    )

    effective = {**load_config(), **changes}
    depends = "mode" in changes or mode_set_by_overlay() or engine_unit_present()
    if (
        depends
        and effective.get("enabled", True) is True
        and effective.get("mode") == "falkordb"
    ):
        from genesis.env import falkordb_socket_path

        socket_path = falkordb_socket_path()
        if not Path(socket_path).exists():
            errors.append(
                "'mode' cannot be set to falkordb: the graph engine is not armed "
                f"(no socket at {socket_path}). Start it with "
                "`systemctl --user start genesis-falkordb`, build the projection with "
                "`python -m genesis.memory.graphstore_project`, then set the mode."
            )
    return errors


def _validate_entity_adjudication(changes: dict) -> list[str]:
    """Validate entity-adjudication lever changes (see
    genesis.memory.entity_adjudication_config)."""
    from genesis.memory.entity_adjudication_config import (
        INT_KNOBS,
        MODES,
    )

    errors: list[str] = []
    valid_keys = ("enabled", "mode", "sweep_enabled", *INT_KNOBS)
    for key, value in changes.items():
        if key not in valid_keys:
            errors.append(f"Unknown key '{key}'. Valid: {', '.join(valid_keys)}")
        elif key in ("enabled", "sweep_enabled"):
            if not isinstance(value, bool):
                errors.append(f"'{key}' must be a boolean")
        elif key == "mode":
            settable = [m for m in MODES if m != "live"]
            if value == "live":
                errors.append(
                    "'live' is fenced until #2742 (a merge-time check that a pair's "
                    f"approval has not gone stale); use one of {', '.join(settable)}"
                )
            elif value not in MODES:
                errors.append(f"'mode' must be one of {', '.join(settable)}; got {value!r}")
        elif isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            errors.append(f"'{key}' must be a positive int")
    return errors


def _validate_cc_rate_limit_resume(changes: dict) -> list[str]:
    """Validate rate-limit resume lever changes (see
    genesis.cc.rate_limit_resume_config)."""
    from genesis.cc.rate_limit_resume_config import INT_KNOBS, MODES

    errors: list[str] = []
    valid_keys = ("enabled", "mode", "conversation_resume_profile", *INT_KNOBS)
    for key, value in changes.items():
        if key not in valid_keys:
            errors.append(f"Unknown key '{key}'. Valid: {', '.join(valid_keys)}")
        elif key == "enabled":
            if not isinstance(value, bool):
                errors.append("'enabled' must be a boolean")
        elif key == "mode":
            if value not in MODES:
                errors.append(f"'mode' must be one of {', '.join(MODES)}; got {value!r}")
        elif key == "conversation_resume_profile":
            if not isinstance(value, str) or not value.strip():
                errors.append("'conversation_resume_profile' must be a non-empty string")
        elif isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            errors.append(f"'{key}' must be a positive int")
    return errors


def _validate_cc_foreground_reaper(changes: dict) -> list[str]:
    """Validate foreground-liveness reaper lever changes (see
    genesis.cc.foreground_reaper_config)."""
    from genesis.cc.foreground_reaper_config import INT_KNOBS, MODES

    errors: list[str] = []
    valid_keys = ("enabled", "mode", "close_dead", *INT_KNOBS)
    for key, value in changes.items():
        if key not in valid_keys:
            errors.append(f"Unknown key '{key}'. Valid: {', '.join(valid_keys)}")
        elif key in ("enabled", "close_dead"):
            if not isinstance(value, bool):
                errors.append(f"'{key}' must be a boolean")
        elif key == "mode":
            if value not in MODES:
                errors.append(f"'mode' must be one of {', '.join(MODES)}; got {value!r}")
        elif isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            errors.append(f"'{key}' must be a positive int")
    return errors


def _validate_ego_reconcile(changes: dict) -> list[str]:
    """Validate ego reconcile-stage lever changes (see
    genesis.ego.reconcile_config). Runtime already degrades to shadow on a bad
    read; this rejects bad WRITES so settings_update reports the error instead of
    silently persisting e.g. `enabled: "false"` (truthy) or an unknown mode."""
    from genesis.ego.reconcile_config import INT_KNOBS, MODES

    errors: list[str] = []
    valid_keys = ("enabled", "mode", *INT_KNOBS)
    for key, value in changes.items():
        if key not in valid_keys:
            errors.append(f"Unknown key '{key}'. Valid: {', '.join(valid_keys)}")
        elif key == "enabled":
            if not isinstance(value, bool):
                errors.append("'enabled' must be a boolean")
        elif key == "mode":
            if value not in MODES:
                errors.append(f"'mode' must be one of {', '.join(MODES)}; got {value!r}")
        elif isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            errors.append(f"'{key}' must be a positive int")
    return errors


def _validate_voice_act(changes: dict) -> list[str]:
    """Validate voice-ACT lever changes (see
    genesis.channels.voice.voice_act_config). Rejects bad WRITES so
    settings_update reports the error instead of silently persisting e.g.
    `enabled: "false"` (truthy) or an unknown `mode`."""
    from genesis.channels.voice.voice_act_config import MODES

    errors: list[str] = []
    valid_keys = ("enabled", "mode")
    for key, value in changes.items():
        if key not in valid_keys:
            errors.append(f"Unknown key '{key}'. Valid: {', '.join(valid_keys)}")
        elif key == "enabled" and not isinstance(value, bool):
            errors.append("'enabled' must be a boolean")
        elif key == "mode" and value not in MODES:
            errors.append(f"'mode' must be one of {', '.join(MODES)}; got {value!r}")
    return errors


def _validate_file_viewer_secrets(changes: dict) -> list[str]:
    """Validate the file-viewer secrets lever (see
    genesis.dashboard.file_viewer_secrets_config). Rejects bad WRITES so
    settings_update reports the error instead of persisting e.g.
    `enabled: "false"` (truthy) or `mode: true`."""
    from genesis.dashboard.file_viewer_secrets_config import MODES

    errors: list[str] = []
    valid_keys = ("enabled", "mode")
    for key, value in changes.items():
        if key not in valid_keys:
            errors.append(f"Unknown key '{key}'. Valid: {', '.join(valid_keys)}")
        elif key == "enabled" and not isinstance(value, bool):
            errors.append("'enabled' must be a boolean")
        elif key == "mode" and value not in MODES:
            errors.append(f"'mode' must be one of {', '.join(MODES)}; got {value!r}")
    return errors


def _validate_voice_recency_resume(changes: dict) -> list[str]:
    """Validate voice recency-resume lever changes (see
    genesis.channels.voice.voice_recency_resume_config). Rejects bad WRITES so
    settings_update reports the error instead of silently persisting e.g.
    `enabled: "false"` (truthy), an unknown `mode`/`scope`, or a non-positive
    turn/char/age value."""
    from genesis.channels.voice.voice_recency_resume_config import MODES, SCOPES

    errors: list[str] = []
    valid_keys = ("enabled", "mode", "scope", "max_turns", "max_chars", "max_age_hours")
    for key, value in changes.items():
        if key not in valid_keys:
            errors.append(f"Unknown key '{key}'. Valid: {', '.join(valid_keys)}")
        elif key == "enabled" and not isinstance(value, bool):
            errors.append("'enabled' must be a boolean")
        elif key == "mode" and value not in MODES:
            errors.append(f"'mode' must be one of {', '.join(MODES)}; got {value!r}")
        elif key == "scope" and value not in SCOPES:
            errors.append(f"'scope' must be one of {', '.join(SCOPES)}; got {value!r}")
        elif key in ("max_turns", "max_chars") and (
            isinstance(value, bool) or not isinstance(value, int) or value <= 0
        ):
            errors.append(f"'{key}' must be a positive integer; got {value!r}")
        elif (
            key == "max_age_hours"
            and value is not None
            and (isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0)
        ):
            errors.append("'max_age_hours' must be a positive number or null")
    return errors


def _validate_memory_integrity(changes: dict) -> list[str]:
    """Validate memory-integrity lever changes (see
    genesis.memory.integrity_config). Runtime already fail-safe-coerces at read
    time; this rejects bad WRITES so settings_update reports the error instead of
    silently persisting e.g. `enabled: "false"` (truthy) or `rerank: "false"`."""
    from genesis.memory.integrity_config import _FLOAT01_KNOBS, _INT_KNOBS, MODES

    errors: list[str] = []
    valid_keys = ("enabled", "mode", "rerank", "rerank_timeout_s", *_INT_KNOBS, *_FLOAT01_KNOBS)
    for key, value in changes.items():
        if key not in valid_keys:
            errors.append(f"Unknown key '{key}'. Valid: {', '.join(valid_keys)}")
        elif key in ("enabled", "rerank"):
            if not isinstance(value, bool):
                errors.append(f"'{key}' must be a boolean")
        elif key == "mode":
            if value not in MODES:
                errors.append(f"'mode' must be one of {', '.join(MODES)}; got {value!r}")
        elif key == "rerank_timeout_s":
            if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
                errors.append("'rerank_timeout_s' must be a positive number")
        elif key in _FLOAT01_KNOBS:
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not 0 <= value <= 1
            ):
                errors.append(f"'{key}' must be a number in 0..1")
        elif isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            errors.append(f"'{key}' must be a positive int")
    return errors


def _validate_surplus_ideation_promotion(changes: dict) -> list[str]:
    """Validate surplus ideation-promotion lever changes (see
    genesis.surplus.promotion_config). Runtime already fails safe (disabled on a
    bad `enabled`, default cap on a bad knob); this rejects bad WRITES so
    settings_update reports the error instead of silently persisting e.g.
    `enabled: "false"` (truthy) or a zero cap."""
    from genesis.surplus.promotion_config import INT_KNOBS

    errors: list[str] = []
    valid_keys = ("enabled", *INT_KNOBS)
    for key, value in changes.items():
        if key not in valid_keys:
            errors.append(f"Unknown key '{key}'. Valid: {', '.join(valid_keys)}")
        elif key == "enabled":
            if not isinstance(value, bool):
                errors.append("'enabled' must be a boolean")
        elif isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            errors.append(f"'{key}' must be a positive int")
    return errors


def _validate_follow_up_watchdog(changes: dict) -> list[str]:
    """Validate follow-up watchdog lever changes (see
    genesis.awareness.follow_up_watchdog_config)."""
    from genesis.awareness.follow_up_watchdog_config import (
        _VALID_ALERT_PRIORITY,
        INT_KNOBS,
    )

    errors: list[str] = []
    valid_keys = ("enabled", "alert_priority", *INT_KNOBS)
    for key, value in changes.items():
        if key not in valid_keys:
            errors.append(f"Unknown key '{key}'. Valid: {', '.join(valid_keys)}")
        elif key == "enabled":
            if not isinstance(value, bool):
                errors.append("'enabled' must be a boolean")
        elif key == "alert_priority":
            if value not in _VALID_ALERT_PRIORITY:
                errors.append(
                    f"'alert_priority' must be one of {', '.join(_VALID_ALERT_PRIORITY)}; "
                    f"got {value!r}"
                )
        elif isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            errors.append(f"'{key}' must be a positive int")
    return errors


def _validate_ledger_escalation(changes: dict) -> list[str]:
    """Validate ledger-escalation lever changes (see
    genesis.session_awareness.ledger_escalation_config)."""
    from genesis.db.crud.session_charters import VALID_ADDED_BY
    from genesis.session_awareness.ledger_escalation_config import (
        _VALID_PRIORITY,
        INT_KNOBS,
    )

    errors: list[str] = []
    valid_keys = ("enabled", "priority", "escalate_added_by", *INT_KNOBS)
    for key, value in changes.items():
        if key not in valid_keys:
            errors.append(f"Unknown key '{key}'. Valid: {', '.join(valid_keys)}")
        elif key == "enabled":
            if not isinstance(value, bool):
                errors.append("'enabled' must be a boolean")
        elif key == "priority":
            if value not in _VALID_PRIORITY:
                errors.append(
                    f"'priority' must be one of {', '.join(_VALID_PRIORITY)}; got {value!r}"
                )
        elif key == "escalate_added_by":
            if not isinstance(value, list) or not value:
                errors.append("'escalate_added_by' must be a non-empty list")
            else:
                unknown = [v for v in value if v not in VALID_ADDED_BY]
                if unknown:
                    errors.append(
                        f"'escalate_added_by' has unknown provenance {unknown}; "
                        f"valid: {', '.join(sorted(VALID_ADDED_BY))}"
                    )
        elif isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            errors.append(f"'{key}' must be a positive int")
    return errors


def _validate_context_injection_watch(changes: dict) -> list[str]:
    """Validate context-injection watcher lever changes (see
    genesis.awareness.context_injection_watch_config)."""
    from genesis.awareness.context_injection_watch_config import (
        _VALID_ALERT_PRIORITY,
        INT_KNOBS,
    )

    errors: list[str] = []
    valid_keys = ("enabled", "alert_priority", *INT_KNOBS)
    for key, value in changes.items():
        if key not in valid_keys:
            errors.append(f"Unknown key '{key}'. Valid: {', '.join(valid_keys)}")
        elif key == "enabled":
            if not isinstance(value, bool):
                errors.append("'enabled' must be a boolean")
        elif key == "alert_priority":
            if value not in _VALID_ALERT_PRIORITY:
                errors.append(
                    f"'alert_priority' must be one of {', '.join(_VALID_ALERT_PRIORITY)}; "
                    f"got {value!r}"
                )
        elif isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            errors.append(f"'{key}' must be a positive int")
    return errors


def _validate_callsite_outage_notify(changes: dict) -> list[str]:
    """Validate call-site outage page lever changes (see
    genesis.routing.exhaustion_notify)."""
    from genesis.routing.exhaustion_notify import (
        MAX_COOLDOWN_HOURS,
        MAX_WINDOW_MINUTES,
        MODES,
    )

    errors: list[str] = []
    numeric = ("window_minutes", "min_calls", "exhausted_share", "recent_minutes", "cooldown_hours")
    valid_keys = ("enabled", "mode", *numeric)
    for key, value in changes.items():
        if key not in valid_keys:
            errors.append(f"Unknown key '{key}'. Valid: {', '.join(valid_keys)}")
        elif key == "enabled":
            if not isinstance(value, bool):
                errors.append("'enabled' must be a boolean")
        elif key == "mode":
            if value not in MODES:
                errors.append(f"'mode' must be one of {', '.join(MODES)}; got {value!r}")
        elif (
            isinstance(value, bool)
            or not isinstance(value, int | float)
            or value != value  # NaN
            or value in (float("inf"), float("-inf"))
            or value <= 0
        ):
            errors.append(f"'{key}' must be a positive, finite number")
        elif key == "exhausted_share" and value > 1:
            errors.append("'exhausted_share' must be at most 1")
        elif key == "min_calls" and not isinstance(value, int):
            errors.append("'min_calls' must be a whole number")
        elif key == "window_minutes" and value > MAX_WINDOW_MINUTES:
            errors.append(f"'window_minutes' must be at most {MAX_WINDOW_MINUTES} (a day)")
        elif key == "cooldown_hours" and value > MAX_COOLDOWN_HOURS:
            errors.append(f"'cooldown_hours' must be at most {MAX_COOLDOWN_HOURS} (a week)")
    if not errors and ({"window_minutes", "recent_minutes"} & changes.keys()):
        from genesis.routing.exhaustion_notify import load_config

        merged = {**load_config(), **changes}
        window, recent = merged.get("window_minutes"), merged.get("recent_minutes")
        if (
            isinstance(window, int | float)
            and isinstance(recent, int | float)
            and recent >= window
        ):
            errors.append(
                f"'recent_minutes' ({recent}) must be below 'window_minutes' ({window})"
            )
    return errors


def _validate_provider_outage_notify(changes: dict) -> list[str]:
    """Validate dead-provider notify lever changes (see
    genesis.awareness.provider_notify_config)."""
    from genesis.awareness.provider_notify_config import MODES

    errors: list[str] = []
    valid_keys = ("enabled", "mode")
    for key, value in changes.items():
        if key not in valid_keys:
            errors.append(f"Unknown key '{key}'. Valid: {', '.join(valid_keys)}")
        elif key == "enabled":
            if not isinstance(value, bool):
                errors.append("'enabled' must be a boolean")
        elif value not in MODES:
            errors.append(f"'mode' must be one of {', '.join(MODES)}; got {value!r}")
    return errors


def _validate_egress_scrub(changes: dict) -> list[str]:
    """Validate egress-scrub setting changes (genesis.security.egress_scrub_config).
    The runtime enforces on a bad value; this rejects bad WRITES."""
    from genesis.security.egress_scrub_config import MODES

    errors: list[str] = []
    for key, value in changes.items():
        if key != "mode":
            errors.append(f"Unknown key '{key}'. Valid: mode")
        elif value not in MODES:
            errors.append(f"'mode' must be one of {', '.join(MODES)}; got {value!r}")
    return errors


def _validate_session_observer(changes: dict) -> list[str]:
    """Validate session-observer setting changes (see
    genesis.memory.session_observer_config). The runtime already falls back to
    the default on a bad value; this rejects bad WRITES so settings_update
    reports the error instead of persisting a value that is then ignored."""
    from genesis.memory.session_observer_config import (
        ATTEMPT_TIMEOUT_MAX_S,
        ATTEMPT_TIMEOUT_MIN_S,
        parse_attempt_timeout,
        parse_backlog_max_age_days,
    )

    errors: list[str] = []
    valid_keys = ("attempt_timeout_s", "backlog_max_age_days")
    for key, value in changes.items():
        if key not in valid_keys:
            errors.append(f"Unknown key '{key}'. Valid: {', '.join(valid_keys)}")
        elif key == "attempt_timeout_s" and parse_attempt_timeout(value) is None:
            errors.append(
                f"'attempt_timeout_s' must be a number from {ATTEMPT_TIMEOUT_MIN_S} "
                f"to {ATTEMPT_TIMEOUT_MAX_S}; got {value!r}"
            )
        elif key == "backlog_max_age_days" and parse_backlog_max_age_days(value) is None:
            errors.append(
                "'backlog_max_age_days' must be a whole number of days, 0 or more "
                f"(0 = no age limit); got {value!r}"
            )
    return errors


def _validate_codex_validator(changes: dict) -> list[str]:
    from genesis._config_overlay import merge_local_overlay
    from genesis.session_awareness.codex_validator_config import read_base, valid_gate

    if not valid_gate(changes):
        return ["Only the boolean dry_run_only field is accepted"]
    try:
        path = _CONFIG_DIR / "codex_validator.yaml"
        current = merge_local_overlay(read_base(path), path, strict=True)
        if valid_gate(_deep_merge(current, changes)):
            return []
    except Exception:
        return ["Cannot read a valid validator base or retained overlay; repair it before changing the preview-only gate"]
    return ["Prospective validator settings retain invalid keys or types; repair the selected overlay first"]


_DOMAIN_VALIDATORS: dict[str, Any] = {
    "codex_validator": _validate_codex_validator,
    "graphstore": _validate_graphstore,
    "ego_reconcile": _validate_ego_reconcile,
    "follow_up_watchdog": _validate_follow_up_watchdog,
    "ledger_escalation": _validate_ledger_escalation,
    "context_injection_watch": _validate_context_injection_watch,
    "callsite_outage_notify": _validate_callsite_outage_notify,
    "provider_outage_notify": _validate_provider_outage_notify,
    "egress_scrub": _validate_egress_scrub,
    "session_observer": _validate_session_observer,
    "surplus_ideation_promotion": _validate_surplus_ideation_promotion,
    "memory_integrity": _validate_memory_integrity,
    "entity_adjudication": _validate_entity_adjudication,
    "cc_rate_limit_resume": _validate_cc_rate_limit_resume,
    "cc_foreground_reaper": _validate_cc_foreground_reaper,
    "youtube_fetch": _validate_youtube_fetch,
    "mcp_staleness_guard": _validate_mcp_staleness_guard,
    "headless_background": _validate_headless_background,
    "worktree_ownership": _validate_worktree_ownership,
    "tz_align": _validate_tz_align,
    "main_checkout_guard": _validate_main_checkout_guard,
    "voice_act": _validate_voice_act,
    "voice_recency_resume": _validate_voice_recency_resume,
    "file_viewer_secrets": _validate_file_viewer_secrets,
    "tts": _validate_tts,
    "ws3_immunity": _validate_ws3_immunity,
    "memory_recall": _validate_memory_recall,
    "session_ledger_shadow": _validate_session_ledger_shadow,
    "ws2_ledger": _validate_ws2_ledger,
    "learned_rules": _validate_learned_rules,
    "lesson_builder": _validate_lesson_builder,
    "repo_pulse": _validate_repo_pulse,
    "zero_drop": _validate_zero_drop,
    "contributor_worklog": _validate_contributor_worklog,
    "board": _validate_board,
    "marketing_outreach": _validate_marketing_outreach,
    "pr_watch": _validate_pr_watch,
    "skill_evolution_gate": _validate_skill_evolution_gate,
    "cc_roster": _validate_cc_roster,
    "resilience": _validate_resilience,
    "inbox_monitor": _validate_inbox_monitor,
    "autonomous_cli_policy": _validate_autonomous_cli_policy,
    "updates": _validate_updates,
    "surplus": _validate_surplus,
    "ego": _validate_ego,
    "channels": _validate_channels,
    "reflection_models": _validate_reflection_models,
    "contribution": _validate_contribution,
    "observability": _validate_observability,
}


# ── Shared validation helpers ──────────────────────────────────────────


def _validate_float_range(
    d: dict,
    key: str,
    lo: float,
    hi: float,
    errors: list[str],
) -> None:
    if key not in d:
        return
    try:
        val = float(d[key])
        if val < lo or val > hi:
            errors.append(f"{key} must be {lo}-{hi}, got {val}")
    except (ValueError, TypeError):
        errors.append(f"{key} must be a number, got {d[key]!r}")


def _validate_positive_int(d: dict, key: str, errors: list[str]) -> None:
    _validate_int(d, key, errors, minimum=1)


def _validate_int(d: dict, key: str, errors: list[str], *, minimum: int = 1) -> bool:
    """Append an error unless ``d[key]`` is an integer >= ``minimum``.

    Returns True only when the key is present AND valid, so a caller can add
    its own further bounds without re-parsing.
    """
    if key not in d:
        return False
    raw = d[key]
    # int() alone was too forgiving: `true` became 1, 2.7 became 2 and was
    # reported "applied", and inf raised OverflowError out of the validator.
    # Same rule as the inbox config loader, so what this accepts is what the
    # loader keeps (#2447 review): no bools, no fractions; 4.0 and "4" are ints.
    if isinstance(raw, bool) or (isinstance(raw, float) and not raw.is_integer()):
        errors.append(f"{key} must be an integer, got {raw!r}")
        return False
    try:
        val = int(raw)
    except (ValueError, TypeError, OverflowError):
        errors.append(f"{key} must be an integer, got {raw!r}")
        return False
    if val < minimum:
        errors.append(
            f"{key} must be a positive integer, got {val}" if minimum == 1
            else f"{key} must be an integer >= {minimum}, got {val}"
        )
        return False
    return True


# ── Tool implementations ──────────────────────────────────────────────


async def _impl_settings_list() -> list[dict]:
    return [
        {
            "domain": d.name,
            "description": d.description,
            "readonly": d.readonly,
            "readonly_reason": d.readonly_reason,
            "needs_restart": d.needs_restart,
            "dedicated_tool": d.dedicated_tool,
        }
        for d in _DOMAIN_REGISTRY.values()
    ]


async def _impl_settings_get(domain: str) -> dict:
    entry = _DOMAIN_REGISTRY.get(domain)
    if entry is None:
        available = ", ".join(sorted(_DOMAIN_REGISTRY))
        return {"error": f"Unknown domain '{domain}'. Available: {available}"}

    if entry.dedicated_tool:
        return {
            "domain": domain,
            "note": f"Use the '{entry.dedicated_tool}' tool for richer access to {domain} settings.",
            "readonly": entry.readonly,
            "dedicated_tool": entry.dedicated_tool,
        }

    config = _load_yaml_merged(entry.config_filename)
    # Strip deprecated/hidden fields before serving
    for field in entry.hidden_fields:
        config.pop(field, None)
        wrapper = config.get(domain)
        if isinstance(wrapper, dict):
            wrapper.pop(field, None)
    local_file = _local_filename(entry.config_filename)
    has_local = (_USER_CONFIG_DIR / local_file).is_file() or (_CONFIG_DIR / local_file).is_file()
    result = {
        "domain": domain,
        "config": config,
        "readonly": entry.readonly,
        "needs_restart": entry.needs_restart,
        "source_file": f"config/{entry.config_filename}",
    }
    if has_local:
        result["local_override_file"] = f"~/.genesis/config/{local_file}"
    return result


# Advisory only: `live` is still applied. Remove once #5525 (nightly consolidation and
# the dashboard undo page) lands; the owner chose a warning over a refusal, 2026-12-11.
_LEARNED_RULES_LIVE_WARNING = (
    "learned_rules is now live: stored rules reach sessions. Consolidation and the "
    "dashboard undo page (#5525) are not built yet, so a wrong rule stays in every "
    "session until its row is retired by hand AND the learned files are re-rendered "
    "(identity.learned.render_all, or a server restart). Setting mode back to shadow "
    "stops all of them at once."
)


async def _impl_settings_update(
    domain: str,
    changes: dict,
    dry_run: bool = False,
    confirm_disable_approval_gate: bool = False,
    actor: str = "user via mcp settings_update",
) -> dict:
    entry = _DOMAIN_REGISTRY.get(domain)
    if entry is None:
        available = ", ".join(sorted(_DOMAIN_REGISTRY))
        return {"error": f"Unknown domain '{domain}'. Available: {available}"}

    if entry.readonly:
        return {
            "domain": domain,
            "error": f"Domain '{domain}' is read-only. {entry.description}",
        }

    if entry.dedicated_tool:
        return {
            "domain": domain,
            "error": f"Use the '{entry.dedicated_tool}' tool to modify {domain} settings.",
        }

    if domain == "ego" and not dry_run:
        from genesis.caller_context import caller_context
        from genesis.ego.config import CONTINUOUS_SETTING_KEYS

        if CONTINUOUS_SETTING_KEYS.intersection(changes) and caller_context().unsupervised_dispatched:
            return {"domain": domain, "error": "Continuous Ego settings require an owner-attended session"}

    # Normalize: inbox_monitor YAML has a top-level wrapper key
    if domain == "inbox_monitor" and "inbox_monitor" not in changes:
        changes = {"inbox_monitor": changes}

    secrets_turned_on = False
    try:
        async with (nullcontext() if dry_run else _settings_write_lock()):
            ego_base = ego_overlay = None
            if domain == "ego":
                ego_base, ego_overlay, errors = _prepare_ego_settings_write(changes)
            else:
                validator = _DOMAIN_VALIDATORS.get(domain)
                errors = validator(changes) if validator else []
            if errors:
                return {
                    "domain": domain,
                    "error": "validation failed",
                    "validation_errors": errors,
                }

            # Judged under the write lock, against the state read under it, so a
            # concurrent write cannot change what "turns it on" means in between.
            # Best-effort: a session with a shell can still edit the YAML itself;
            # the effective-state alert (awareness tick) is the backstop.
            if domain == "file_viewer_secrets" and not dry_run:
                from genesis.caller_context import caller_context

                if (
                    file_viewer_secrets_turns_on(_load_yaml_merged(entry.config_filename), changes)
                    and caller_context().unsupervised_dispatched
                ):
                    return {
                        "domain": domain,
                        "error": (
                            "Turning file_viewer_secrets on requires an owner-attended session "
                            "(turning it off is always allowed)"
                        ),
                    }
            if domain == "egress_scrub" and not dry_run:
                from genesis.caller_context import caller_context

                # Turning the egress scrub down sends unscrubbed text to providers
                # that may keep it: an owner-attended session's decision only.
                if caller_context().unsupervised_dispatched and changes != {"mode": "enforce"}:
                    return {
                        "domain": domain,
                        "error": (
                            'From an unattended session egress_scrub accepts only {"mode": '
                            '"enforce"}; any other change requires an owner-attended session'
                        ),
                    }
            if domain == "headless_background" and not dry_run:
                from genesis.caller_context import caller_context

                # allow turns background work and the future-turn tools back on
                # for every headless launch (#5948); like the other loosening
                # levers, only an owner-attended session may choose it. An
                # unattended session may send exactly prevent: any other update,
                # an empty one included, rewrites the overlay and can hand the
                # effective mode back to a base file that says allow.
                if caller_context().unsupervised_dispatched and changes != {"mode": "prevent"}:
                    return {
                        "domain": domain,
                        "error": (
                            "From an unattended session headless_background accepts only "
                            '{"mode": "prevent"}; any other change requires an '
                            "owner-attended session"
                        ),
                    }

            # Protected key: disabling the mandatory approval gate needs explicit
            # confirmation (see gate_disable_error).
            gate_err = gate_disable_error(
                domain,
                changes,
                confirmed=confirm_disable_approval_gate,
            )
            if gate_err:
                return {"domain": domain, "error": gate_err}

            # Merge changes into the local overlay (NOT the base file).
            # The base file stays git-tracked and clean for upstream updates.
            new_local = ego_overlay if ego_overlay is not None else _deep_merge(
                _load_yaml_local(entry.config_filename), changes,
            )

            if dry_run:
                # Show what the full merged config would look like
                base = ego_base if ego_base is not None else _load_yaml(entry.config_filename)
                preview = {
                    "domain": domain,
                    "status": "dry_run_ok",
                    "changes_applied": changes,
                    "merged_preview": _deep_merge(base, new_local),
                    "needs_restart": entry.needs_restart,
                }
                if domain == "learned_rules" and changes.get("mode") == "live":
                    preview["warning"] = _LEARNED_RULES_LIVE_WARNING
                return preview

            # Capture the gate's EFFECTIVE value BEFORE the write, so the disable alert
            # fires only on a genuine true→false transition (a settings save that still
            # carries manual_approval_required=false while the gate was already off must
            # not re-page — especially now that critical_observation has a 0-window).
            gate_was_off = (
                domain == "autonomous_cli_policy"
                and _load_yaml_merged(entry.config_filename).get(
                    "manual_approval_required",
                    True,
                )
                is False
            )
            secrets_lever_was_on = domain == "file_viewer_secrets" and file_viewer_secrets_on(
                _load_yaml_merged(entry.config_filename),
            )

            # Atomic write to .local.yaml (provenance-stamped: user-set config must
            # never read as an anomaly to a future session).
            local_file = _local_filename(entry.config_filename)
            if domain == "file_viewer_secrets":
                await end_file_viewer_secrets_period_before_enable(
                    actor,
                    was_on=secrets_lever_was_on,
                    will_be_on=file_viewer_secrets_on(
                        _deep_merge(_load_yaml(entry.config_filename), new_local)
                    ),
                )
            try:
                _atomic_yaml_write(local_file, new_local, provenance=actor)
            except Exception:
                logger.error(
                    "Failed to write local settings for %s",
                    domain,
                    exc_info=True,
                )
                return {"domain": domain, "error": "Failed to write local config file"}
            if domain == "file_viewer_secrets":
                secrets_turned_on = await apply_file_viewer_secrets_transition(
                    actor,
                    was_on=secrets_lever_was_on,
                    now_on=file_viewer_secrets_on(_load_yaml_merged(entry.config_filename)),
                    now_effective=file_viewer_secrets_visible(),
                )

    except ConfigWriteLockError:
        logger.warning("Could not lock local configuration for %s", domain, exc_info=True)
        return {"domain": domain, "error": "Could not lock the local configuration directory"}

    result: dict = {
        "domain": domain,
        "status": "applied",
        "changes_applied": changes,
        "local_override_file": f"~/.genesis/config/{local_file}",
        "needs_restart": entry.needs_restart,
    }
    if entry.needs_restart:
        result["note"] = "Changes saved. Restart genesis-server for them to take effect."
    if domain == "learned_rules" and changes.get("mode") == "live":
        result["warning"] = _LEARNED_RULES_LIVE_WARNING
    if (
        domain == "autonomous_cli_policy"
        and changes.get("manual_approval_required") is False
        and not gate_was_off  # only on a genuine true→false transition
    ):
        result["warning"] = (
            "The mandatory approval gate is now DISABLED: autonomous Claude "
            "Code sessions dispatch without per-run approval until "
            "manual_approval_required is set back to true."
        )
        logger.warning(
            "manual_approval_required disabled via %s (confirmed)",
            actor,
        )
        # Owner-facing loudness from the MCP process (no live outreach
        # pipeline here): a critical observation — the server's
        # critical-observations job pages it to Telegram. Best-effort; the
        # provenance stamp + warning above remain the durable record.
        await write_gate_disable_alert(actor)
    elif domain == "autonomous_cli_policy" and changes.get("manual_approval_required") is True:
        # Gate restored: resolve the standing alert immediately so a stale
        # "running without approval" critical cannot page after re-enable.
        await resolve_gate_disable_alert(actor)
    if secrets_turned_on:
        result["warning"] = FILE_VIEWER_SECRETS_ON_WARNING

    return result


FILE_VIEWER_SECRETS_ON_WARNING = (
    "file_viewer_secrets is now ON: every credential in the install's secrets.env "
    "is visible and editable to a signed-in dashboard operator until it is set back "
    "to off (Settings -> file_viewer_secrets)."
)

_FILE_VIEWER_SECRETS_ALERT_SOURCE = "file_viewer_secrets_guard"  # pragma: allowlist secret — an observation source name


def file_viewer_secrets_on(cfg: dict) -> bool:
    """Is the file-viewer secrets lever on in this merged config?

    The config half of ``file_viewer_secrets_config.effective_mode`` (the env
    kill switch is a separate lever and not consulted): ``enabled`` exactly
    True (absent means True) and ``mode`` exactly the string ``"on"``.
    """
    if not isinstance(cfg, dict):
        return False
    enabled = cfg.get("enabled", True)
    return isinstance(enabled, bool) and enabled and cfg.get("mode") == "on"


def file_viewer_secrets_turns_on(current: dict, changes: dict) -> bool:
    """Would applying *changes* over *current* leave the lever on?

    Used to refuse an unsupervised dispatched caller: a change that leaves it
    on (including re-asserting ``on`` while it already is) is refused; any
    change that leaves it off is allowed.
    """
    merged = dict(current) if isinstance(current, dict) else {}
    merged.update(changes)
    return file_viewer_secrets_on(merged)


def file_viewer_secrets_visible() -> bool:
    """Is the viewer showing secrets right now? The runtime's own answer,
    ``file_viewer_secrets_config.secrets_visible``: its strict loader (off on
    an unreadable, empty or dangling layer) plus the env kill switch.

    A settings writer raises its alert only when this holds, and asks it
    rather than rebuilding the answer from its own, more lenient config read,
    so a write the runtime will not honour pages nothing. The
    dispatched-session refusal stays on the config alone.
    """
    from genesis.dashboard.file_viewer_secrets_config import secrets_visible

    return secrets_visible()


async def end_file_viewer_secrets_period_before_enable(
    actor: str, *, was_on: bool, will_be_on: bool
) -> None:
    """The settings writers' first alert step: run inside the config write
    lock, BEFORE the overlay is published.

    A write that turns the CONFIG from off to on (:func:`file_viewer_secrets_on`
    before, and of the overlay about to be written) ends the previous period
    here: a writer that saw the config off has seen that period end, so its
    old row must not absorb the new alert. Doing it before publication means a
    tick that sees the new config first opens the NEW period's row, and no
    later step of this writer can mistake that row for the old period's.
    """
    if will_be_on and not was_on:
        await resolve_file_viewer_secrets_alert(actor)


async def apply_file_viewer_secrets_transition(
    actor: str, *, was_on: bool, now_on: bool, now_effective: bool
) -> bool:
    """The settings writers' second alert step: run inside the config write
    lock, AFTER the overlay is published (the previous period was already
    ended by :func:`end_file_viewer_secrets_period_before_enable`).

    *was_on* and *now_on* are the CONFIG before and after the write
    (:func:`file_viewer_secrets_on`); *now_effective* is the runtime's own
    answer (:func:`file_viewer_secrets_visible`: strict loader plus kill
    switch). A period ends only on a config off: the runtime answer is read in
    the writer's process, whose environment can differ from the server's, so
    it never ends a period here; the tick, in the server, owns that.

    Config off -> resolve and end the period, as the tick does. Config off ->
    on -> raise if effectively on; a row the tick already opened for the new
    period absorbs it (one open row per identity), so its surfacing survives.
    Config on -> on -> nothing; the tick keeps the open row. Returns True when
    this write turned the viewer on.
    """
    if not now_on:
        await resolve_file_viewer_secrets_alert(actor)
        return False
    if was_on or not now_effective:
        return False
    await write_file_viewer_secrets_alert(actor)
    return True


#: One fixed identity for "the secrets lever is on". Every raiser (the two
#: settings writers and the awareness tick's effective-state check) writes this
#: same hash with ``skip_if_duplicate``, so while one alert is open no second
#: row is created, whoever notices first.
#: Not a hex digest on purpose: an observation written through
#: ``observation_write`` gets the sha256 of its content as its hash, so no such
#: row can share this identity, refresh it and keep the real alert from paging.
#: It holds the rows of the CURRENT on period only.
_FILE_VIEWER_SECRETS_ALERT_HASH = "alert:file-viewer-secrets-on"  # pragma: allowlist secret — an alert identity, not a value
#: Where an on period's rows move once the lever is seen off
#: (``observations.end_period``): history only, never read to decide a page.
_FILE_VIEWER_SECRETS_ALERT_ENDED_HASH = "alert:file-viewer-secrets-on:ended"  # pragma: allowlist secret — an alert identity, not a value


async def write_file_viewer_secrets_alert(actor: str, db=None) -> None:
    """Best-effort critical observation: the secrets lever is on.

    Same channel as :func:`write_gate_disable_alert`: the server's
    critical-observations job pages it to Telegram. Its own source, so a
    gate re-enable never resolves it (and vice versa). Idempotent: deduped on
    a fixed hash and a fixed origin against any OPEN alert, so the writers and
    the periodic effective-state check never stack rows, and while the lever
    stays on the tick keeps that one row open (:func:`reconcile_file_viewer_secrets_alert`):
    one page per on period, no reminders. Pass *db* to reuse a connection.
    """
    try:
        import uuid as _uuid
        from datetime import UTC as _UTC
        from datetime import datetime as _datetime

        from genesis.db.crud import observations as _observations

        async def _write(conn) -> str | None:
            return await _observations.create(
                conn,
                id=str(_uuid.uuid4()),
                source=_FILE_VIEWER_SECRETS_ALERT_SOURCE,
                type="infrastructure_alert",
                content=(
                    f"Dashboard file viewer can show and edit secrets.env (seen on via "
                    f"{actor}): every credential in it is visible to a signed-in dashboard "
                    "operator until file_viewer_secrets is set back to off."
                ),
                priority="critical",
                created_at=_datetime.now(_UTC).isoformat(),
                content_hash=_FILE_VIEWER_SECRETS_ALERT_HASH,
                skip_if_duplicate=True,
                # Explicit, so the caller's session env cannot stamp a different
                # origin: the dedup matches on origin_class, and a writer in a
                # dispatched or shared-service session plus the server tick would
                # otherwise open two alerts for one enable.
                origin_class="first_party",
            )

        if db is not None:
            written = await _write(db)
        else:
            from genesis.db.connection import get_raw_db
            from genesis.env import genesis_db_path

            async with get_raw_db(genesis_db_path()) as conn:
                written = await _write(conn)
        if written:
            logger.warning("file_viewer_secrets is ON (alert raised via %s)", actor)
    except Exception:
        logger.warning("file_viewer_secrets enable alert write failed", exc_info=True)


async def resolve_file_viewer_secrets_alert(actor: str, db=None) -> None:
    """Best-effort resolve of the secrets-lever alert once it is off again.
    Idempotent: resolving with nothing open changes nothing."""
    try:
        from datetime import UTC as _UTC
        from datetime import datetime as _datetime

        from genesis.db.crud import observations as _observations

        async def _resolve(conn) -> None:
            now = _datetime.now(_UTC).isoformat()
            notes = f"file_viewer_secrets off (seen via {actor})"
            # End the on period in ONE statement: the open row closes and the
            # period's rows move to the ended identity together, so a row
            # another writer raises meanwhile is never moved while open (#6026)
            # and the next on period starts clean and pages once.
            await _observations.end_period(
                conn,
                source=_FILE_VIEWER_SECRETS_ALERT_SOURCE,
                type="infrastructure_alert",
                content_hash=_FILE_VIEWER_SECRETS_ALERT_HASH,
                ended_hash=_FILE_VIEWER_SECRETS_ALERT_ENDED_HASH,
                resolved_at=now,
                resolution_notes=notes,
            )
            # Any other open row of this source closes as before. Never one
            # under the live identity: that is the next period's (a row with no
            # hash at all is skipped too; ``create`` always writes one).
            await _observations.resolve_by_source_and_type(
                conn,
                source=_FILE_VIEWER_SECRETS_ALERT_SOURCE,
                type="infrastructure_alert",
                resolved_at=now,
                resolution_notes=notes,
                exclude_content_hashes=[_FILE_VIEWER_SECRETS_ALERT_HASH],
            )

        if db is not None:
            await _resolve(db)
        else:
            from genesis.db.connection import get_raw_db
            from genesis.env import genesis_db_path

            async with get_raw_db(genesis_db_path()) as conn:
                await _resolve(conn)
    except Exception:
        logger.warning("file_viewer_secrets alert resolve failed", exc_info=True)


async def reconcile_file_viewer_secrets_alert(db) -> None:
    """Make the open alert match the lever's EFFECTIVE state.

    Called every awareness tick, so the alert does not depend on which path
    turned the lever on: the settings tool, the dashboard, the config editor,
    a hand edit of the YAML or a session with a shell all end up here.

    It pages ONCE per on period and never re-pages while the lever stays on,
    outages included: a setting the owner chose must not nag. The period lives
    in the rows' identity, not their notes: the current on period's rows sit
    under ``_FILE_VIEWER_SECRETS_ALERT_HASH``. On -> first restart the open
    row's TTL (``infrastructure_alert`` expires after 3 days, and an expired row
    would make the next tick open, and page, a fresh one). With no open row,
    ``resume_period`` decides: a row closed only by a TTL sweep (the server was
    down past the TTL; the boot-time sweep closed it) is reopened with its
    ``surfaced_at`` kept, so it does not page again; a row closed before it was
    ever surfaced is reopened and still pages; a row closed after it paged, by
    anyone (the owner's dismiss, a reflection dedup, a session's
    ``observation_resolve``), silences the rest of the on period (owner ruling,
    non-owner closes included). Only a new on period raises one. Off -> close
    the open row and move every row of the period to
    ``_FILE_VIEWER_SECRETS_ALERT_ENDED_HASH`` in one statement
    (``observations.end_period``), so the next on period pages once again.
    Never raises.

    The inherent limit is what gets observed: an off-then-on cycle that no tick
    and no settings writer sees (made while the runtime is down, or between two
    ticks by a route that is not a settings writer) reads as one continuous on
    period, so it neither pages again nor undoes a close.
    """
    if db is None:
        return
    # Under the settings writers' lock: the tick's read of the state and its
    # alert writes cannot interleave with a writer's (end the old period,
    # publish, raise), in this process or the MCP one. A busy lock (it timed
    # out) skips this tick; the next one decides. A lock that cannot be used
    # at all (cannot be opened, not a regular file) must not silence the one
    # alarm a hand edit of the YAML has, so the tick then runs without it.
    try:
        async with _settings_write_lock():
            await _reconcile_file_viewer_secrets_alert_locked(db)
        return
    except ConfigWriteLockError as exc:
        if isinstance(exc.__cause__, TimeoutError):
            logger.debug("file_viewer_secrets reconcile skipped: config lock busy", exc_info=True)
            return
        logger.warning(
            "file_viewer_secrets reconcile: config lock unusable, reconciling without it",
            exc_info=True,
        )
    await _reconcile_file_viewer_secrets_alert_locked(db)


async def _reconcile_file_viewer_secrets_alert_locked(db) -> None:
    """:func:`reconcile_file_viewer_secrets_alert`'s body, run under the lock."""
    try:
        from genesis.dashboard.file_viewer_secrets_config import secrets_visible

        on = secrets_visible()
    except Exception:
        logger.debug("file_viewer_secrets state unreadable this tick", exc_info=True)
        return
    if on:
        try:
            from genesis.db.crud import observations as _observations

            refreshed = await _observations.refresh_open_expiry(
                db,
                source=_FILE_VIEWER_SECRETS_ALERT_SOURCE,
                type="infrastructure_alert",
                content_hash=_FILE_VIEWER_SECRETS_ALERT_HASH,
            )
        except Exception:
            logger.debug("file_viewer_secrets alert refresh failed", exc_info=True)
            refreshed = 0
        if not refreshed:
            # No open row. A row still under the live identity is this on
            # period's: resume_period reopens it when a TTL sweep closed it
            # (an outage longer than the TTL; no new page) or when it closed
            # before it paged (still pages), and keeps quiet when it closed
            # after it paged. Only a new on period raises.
            try:
                from genesis.db.crud import observations as _observations

                resumed = await _observations.resume_period(
                    db,
                    source=_FILE_VIEWER_SECRETS_ALERT_SOURCE,
                    type="infrastructure_alert",
                    content_hash=_FILE_VIEWER_SECRETS_ALERT_HASH,
                )
            except Exception:
                logger.debug("file_viewer_secrets alert resume failed", exc_info=True)
                resumed = False
            if not resumed:
                await write_file_viewer_secrets_alert("its effective state", db=db)
    else:
        await resolve_file_viewer_secrets_alert("its effective state", db=db)


async def write_gate_disable_alert(actor: str) -> None:
    """Best-effort critical observation for a confirmed gate disable."""
    try:
        import uuid as _uuid
        from datetime import UTC as _UTC
        from datetime import datetime as _datetime

        from genesis.db.connection import get_raw_db
        from genesis.db.crud import observations as _observations
        from genesis.env import genesis_db_path

        async with get_raw_db(genesis_db_path()) as db:
            await _observations.create(
                db,
                id=str(_uuid.uuid4()),
                source=_GATE_DISABLE_ALERT_SOURCE,
                type=_GATE_DISABLE_ALERT_TYPE,
                content=_gate_off_alert_text(f"{actor} (confirmed)"),
                priority="critical",
                created_at=_datetime.now(_UTC).isoformat(),
                content_hash=_GATE_DISABLE_ALERT_HASH,
                skip_if_duplicate=True,
                origin_class=_GATE_DISABLE_ALERT_ORIGIN,
            )
    except Exception:
        logger.warning(
            "Gate-disable critical observation write failed",
            exc_info=True,
        )


async def resolve_gate_disable_alert(actor: str) -> None:
    """Best-effort resolve of the gate-disabled alert when the gate returns."""
    try:
        from datetime import UTC as _UTC
        from datetime import datetime as _datetime

        from genesis.db.connection import get_raw_db
        from genesis.db.crud import observations as _observations
        from genesis.env import genesis_db_path

        async with get_raw_db(genesis_db_path()) as db:
            now = _datetime.now(_UTC).isoformat()
            notes = f"gate re-enabled via {actor}"
            # End the off period in ONE statement: the open row closes and the
            # period's rows move to the ended identity together, so a row the
            # tick or another writer raises meanwhile is never moved while open
            # (#6026) and the next off period starts clean and pages once.
            await _observations.end_period(
                db,
                source=_GATE_DISABLE_ALERT_SOURCE,
                type=_GATE_DISABLE_ALERT_TYPE,
                content_hash=_GATE_DISABLE_ALERT_HASH,
                ended_hash=_GATE_DISABLE_ALERT_ENDED_HASH,
                resolved_at=now,
                resolution_notes=notes,
            )
            # Any other open row of this source (a legacy-identity one the tick
            # has not moved yet) closes as before. Never one under the live
            # identity: that is the next period's (a row with no hash at all is
            # skipped too; ``create`` always writes one).
            await _observations.resolve_by_source_and_type(
                db,
                source=_GATE_DISABLE_ALERT_SOURCE,
                type=_GATE_DISABLE_ALERT_TYPE,
                resolved_at=now,
                resolution_notes=notes,
                exclude_content_hashes=[_GATE_DISABLE_ALERT_HASH],
            )
    except Exception:
        logger.warning("Gate-disable alert resolve failed", exc_info=True)


#: One fixed identity for "the approval gate is off". The settings tool's
#: confirmed-disable writer above and the awareness tick's effective-state
#: check below write this same source + hash with ``skip_if_duplicate``, so
#: while one alert is open no second row is created, whoever notices first.
_GATE_DISABLE_ALERT_SOURCE = "settings_guard"
_GATE_DISABLE_ALERT_TYPE = "infrastructure_alert"
#: Not a hex digest on purpose: an observation written through
#: ``observation_write`` gets the sha256 of its content as its hash, so no such
#: row can share this identity, refresh it and keep the real alert from paging.
#: It holds the rows of the CURRENT off period only.
_GATE_DISABLE_ALERT_HASH = "alert:approval-gate-off"
#: Where an off period's rows move once the gate is seen on
#: (``observations.end_period``): history only, never read to decide a page.
_GATE_DISABLE_ALERT_ENDED_HASH = "alert:approval-gate-off:ended"
#: The identity rows written before this change carry. Each tick moves the
#: OPEN critical ones to the current identity (``observations.rekey``), keeping
#: their state, so an upgrade neither doubles nor re-pages an open alert; a
#: forged critical row would page by itself, so moving only critical rows
#: silences nothing. A closed legacy row stays where it is: it may belong to an
#: off period that ended long ago, and under the current identity it would read
#: as this period's closed row and silence it.
_GATE_DISABLE_ALERT_LEGACY_HASH = hashlib.sha256(b"approval_gate_disabled_alert").hexdigest()
#: A system alert, whoever triggers it. Explicit because ``observations.create``
#: otherwise derives the origin from the calling session's env first, and its
#: dedupe matches on origin: an owner-session MCP writer (``owner``) and the
#: server tick (``first_party``) would each open a row and page twice.
_GATE_DISABLE_ALERT_ORIGIN = "first_party"

#: The critical-observations job sends only the first 200 characters of an
#: alert to Telegram, so the remediation comes first and the whole text is
#: kept within this budget.
_GATE_ALERT_MAX_CHARS = 200
_GATE_ALERT_PREFIX = (
    "Approval gate OFF: autonomous CC sessions run with no per-run approval. "
    "Fix: Settings → autonomous_cli_policy, manual_approval_required: true. Via "
)


def _gate_off_alert_text(via: str) -> str:
    """The gate-off alert text: remediation first, then where it came from,
    the whole kept within ``_GATE_ALERT_MAX_CHARS`` (``via`` is shortened)."""
    room = _GATE_ALERT_MAX_CHARS - len(_GATE_ALERT_PREFIX) - 1  # trailing "."
    via = via or "unknown"
    if len(via) > room:
        via = via[: room - 1] + "…"
    return f"{_GATE_ALERT_PREFIX}{via}."


def _gate_off_source_hint(policy_source: str) -> str:
    """Name where an effectively-off gate comes from, for the alert text.

    ``AutonomousCliPolicy.source`` is ``env_defaults`` when no readable policy
    file was used (the env var decides), or ``config:<file>`` when the YAML and
    its ``.local.yaml`` overlay were merged. The merge does not record which of
    the two set the key, so both are named.
    """
    if policy_source == "env_defaults":
        return "env GENESIS_AUTONOMOUS_CLI_APPROVAL_ENABLED"
    if policy_source.startswith("config:"):
        name = policy_source.split(":", 1)[1]
        return f"{name} or its .local.yaml"
    return policy_source or "unknown"


async def reconcile_gate_disable_alert(db, *, policy_loader=None) -> None:
    """Make the open gate-off alert match the gate's EFFECTIVE state.

    Called every awareness tick, so the alert does not depend on which route
    turned the gate off: a direct edit of the YAML or its overlay, the env
    var, a settings writer, or a route added later all end up here. It is the
    backstop behind the per-route confirmations, not a replacement for them.
    Off -> one critical observation (deduped on a fixed hash and a fixed
    ``first_party`` origin against the open one); on -> resolve it. A loader
    that RAISES changes nothing (the gate's readers default it to on, so
    raising here would be a false alert) and is logged. A policy file that is
    malformed is not that case: the loader logs it and returns its env
    defaults, which is exactly what the gate enforces (``approval_gate.py``
    reads the same loader), so the alert follows those defaults. Never raises.

    It pages ONCE per off period, with no reminders while the gate stays off
    (owner ruling). The period lives in the rows' identity, not their notes:
    the current off period's rows sit under ``_GATE_DISABLE_ALERT_HASH``.
    ``infrastructure_alert`` rows carry a 3-day TTL, so every tick that finds
    the gate still off restarts the open row's TTL (``refresh_open_expiry``)
    instead of letting the daily expiry sweep close it and a fresh, unsurfaced
    row page again. With no row open, ``resume_period`` decides: a row the TTL
    closed anyway (the boot-time migration sweep after an outage longer than
    the TTL) is reopened without paging again; a row closed before it was ever
    surfaced is reopened and still pages; a row closed after it paged, by
    anyone (the owner's dismiss, a reflection dedup, a session's
    ``observation_resolve``), silences the rest of the off period (owner
    ruling, non-owner closes included). Seeing the gate on (here or in
    :func:`resolve_gate_disable_alert`) closes the open row and moves every
    row of the period to ``_GATE_DISABLE_ALERT_ENDED_HASH`` in one statement
    (``observations.end_period``); the next off period opens, and pages, one
    new row.

    The period end and the reopen are each one conditional statement because
    the settings tool writes this alert from another process. What that does
    NOT cover: a tick that read "off" just before a re-enable still opens its
    row, which the next tick closes (and the pager may send first); a
    confirmed disable that a gate-on tick closes with the period pages one
    tick late, or twice if the pager sent it before the tick closed it.

    A dashboard Settings disable still sends its own direct Telegram notice,
    so the owner gets that notice plus this alert.

    The inherent limit is what gets observed: an on-then-off cycle that no
    tick and no settings writer sees (made entirely while the runtime is down,
    or between two ticks by a route that is not a settings writer) reads as
    one continuous off period, so it neither pages again nor undoes a close.
    """
    if db is None:
        return
    try:
        if policy_loader is None:
            from genesis.autonomy.cli_policy import load_autonomous_cli_policy

            policy_loader = load_autonomous_cli_policy
        policy = policy_loader()
        gate_on = bool(policy.manual_approval_required)
        policy_source = str(getattr(policy, "source", "") or "")
    except Exception:
        logger.warning(
            "Approval-gate state unreadable this tick; treating the gate as on "
            "(no alert raised or resolved)",
            exc_info=True,
        )
        return
    try:
        import uuid as _uuid
        from datetime import UTC as _UTC
        from datetime import datetime as _datetime

        from genesis.db.crud import observations as _observations

        await _observations.rekey(
            db,
            source=_GATE_DISABLE_ALERT_SOURCE,
            type=_GATE_DISABLE_ALERT_TYPE,
            from_hash=_GATE_DISABLE_ALERT_LEGACY_HASH,
            to_hash=_GATE_DISABLE_ALERT_HASH,
            priority="critical",
            open_only=True,
        )
        now = _datetime.now(_UTC).isoformat()
        if gate_on:
            # End the off period in ONE statement, as resolve_gate_disable_alert
            # does: a confirmed disable from the settings tool can land at any
            # moment, and its row must never be moved while open (#6026).
            await _observations.end_period(
                db,
                source=_GATE_DISABLE_ALERT_SOURCE,
                type=_GATE_DISABLE_ALERT_TYPE,
                content_hash=_GATE_DISABLE_ALERT_HASH,
                ended_hash=_GATE_DISABLE_ALERT_ENDED_HASH,
                resolved_at=now,
                resolution_notes="gate re-enabled (seen via its effective state)",
            )
            return
        # Page ONCE per off period (owner ruling): while a row is open, each
        # tick re-confirms it and restarts its TTL, so the daily expiry sweep
        # never closes it and no fresh, unsurfaced row is opened to page again.
        # Matched on source + type + hash, any origin, so a row an older
        # writer opened under another origin is kept rather than doubled.
        if await _observations.refresh_open_expiry(
            db,
            source=_GATE_DISABLE_ALERT_SOURCE,
            type=_GATE_DISABLE_ALERT_TYPE,
            content_hash=_GATE_DISABLE_ALERT_HASH,
        ):
            return
        # Nothing open. A row still under the live identity is this off
        # period's: resume_period reopens it when the TTL closed it (no new
        # page) or when it closed before it paged (still pages), and keeps
        # quiet when it closed after it paged. Only a new off period opens,
        # and pages, one new row.
        if await _observations.resume_period(
            db,
            source=_GATE_DISABLE_ALERT_SOURCE,
            type=_GATE_DISABLE_ALERT_TYPE,
            content_hash=_GATE_DISABLE_ALERT_HASH,
        ):
            return
        written = await _observations.create(
            db,
            id=str(_uuid.uuid4()),
            source=_GATE_DISABLE_ALERT_SOURCE,
            type=_GATE_DISABLE_ALERT_TYPE,
            content=_gate_off_alert_text(_gate_off_source_hint(policy_source)),
            priority="critical",
            created_at=now,
            content_hash=_GATE_DISABLE_ALERT_HASH,
            skip_if_duplicate=True,
            origin_class=_GATE_DISABLE_ALERT_ORIGIN,
        )
        if written:
            logger.warning(
                "Approval gate effectively OFF (source=%s); critical alert raised",
                policy_source or "unknown",
            )
    except Exception:
        logger.warning("Approval-gate effective-state alert failed", exc_info=True)


# ── MCP tool wrappers ──────────────────────────────────────────────────


@mcp.tool()
async def settings_list() -> list[dict]:
    """List all configurable settings domains.

    Returns each domain's name, description, whether it is read-only,
    whether changes require a restart, and whether it has a dedicated
    MCP tool. Use this to discover what can be configured.
    """
    return await _impl_settings_list()


@mcp.tool()
async def settings_get(domain: str) -> dict:
    """Read the current configuration for a settings domain.

    Returns the full config as a structured dict. Use settings_list()
    first to see available domains. For outreach settings, prefer the
    outreach_preferences tool which has richer semantics.
    """
    return await _impl_settings_get(domain)


@mcp.tool()
async def settings_update(
    domain: str,
    changes: dict,
    dry_run: bool = False,
    confirm_disable_approval_gate: bool = False,
) -> dict:
    """Update configuration for a settings domain.

    Provide a dict of changes to merge (partial update — only specified
    keys change, existing keys are preserved). Set dry_run=True to
    validate without saving. Read-only domains are rejected.

    Disabling autonomous_cli_policy.manual_approval_required (the mandatory
    approval gate) additionally requires confirm_disable_approval_gate=True —
    the change is then provenance-stamped and loudly warned in the result.

    Example: settings_update("tts", {"elevenlabs": {"stability": 0.9}})
    """
    return await _impl_settings_update(
        domain,
        changes,
        dry_run=dry_run,
        confirm_disable_approval_gate=confirm_disable_approval_gate,
    )
