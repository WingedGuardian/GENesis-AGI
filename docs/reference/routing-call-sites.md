# Routing Call Sites — Reference

Authoritative reference for the call sites Genesis routes through (the
`call_sites` map in `config/model_routing.yaml`). Each call site has a
chain of providers, cost policy, dispatch mode, and a metadata entry in
`src/genesis/observability/_call_site_meta.py` that drives the neural
monitor.

Source of truth is the live code:

- **Routing chains**: `config/model_routing.yaml`
- **Metadata + see_also cross-references**: `src/genesis/observability/_call_site_meta.py`
- **Dashboard rendering**: `src/genesis/dashboard/templates/neural_monitor.html`
- **`last_run` records**: `call_site_last_run` table

This doc summarises that state for humans and tracks deliberate
cleanups. When the doc and the code disagree, the code wins — file an
issue or open a PR.

## Summary

| Category | Count | Status |
|----------|-------|--------|
| Wired (actively executing) | 20 | Green |
| Partially wired (conditions not yet triggered) | 5 | Green (standby) |
| Groundwork / disabled | 16 | Gray (idle) |
| Non-routing (CC core) | 3 | Separate status |
| **Total** | **44** | |

## Wired (19) — Actively Executing

These call sites have `last_run` records and are confirmed invoked in the
runtime path.

| Site | What It Does | Trigger |
|------|-------------|---------|
| `11_user_model_synthesis` | LLM narrative synthesis of user model → USER_KNOWLEDGE.md | Every 48h |
| `13_morning_report` | Daily morning report via ContentDrafter | Daily |
| `3_micro_reflection` | Fast pattern check on signals | Every awareness tick |
| `4_light_reflection` | Flagged signal assessment (dual: API + CC/Haiku) | Elevated urgency |
| `5_deep_reflection` | Journal-quality analysis (CC/Sonnet) | Weekly + high urgency |
| `6_strategic_reflection` | Strategic planning (CC/Opus) | 4-8/month |
| `9_fact_extraction` | Structured facts from unstructured input | Per ingestion |
| `12_surplus_brainstorm` | Creative exploration during idle time | Opportunistic |
| `14_weekly_self_assessment` | Self-evaluation (CC/Sonnet) | Weekly |
| `16_quality_calibration` | Output quality audit (CC/Sonnet) | Weekly |
| `21_embeddings` | 1024-dim vectors for Qdrant | On memory write |
| `23_outreach_review` | Outreach message cross-vendor review | Per outreach |
| `29_retrospective_triage` | Re-evaluate past triage after outcome | Per outcome |
| `30_triage_calibration` | Update triage rules (supersedes 15) | Weekly |
| `31_outcome_classification` | Classify task outcomes for learning | Per outcome |
| `32_delta_assessment` | Cognitive state snapshot deltas | Daily |
| `35_content_draft` | Draft content for platforms | On demand |
| `36_code_auditor` | Surplus codebase review | Idle time |
| `cc_update_analysis` | Analyze CC version changes | On CC update |
| `outreach_email_triage` | Weekly email batch filter | Per email batch |
| `correction_classify` | Judge the owner's typed turns for corrections and draft scoped learned rules | Per extraction cycle with new owner turns |

## Partially Wired (5) — Code Exists, Not Yet Triggered

These have runtime code paths but the triggering conditions haven't occurred
yet (e.g., CC rate limit, executor activation).

| Site | What It Does | Why Not Triggered |
|------|-------------|-------------------|
| `27_pre_execution_assessment` | Pre-task sanity check | Executor decomposer not yet active |
| `33_skill_refiner` | Skill improvement proposals | Learning pipeline partial |
| `38_procedure_extraction` | Extract reusable procedures | Learning pipeline partial |
| `contingency_foreground` | API foreground when CC rate-limited | CC hasn't hit rate limit |
| `contingency_micro` | API Micro reflection when CC rate-limited | CC hasn't hit rate limit |

## Groundwork / Disabled (15)

Config exists in `model_routing.yaml` but no code invokes these call sites.
Shown as gray "Disabled" in the neural monitor.

### Superseded (2)

| Site | Superseded By | Status |
|------|--------------|--------|
| `2_triage` | Awareness loop's `classify_depth()` (deterministic threshold math, no LLM) | **REMOVED FROM YAML 2026-05-10** |
| `15_triage_calibration` | `30_triage_calibration` | Ghost ID — was never in `_call_site_meta.py` or current YAML; meta description reference cleaned 2026-05-10 |

### Routing Bypass (0)

`8_memory_consolidation` was previously listed here. It was renamed to
`8_ego_compaction` (2026-04-11), then **REMOVED FROM YAML 2026-07-13**: PR #26
("Phase A — ephemeral sessions") replaced `CompactionEngine`'s LLM compaction
with deterministic DB persistence + context assembly, so it no longer routes at
all (its `call_site_id`/`router` args are accepted-and-ignored legacy params).
It was ego-internal rolling-summary compaction — NOT Genesis-wide memory
consolidation (dream cycle), which remains unbuilt.

### Never Wired — Ego/Executor (3)

| Site | Intended Purpose | Recommendation |
|------|-----------------|----------------|
| `7_ego_cycle` | Ego cycle CLI reasoning | **REMOVED FROM YAML 2026-07-13** — legacy single ego cycle; #26 split it into `7_user_ego_cycle` + `7_genesis_ego_cycle` (both live, CC-dispatched). Meta retained as historical (`DEPRECATED_REMOVED`). |
| `7_task_retrospective` | Task outcome root-cause analysis | **REMOVED FROM YAML 2026-05-10** — duplicate; executor went live with `43_task_retrospective` (`autonomy/executor/trace.py:24`). Meta entry retained as historical. |
| `autonomous_executor_reasoning` | Executor non-tooling reasoning | **Keep** — wire when executor goes live |

### Never Wired — Planned Features (7)

| Site | Intended Purpose | Recommendation |
|------|-----------------|----------------|
| `10_cognitive_state` | LLM regeneration of cognitive state narrative | **Keep for V4** — note: cognitive state is *actively* maintained today via direct DB writes (`awareness/loop.py`, `cc/reflection_bridge*.py`); this YAML entry reserves the chain for the future LLM-summary feature, not the live mechanism |
| `17_executor_review` | Executor cross-vendor review (Gate 2, paid) | **Active** — distinct from `23_outreach_review` (outreach pre-send, free) |
| `18_meta_prompting` | Pre-reflection prompt engineering | **Keep** for V4 adaptive prompting |
| `22_tagging` | Entity extraction / metadata tagging | **Keep** for V4 knowledge graph |
| `28_observation_sweep` | Environment change scanning | **Functionally replaced by awareness loop** signal collection (`awareness/loop.py:perform_tick`). Kept in YAML with comment; can remove on next sweep. |
| `34_research_synthesis` | Multi-source research synthesis | **Keep** for V4 autonomous research |
| `37_infrastructure_monitor` | Surplus infrastructure monitoring | **TEMPORARILY DISABLED** (commit ff2198c, 2026-05-03). Sentinel infra (`src/genesis/sentinel/monitor.py`) intact. Disabled because free-model output quality was too low for surplus dispatch. Rework pending: needs higher-tier providers + tighter prompts. |

### Never Wired — Routing Duplicates (1)

| Site | What Routes Instead | Recommendation |
|------|--------------------|----------------|
| `20_adversarial_counterargument` | Function defined but never called | **Keep** for V4 decision quality |

### Mode-Gated — /resume Done-Marker (3)

The classifier in `cc/resume_marker/judges.py` makes these calls, from the
morning sweep (`cc/resume_marker/sweep.py`, 06:00 local), which runs only when
`config/resume_marker.yaml` mode is `dry` or `live` (default `off`). They follow
the `repo_pulse` / `ambient_arbiter` shape: headless Claude Code (`dispatch:
cli`, empty chain, never routed, so routing degradation does not apply), no API
fallback, and a failed call only means the session is not marked this run.
Session excerpts go only to Anthropic, via headless Claude Code. The sweep
records each stage's run for the neural monitor.

| Site | Model (CC alias) | What It Does |
|------|------------------|-------------|
| `resume_done_judge_a` | `sonnet` | DONE / NOT_DONE / ABSTAIN on an idle interactive session (prompt `RESUME_JUDGE_A.md`) |
| `resume_done_judge_b` | `sonnet` | Same session, framed "who is it waiting on?" (prompt `RESUME_JUDGE_B.md`) |
| `resume_done_auditor` | `opus` | Refute-by-default check, run only when both judges say DONE/high; only CONFIRM marks (prompt `RESUME_AUDITOR.md`) |

## Not Duplicates (Confirmed Distinct)

| Pair | Distinction |
|------|------------|
| `17_executor_review` vs `23_outreach_review` | 17 = autonomy executor (cross-vendor, paid). 23 = outreach message review (free). Different domains. |
| `29_retrospective_triage` vs `30_triage_calibration` | 29 = re-evaluate past decisions (learning). 30 = update calibration rules. Both active. |

## Cleanup History

This section tracks deliberate cleanups so future contributors don't
re-investigate the same ground. For the rationale behind each item,
see the linked commit / PR.

| Date | Action | Status |
|------|--------|--------|
| 2026-04-11 | Renamed `8_memory_consolidation` → `8_ego_compaction`; verified as a real LLM call site via EgoCompactor. | ✅ Done |
| 2026-05-10 | Removed `2_triage` from YAML + `routing/degradation.py:_L3_KEEP` (superseded by `classify_depth()`). | ✅ Done |
| 2026-05-10 | Removed `7_task_retrospective` from YAML (duplicate; live one is `43_task_retrospective`). | ✅ Done |
| 2026-05-10 | `15_triage_calibration` ghost reference cleaned from `30_triage_calibration` meta description. | ✅ Done |
| 2026-05-10 | `37_infrastructure_monitor` temp-disabled pending rework (commit `ff2198c`). | ✅ Done |
| 2026-05-10 | `28_observation_sweep` confirmed functionally replaced by awareness loop; kept in YAML with clarifying comment. | ✅ Done |
| 2026-05-10 | Confusable IDs renamed: `17_fresh_eyes_review` → `17_executor_review`, `23_fresh_eyes_review` → `23_outreach_review`, `email_triage` → `outreach_email_triage` (Tier 3 rename pass, PR #311). | ✅ Done |
| 2026-05-10 | Confirmed `19_outreach_draft` and `contingency_deep_reflection` already absent from YAML / code (silent removal in earlier public-release squash). Stale "Cleanup Recommendations" rows referencing them dropped from this doc. | ✅ Done |
| 2026-07-13 | Removed orphaned legacy ego sites `7_ego_cycle` + `8_ego_compaction` from YAML, `ESSENTIAL_CLOUD_SITES`, and `_TMP_HIGH_SKIP`; marked both `DEPRECATED_REMOVED` in `_call_site_meta.py`; snapshot builder now skips `DEPRECATED_REMOVED` sites even with a stale `last_run` row. Ego group refreshed to the live `7_user`/`7_genesis_ego_cycle` + `40_ego_focus_selection`; dead `2_triage`/`bookmark_enrichment` tiles dropped. | ✅ Done |

## Changelog

### 2026-12-07 — Learned-rules capture call site

Added `correction_classify` (66 → 67 call sites): one batched call per memory
extraction cycle judges the owner's typed turns in foreground Claude Code
sessions for corrections; `learning/corrections.py` checks each result in code
before storing a learned rule. Workhorse chain led by `glm`, background retry
profile; grouped under Awareness on the neural monitor.

### 2026-12-02 — /resume done-marker sweep wired

The morning sweep now calls the three done-marker sites; they are no longer
`wired: False`. They make calls only while the sweep's mode is `dry` or `live`.

### 2026-12-02 — /resume done-marker call sites

Added `resume_done_judge_a`, `resume_done_judge_b` (Sonnet) and
`resume_done_auditor` (Opus) for the done-marker classifier (63 → 66 call
sites). They run as headless Claude Code, so session excerpts go only to
Anthropic. They are grouped under Evaluation on the
neural monitor and stay `wired: False` until the sweep that calls the
classifier lands.

### 2026-07-13 — Removed orphaned legacy ego call sites

`7_ego_cycle` and `8_ego_compaction` were leftover `model_routing.yaml` entries
from before PR #26 ("Phase A — ephemeral sessions"), which split the ego into
`7_user_ego_cycle` (CEO/Opus) + `7_genesis_ego_cycle` (COO/Sonnet) and made
compaction deterministic (no LLM). The backend snapshot kept emitting the two
orphans as phantom "healthy but never active" tiles. This removes them at the
root: dropped from YAML (56 → 54 call sites), from `ESSENTIAL_CLOUD_SITES` (a dead
chain whose "uncovered" state could trigger a false ESSENTIAL degradation), and
from `_TMP_HIGH_SKIP`; `_DEFAULT_CALL_SITE` repointed to a live id; and the
snapshot builder now excludes `DEPRECATED_REMOVED` sites even when a stale
historical `last_run` row exists (`7_ego_cycle` last ran ~2026-04). The neural
monitor Ego group now lists the three live ego ids, and the dead `2_triage` /
`bookmark_enrichment` tiles were dropped — closing the (b) grouping gap the
2026-07-12 entry flagged below.

### 2026-07-12 — Neural monitor "Other" group for ungrouped call sites

The battleship grid (`neural_monitor.html` `SUBSYSTEM_GROUPS`) renders only call
sites assigned to a subsystem group. Sites the backend snapshot emits but that
aren't in any group — e.g. `40_ego_focus_selection`, `43_task_retrospective`,
`44_task_premortem`, `45_intelligence_intake`, `46_infra_annotation`, `judge`,
`crag_grade`, `attention_salience`, the `dream_cycle_*` sites, `voice_conversation`
— rendered nowhere and were invisible. A new "Other" enrichment card, computed at
render time from `Object.keys(callSites)` minus the grouped ids, surfaces them
(clickable, opens the detail panel) and self-maintains as new sites are added.

Two related grouping gaps are tracked separately, not fixed here: (a) `2_triage`
and `bookmark_enrichment` remain in `SUBSYSTEM_GROUPS` but are no longer emitted by
the snapshot, so they render as permanently-idle dead tiles; (b) the `ego` group
still lists the legacy `7_ego_cycle` (last run ~79d ago) alongside `8_ego_compaction`,
while the current ego call sites (`7_genesis_ego_cycle`, `7_user_ego_cycle`,
`40_ego_focus_selection` — all active) are emitted and now surface under "Other"
rather than the Ego group; the group's site list should be refreshed to the current
ids. (Verified against the live `/api/genesis/health` snapshot, which emits from
`call_site_last_run` + `_CALL_SITE_META`, not just `config/model_routing.yaml`.)

### 2026-05-10 — Confusable call-site ID rename (PR #311, Tier 3)

Three IDs whose descriptors collided were renamed to lead with the domain:

- `17_fresh_eyes_review` → `17_executor_review` (executor Gate 2, PAID).
- `23_fresh_eyes_review` → `23_outreach_review` (outreach pre-send check, FREE).
- `email_triage` → `outreach_email_triage` (disambiguates the triage namespace).

Migration `0015_rename_confusable_call_sites` renames existing rows in `call_site_last_run` and `deferred_work_queue` at server start. `cost_events.metadata` historical entries are intentionally untouched (audit log fidelity). The old IDs survive only as `Renamed from …` annotations in `_call_site_meta.py`. Historical planning docs formerly under `docs/plans/2026-03-*` (removed in #499) referenced the old names by design (snapshots in time).

### 2026-08-31 — Probe healing no longer erases a permanent outage

A provider whose account lost entitlement to a model (403 `tier_not_allowed`)
stayed *listed* by `GET /v1/models`. `ProviderHealthChecker._sync_to_breakers`
heals on `model_available is True`, so three probe sweeps closed the breaker,
fired `on_recovery`, and `ProviderEscalation.record_recovery` resolved the
`provider_failure` observation and cleared its `first_trip_at` — the only
per-provider "failing since" timestamp in the system. The next real call failed
again and the cycle repeated, so a multi-day outage was recorded as a series of
short incidents that each recovered, and no surface could report a duration.
Measured on a live install: 32 calls, 32 failures, zero successes over 23h (a
sibling provider on the same key and code path succeeded 351/352 in the same
window), with EIGHT separate `provider_failure` observations opened and
auto-resolved between 2026-08-27 and 2026-08-31 — re-measured 2026-09-01, when
all eight read `resolved=1` while the provider was still returning
`tier_not_allowed` on every call. The false heals were roughly 9-12h apart, not per probe
cycle — between them the breaker's backoff escalated normally (consecutive trips
5/5/10/20/35/65/128 minutes apart, matching `120 * 2^(trip-1)`).

The fix is **evidence symmetry**: a probe may only undo what a probe did.
`probe_suspect()` moves CLOSED to HALF_OPEN on a failed or rate-limited probe,
and a clean probe may clear exactly that. A breaker opened by a real call
failure carries `_opened_by_call`, and only a real `record_success()` closes it.

No category allowlist is involved, which is the point — five successive review
rounds each added a qualifier to a category-based predicate before it was clear
that the predicate was asking the wrong question. The rule now names the thing
it actually depends on.

`record_probe_success` also no longer fires `on_recovery`. That hook resolves
the `provider_failure` observation and clears `first_trip_at`; reaching a probe
heal means the breaker was probe-suspected, which never trips and so never
escalates, so there is nothing to resolve. Removing the call rather than
guarding it means a later loosening cannot silently restore the clock-erase.

**This does not hold a provider out of rotation.** An OPEN breaker
auto-transitions to HALF_OPEN when its backoff window expires, and HALF_OPEN is
`is_available()` — so the next real call routed to that provider IS the retry,
and a success closes it. What the probe no longer does is declare recovery
before that call happens. The visible cost is that a provider nobody is calling
shows as *unverified* rather than green until it is next used, which is what the
dashboard now says.

Supersedes PR #705 (2026-06-19), which added probe healing so "a low/no-traffic
fallback can heal instead of being stuck in HALF_OPEN forever" — a concern about
the rendered state, not routing.
This does not strand a provider: `HALF_OPEN` is still `is_available()`, so real
traffic is attempted and a real `record_success()` closes the breaker as before —
recovery now requires evidence of a working *call* rather than a listing.

It does change the retry schedule, which is the deliberate cost. The heal branch
also reset `_trip_count`, so refusing it leaves the backoff climbing: a dead
provider's open window now settles at the cap (30 min, or 4 h when the failure is
classified `QUOTA_EXHAUSTED`) instead of dropping back to the 120 s base every
9-12 h. That is the intent for a genuinely dead provider, but it means a provider
whose *quota* resets may not be retried for up to 4 h. Reading the provider's own
retry hint (`Retry-After`, or the interval named in a 429 body) is the exact fix
and is tracked separately — until then the cap is the bound.

Related, same incident: alert messages now carry `(ongoing for Xd Yh)` from
`alert_events.created_at` (90-day retention, previously unread), and four
frontend comparisons against an uppercase `'OPEN'` were fixed — the routing API
emits `cb.state.value` from a lowercase `StrEnum`, so the dashboard was
structurally unable to render a tripped breaker.

**Two follow-on defects in the new field, both of the same shape**, found in
review after the redesign landed. Neither was in the heal guard — the guard was
correct — but both were something that changed breaker state without keeping
`_opened_by_call` in step, i.e. the field was a CONVENTION that every mutation
site had to remember:

- **The persisted schema had no migration.** A state file written before the
  field existed carries no key, and `.get()` read that absence as "a probe
  opened it" — the one origin a saved-OPEN row cannot have, since
  `probe_suspect()` only ever produced HALF_OPEN, and at the time the migration
  default was designed a non-OPEN save restored as CLOSED. (The restore has
  since been widened: HALF_OPEN now also restores, carrying its origin — but a
  KEYLESS half_open row still defaults to probe-origin, because that state is
  reachable both ways and assuming "call" would strand a provider that never
  failed a real call.) Measured against a live install mid-outage: the affected provider was
  persisted OPEN with no key, so the first post-deploy probe could have healed
  it once more and the fix would have failed on the very incident that motivated
  it. A saved-OPEN row with no recorded origin now defaults to call-opened. An
  explicit value in a new-format file is preserved.
- **The dashboard toggle assigned breaker fields directly**, so it left the flag
  wrong in both directions: disabling a provider left it probe-clearable (a
  health check could undo an operator's decision), and re-enabling one left a
  stale "real calls failed here" mark that refused probe healing until real
  traffic or a restart.

The fix for the second is a chokepoint rather than two patches:
`CircuitBreaker.force_open()` / `force_close()` set the state and its origin
together, `providers.py` calls those, and a guard test fails any module outside
`circuit_breaker.py` that changes breaker private state. That is what stops the
next persisted field repeating this.

Be precise about what the guard is worth, because two successive audits found
defects in it rather than in the rule. It parses the source (`ast`) rather than
matching text, and the rule it enforces is *assigning a guarded private
attribute on some other object* — so it catches `breakers.get(name)._state = …`,
`cb._trip_count += 1` and `setattr(cb, "_state", …)` whatever the receiver is
called, while a class assigning its own `self._state` (several unrelated state
machines here do) is correctly ignored. Comments, docstrings and keyword
arguments cannot trigger it, because none of them is an assignment.

The regex versions failed twice in different directions — first blind to
`breakers.get(name)._state`, then, once keyed on the attribute, over-matching
every unrelated `self._state` in the tree and needing a file filter that turned
out to exclude `dashboard/routes/routing.py`, the module most likely to hold the
next offender. Parsing removes the need for that filter.

It scans `src/genesis` and `scripts/`, and pins the files that actually hold
breaker objects so a refactor cannot quietly drop one out of scope. What it
still cannot see: `__dict__` writes, `object.__setattr__`, and dynamically built
attribute names. The measured present population is zero external assigners.

The premise of the migration was measured the same way: across all 18 historical
versions of `probe_suspect` in this repository, ZERO reference `ProviderState.OPEN`,
and no version of `load_state` BEFORE this branch had ever restored a saved
non-OPEN state (it now restores HALF_OPEN too — that widening postdates the
measurement, and every file the widened code can read was written by a version
that already had the key, so the keyless-OPEN reasoning is unaffected). A
persisted OPEN with no recorded origin really does have only two possible causes,
both of which must refuse a probe heal.

### 2026-05-10 — Silent-drop fix for keyless call sites (PR #308)

Partial API-key configuration is now treated as a first-class normal state, not a load-time filter condition. Previously, the config loader auto-disabled any provider whose API key env var was unset/empty AND filtered those providers out of every chain. Sites whose entire chain was keyless were dropped from `cfg.call_sites` entirely — invisible everywhere downstream (neural monitor, routing API, health snapshot). On a partially-configured install (the normal install state), this masked which sites were unreachable and what env vars would unblock them.

New behaviour: keyless providers stay registered in `cfg.providers` with `has_api_key=False`. The router skips them in chain walk the same way it skips a tripped breaker — no LiteLLM call, no failure record, no CB trip. The snapshot surfaces `has_api_key=False` + `missing_env_var` on each chain entry; when every entry in a chain is keyless, the site cascades to `status="disabled"` with `status_reason="NO_API_KEYS"`, rendered as a red badge in the neural monitor with a banner naming the env vars (`API_KEY_<TYPE>`) that would enable it.

`ProviderConfig` gained a `has_api_key: bool = True` field, set at parse time. The `_provider_health()` snapshot helper returns `"disabled"` for `has_api_key=False` (defense-in-depth alongside the existing `probe_status="not_configured"` path that fires once probes have run). Sentinel does NOT alert on `NO_API_KEYS` sites — the existing Tier 1 filter for `wired:False / disabled / no last_run` covers it.

### 2026-05-10 — Routing-config cleanup pass (PR #307)

- Removed `2_triage` from YAML (awareness loop's `classify_depth()` superseded it; meta entry retained as historical reference).
- Removed `7_task_retrospective` from YAML — confirmed duplicate; the executor went live with `43_task_retrospective` and `7_*` was forgotten.
- Removed `"2_triage"` from `routing/degradation.py:_L3_KEEP` (dead reference after YAML delete).
- Added clarifying comment blocks above `10_cognitive_state`, `18_meta_prompting`, `22_tagging`, `28_observation_sweep`, `37_infrastructure_monitor` in YAML.
- `37_infrastructure_monitor` recommendation changed from "wire" to "temp disabled pending rework" — commit `ff2198c` (2026-05-03) deliberately disabled it; rework requires higher-tier providers + tighter prompts.
- `10_cognitive_state` status clarified: this YAML entry is V4 placeholder; cognitive state IS actively maintained today via direct DB writes (`awareness/loop.py`, `cc/reflection_bridge*.py`), not this call site.
- Cleaned up ghost reference: removed "Supersedes 15_triage_calibration" from `30_triage_calibration` meta description. `15_triage_calibration` exists nowhere in the live code.
- Added `status_reason` + `see_also` metadata fields to confusable-family entries; neural monitor renders these as a colored badge + cross-reference section.
- Added master cross-reference docstring to `_call_site_meta.py` documenting the four confusable families (triage, fresh_eyes_review, task_retrospective, ego_compaction) and ~25 cross-reference comments at call-site reference points.

### 2026-04-09 — Call site `11_user_model_synthesis` ghost-down fix

Call site `11_user_model_synthesis` was originally marked wired (commit `eb5c350`, 2026-04-06) when the surrounding pipeline got wired, but the actual `router.route_call()` invocation was missing — the synthesis path used pure-Python rules-based dict rendering instead.

This was caught during the Sentinel spam investigation: ghost-down status on call site 11 (because Anthropic providers report unreachable without an `ANTHROPIC_API_KEY`) was waking the Sentinel every 5 minutes. The fix: (1) actually wire the LLM call in `runtime/init/learning.py` via `UserModelEvolver.synthesize_narrative()` with a free-first chain (mistral-small → groq → gemini → openrouter), (2) teach the call_sites snapshot to distinguish `not_configured` providers from `unreachable` ones, (3) skip alerts for `disabled` and `wired=False` sites in `health_alerts()`. Call site 11 now does what its name says.

### 2026-05-25 — Remove direct Anthropic providers, route through OpenRouter

All three direct `type: anthropic` providers (`claude-haiku`, `claude-sonnet`, `claude-opus`) removed. Claude models now route through OpenRouter as `openrouter-haiku`, `openrouter-sonnet`, `openrouter-opus`. This eliminates the `ANTHROPIC_API_KEY` dependency for LiteLLM routing — the key is retained only for CC background sessions (which bypass the provider chain entirely via `dispatch: cli`). The ghost-down issue described above is now structurally impossible.
