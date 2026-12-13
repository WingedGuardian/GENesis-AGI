"""Tests for direct session profile definitions and tool restrictions.

Validates that profile changes don't accidentally grant or revoke tool access.
"""

import re
import sys
import types
from unittest.mock import MagicMock

import pytest

from genesis.cc.direct_session import (
    _BG_CC_TMP_ROOT,
    _PROFILE_ADDENDA,
    _PROFILE_ORIGIN_FIRST_PARTY,
    _PROFILE_TO_MCP,
    _SHIPPED_BASH_ALLOWLIST,
    _SHIPPED_PROFILE_NAMES,
    _SHIPPED_REGISTRY_KEYS,
    PROFILES,
    VALID_PROFILES,
    DirectSessionRequest,
    DirectSessionRunner,
    ProfileOverlayContext,
    _bg_session_root,
    _bg_session_sandbox,
    _build_profile_addendum,
)
from genesis.cc.types import CCModel

# --- Profile existence ---


def test_valid_profiles_matches_profiles_dict():
    """VALID_PROFILES frozenset must match PROFILES keys."""
    assert frozenset(PROFILES.keys()) == VALID_PROFILES


def test_all_expected_profiles_exist():
    assert "observe" in PROFILES
    assert "interact" in PROFILES
    assert "research" in PROFILES


async def test_direct_session_run_description_matches_profile_disallows():
    from genesis.mcp.health import mcp

    description = (await mcp.get_tool("direct_session_run")).description
    assert description is not None

    universal_match = re.search(r"All built-in profiles block:\s*(.+?)\.", description)
    assert universal_match is not None
    universal_tools = {
        tool.strip().strip("`., ")
        for tool in re.split(r",|\band\b", universal_match.group(1))
        if tool.strip().strip("`., ")
    }
    assert universal_tools
    for tool in universal_tools:
        assert all(
            tool in denied or any(denied_tool.endswith(f"__{tool}") for denied_tool in denied)
            for denied in (PROFILES[name] for name in _SHIPPED_PROFILE_NAMES)
        ), f"{tool} must be blocked by every built-in profile"

    write_match = re.search(r"Built-in profiles that block `Write`:\s*(.+?)\.", description)
    assert write_match is not None
    described_write_profiles = set(re.findall(r"`([^`]+)`", write_match.group(1)))
    actual_write_profiles = {
        name for name in _SHIPPED_PROFILE_NAMES if "Write" in PROFILES[name]
    }
    assert described_write_profiles == actual_write_profiles

    # Every tool the sentence names, not only the first. Built-in profiles only:
    # an install-local overlay (genesis.cc.profile_overlay) is a supported way to
    # add profiles with other rules, and must not redden this.
    no_call = re.search(r"No built-in profile can call\s*(.+?)\.", description, re.S)
    assert no_call is not None
    named = set(re.findall(r"`([^`]+)`", no_call.group(1)))
    assert "memory_store" in named and len(named) >= 7
    for tool in named:
        assert all(
            any(t == tool or t.endswith(f"__{tool}") for t in PROFILES[name])
            for name in _SHIPPED_PROFILE_NAMES
        ), f"{tool} must be blocked by every built-in profile"


# --- Universal safety blocks (all profiles) ---
# Note: Write is NOT universally blocked — it's allowed for interact/research
# (scoped to ~/.genesis/output/ via profile addendum instruction) but blocked
# for observe via _NO_FILE_WRITE.

_UNIVERSAL_BLOCKED = {
    "Bash",
    "Edit",
    "NotebookEdit",
    "mcp__genesis-health__task_submit",
    "mcp__genesis-health__settings_update",
    "mcp__genesis-health__direct_session_run",
    "mcp__genesis-health__module_call",
    # Vector store isolation — no background session writes to Qdrant
    "mcp__genesis-memory__memory_store",
    "mcp__genesis-memory__memory_synthesize",
    "mcp__genesis-memory__memory_extract",
    # Knowledge ingestion — user authorization required
    "mcp__genesis-memory__knowledge_ingest",
    "mcp__genesis-memory__knowledge_ingest_batch",
    "mcp__genesis-memory__knowledge_ingest_source",
}


def test_observe_blocks_universal():
    for tool in _UNIVERSAL_BLOCKED:
        assert tool in PROFILES["observe"], f"observe should block {tool}"


def test_interact_blocks_universal():
    for tool in _UNIVERSAL_BLOCKED:
        assert tool in PROFILES["interact"], f"interact should block {tool}"


def test_research_blocks_universal():
    for tool in _UNIVERSAL_BLOCKED:
        assert tool in PROFILES["research"], f"research should block {tool}"


# --- Write tool scoping ---


def test_observe_blocks_write():
    """Observe is read-only — Write is blocked."""
    assert "Write" in PROFILES["observe"]


def test_interact_allows_write():
    """Interact allows Write (scoped to ~/.genesis/output/ via instruction)."""
    assert "Write" not in PROFILES["interact"]


def test_research_allows_write():
    """Research allows Write (scoped to ~/.genesis/output/ via instruction)."""
    assert "Write" not in PROFILES["research"]


# --- Observe: most restrictive ---


def test_observe_blocks_browser_interaction():
    assert "mcp__genesis-health__browser_click" in PROFILES["observe"]
    assert "mcp__genesis-health__browser_fill" in PROFILES["observe"]
    assert "mcp__genesis-health__browser_run_js" in PROFILES["observe"]
    assert "mcp__genesis-health__browser_fill_card" in PROFILES["observe"]


def test_observe_blocks_memory_writes():
    assert "mcp__genesis-memory__memory_store" in PROFILES["observe"]
    assert "mcp__genesis-memory__observation_write" in PROFILES["observe"]
    assert "mcp__genesis-memory__procedure_store" in PROFILES["observe"]


@pytest.mark.parametrize("profile", sorted(PROFILES))
def test_every_profile_blocks_memory_supersede(profile):
    """memory_supersede mutates BOTH stores (SQLite deprecation + Qdrant
    payload) — a deprecation is a write by any name, so it sits behind the
    same universal vector-store isolation as the store tools. A background
    session deprecating owner memories would violate the declared isolation
    without ever calling memory_store (Codex P1 3981896405, PR #1933)."""
    assert "mcp__genesis-memory__memory_supersede" in PROFILES[profile]


# --- Entity-merge human-approval gate (safety-critical) ---
# The whole point of the entity-merge approval gate is that NO autonomous session
# can approve+apply its own merges (self-approving the human gate). approve/apply/
# reject must therefore be denied in EVERY profile; only the read-only list stays.

_ENTITY_ADJUD_WRITE_TOOLS = (
    "mcp__genesis-memory__entity_adjudication_approve",
    "mcp__genesis-memory__entity_adjudication_apply",
    "mcp__genesis-memory__entity_adjudication_reject",
)


@pytest.mark.parametrize("profile", sorted(PROFILES))
def test_every_profile_blocks_entity_adjudication_writes(profile):
    """No autonomous profile may approve/apply/reject entity merges — that would
    let a background session self-approve the human gate it exists to enforce."""
    for tool in _ENTITY_ADJUD_WRITE_TOOLS:
        assert tool in PROFILES[profile], (
            f"{profile} must block {tool} — a background session that can "
            "approve+apply defeats the entity-merge human-approval gate"
        )


@pytest.mark.parametrize("profile", sorted(PROFILES))
def test_entity_adjudication_list_stays_readable(profile):
    """The read-only review listing is safe — it must NOT be swept into the deny
    list (a profile with memory access may surface proposals for a human)."""
    assert "mcp__genesis-memory__entity_adjudication_list" not in PROFILES[profile]


def test_observe_blocks_outreach_send():
    assert "mcp__genesis-outreach__outreach_send" in PROFILES["observe"]
    assert "mcp__genesis-outreach__outreach_send_and_wait" in PROFILES["observe"]


def test_observe_blocks_follow_ups():
    assert "mcp__genesis-health__follow_up_create" in PROFILES["observe"]


# --- Research: SQLite writes + follow-ups, no vector store / browser ---


def test_research_blocks_vector_store_writes():
    """Vector store writes (memory_store/synthesize/extract) are universally blocked."""
    assert "mcp__genesis-memory__memory_store" in PROFILES["research"]
    assert "mcp__genesis-memory__memory_synthesize" in PROFILES["research"]
    assert "mcp__genesis-memory__memory_extract" in PROFILES["research"]


def test_research_allows_sqlite_writes():
    """SQLite table writes (observations, procedures, references) are allowed."""
    assert "mcp__genesis-memory__observation_write" not in PROFILES["research"]
    assert "mcp__genesis-memory__procedure_store" not in PROFILES["research"]


def test_research_allows_follow_ups():
    assert "mcp__genesis-health__follow_up_create" not in PROFILES["research"]


def test_research_blocks_browser_interaction():
    assert "mcp__genesis-health__browser_click" in PROFILES["research"]
    assert "mcp__genesis-health__browser_fill" in PROFILES["research"]
    assert "mcp__genesis-health__browser_run_js" in PROFILES["research"]
    assert "mcp__genesis-health__browser_fill_card" in PROFILES["research"]


def test_research_blocks_outreach_send():
    assert "mcp__genesis-outreach__outreach_send" in PROFILES["research"]
    assert "mcp__genesis-outreach__outreach_send_and_wait" in PROFILES["research"]


# --- Interact: most permissive — browser + memory + outreach ---


def test_interact_allows_browser_interaction():
    assert "mcp__genesis-health__browser_click" not in PROFILES["interact"]
    assert "mcp__genesis-health__browser_fill" not in PROFILES["interact"]
    assert "mcp__genesis-health__browser_run_js" not in PROFILES["interact"]
    # Background sessions pay behind the owner's tap (owner ruling).
    assert "mcp__genesis-health__browser_fill_card" not in PROFILES["interact"]


def test_interact_blocks_vector_store_writes():
    """Vector store writes are universally blocked — even for interact."""
    assert "mcp__genesis-memory__memory_store" in PROFILES["interact"]
    assert "mcp__genesis-memory__memory_synthesize" in PROFILES["interact"]
    assert "mcp__genesis-memory__memory_extract" in PROFILES["interact"]


def test_interact_allows_sqlite_writes():
    """SQLite table writes (observations, procedures, references) are allowed."""
    assert "mcp__genesis-memory__observation_write" not in PROFILES["interact"]
    assert "mcp__genesis-memory__procedure_store" not in PROFILES["interact"]


def test_interact_allows_outreach_send():
    assert "mcp__genesis-outreach__outreach_send" not in PROFILES["interact"]
    assert "mcp__genesis-outreach__outreach_send_and_wait" not in PROFILES["interact"]


def test_interact_allows_follow_ups():
    assert "mcp__genesis-health__follow_up_create" not in PROFILES["interact"]


def test_interact_blocks_outreach_engagement():
    """Interact should not allow modifying outreach preferences/engagement."""
    assert "mcp__genesis-outreach__outreach_engagement" in PROFILES["interact"]
    assert "mcp__genesis-outreach__outreach_preferences" in PROFILES["interact"]


def test_interact_blocks_recon_writes():
    assert "mcp__genesis-recon__recon_store_finding" in PROFILES["interact"]


# --- Profile shape assertions ---


def test_observe_is_most_restrictive():
    """Observe should block the most tools."""
    assert len(PROFILES["observe"]) >= len(PROFILES["research"])
    assert len(PROFILES["observe"]) >= len(PROFILES["interact"])


def test_interact_and_research_share_universal_base():
    """Both interact and research include all universal blocks."""
    interact_set = set(PROFILES["interact"])
    research_set = set(PROFILES["research"])
    assert _UNIVERSAL_BLOCKED.issubset(interact_set)
    assert _UNIVERSAL_BLOCKED.issubset(research_set)


# --- Profile addendum correctness ---


def test_interact_addendum_mentions_write_available():
    """Interact addendum must tell session Write is available."""
    addendum = _build_profile_addendum("interact")
    assert "You have: Write" in addendum


def test_research_addendum_mentions_write_available():
    """Research addendum must tell session Write is available."""
    addendum = _build_profile_addendum("research")
    assert "You have: Write" in addendum


def test_observe_addendum_does_not_mention_write_available():
    """Observe addendum must NOT claim Write is available."""
    addendum = _build_profile_addendum("observe")
    assert "You have: Write" not in addendum


def test_addenda_do_not_mention_reference_store_for_persistence():
    """Addenda must NOT direct sessions to use reference_store for persistence."""
    for profile, addendum in _PROFILE_ADDENDA.items():
        assert "reference_store" not in addendum, (
            f"{profile} addendum should not mention reference_store"
        )


def test_write_profiles_steer_persistence_to_genesis_memory():
    """Write+memory investigation profiles must steer durable learnings to
    Genesis memory (procedure_store/observation_write) and away from hand-editing
    the CC MEMORY.md index. Background dispatches share one cwd-isolated memory
    index (separate from the foreground index) that a full-file Write truncates,
    losing other sessions' consolidated context (2026-08-06 review)."""
    for profile in ("interact", "research", "campaign"):
        addendum = _PROFILE_ADDENDA[profile]
        assert "procedure_store" in addendum, (
            f"{profile} addendum should point durable learnings at Genesis memory"
        )
        assert "MEMORY.md" in addendum, (
            f"{profile} addendum should warn against editing the MEMORY.md index"
        )


def test_all_addenda_include_mission_injection():
    """All non-perimeter profiles must include the adapt-and-overcome mission text."""
    _PERIMETER_PROFILES = {"mail"}
    for profile, addendum in _PROFILE_ADDENDA.items():
        if profile in _PERIMETER_PROFILES:
            continue  # Perimeter profiles use their own framing
        assert "Adapt and overcome" in addendum, (
            f"{profile} addendum should include mission injection"
        )


# --- Model override for interact profile ---


def _make_runner():
    """Construct a DirectSessionRunner with mock dependencies."""
    config_builder = MagicMock()
    surplus_cfg = {"system_prompt": "test"}
    config_builder.build_surplus_config.return_value = surplus_cfg
    config_builder.build_mcp_config.return_value = "/tmp/test-mcp.json"
    config_builder.build_research_recon_disallowed.return_value = []
    return DirectSessionRunner(
        invoker=MagicMock(),
        session_manager=MagicMock(),
        config_builder=config_builder,
        runtime=MagicMock(),
    )


def test_interact_profile_upgrades_model_to_opus():
    """Interact sessions must always use Opus regardless of requested model."""
    runner = _make_runner()
    req = DirectSessionRequest(prompt="test", profile="interact", model=CCModel.SONNET)
    inv = runner._build_invocation(req, "test-session")
    assert inv.model == CCModel.OPUS


def test_interact_profile_keeps_opus_when_already_opus():
    """Opus request + interact should stay Opus (idempotent)."""
    runner = _make_runner()
    req = DirectSessionRequest(prompt="test", profile="interact", model=CCModel.OPUS)
    inv = runner._build_invocation(req, "test-session")
    assert inv.model == CCModel.OPUS


def test_interact_profile_pins_fable_down_to_opus():
    """Interact intentionally pins Fable DOWN to Opus (Fable not yet cleared for
    the browser/ATS path — see cc-compatibility.md). Documents the deliberate
    pin so it isn't mistaken for a downgrade bug; flip to a tier floor if Fable
    is later cleared for interact work."""
    runner = _make_runner()
    req = DirectSessionRequest(prompt="test", profile="interact", model=CCModel.FABLE)
    inv = runner._build_invocation(req, "test-session")
    assert inv.model == CCModel.OPUS


def test_research_profile_does_not_upgrade_model():
    """Non-interact profiles must NOT override the requested model."""
    runner = _make_runner()
    req = DirectSessionRequest(prompt="test", profile="research", model=CCModel.SONNET)
    inv = runner._build_invocation(req, "test-session")
    assert inv.model == CCModel.SONNET


def test_observe_profile_does_not_upgrade_model():
    """Observe profile must NOT override the requested model."""
    runner = _make_runner()
    req = DirectSessionRequest(prompt="test", profile="observe", model=CCModel.HAIKU)
    inv = runner._build_invocation(req, "test-session")
    assert inv.model == CCModel.HAIKU


# --- Roster model SELECTION (Phase 3 Part E) ---

_HERMETIC_ROSTER = {
    "default": "claude",
    "models": {
        "claude": {"native_subscription": True, "failover_order": 0},
        "glm-5.2": {
            "anthropic_base_url": "https://open.bigmodel.cn/api/anthropic",
            "auth_env": "ZHIPU_TEST_KEY",
            "model_id": "glm-5.2",
            "failover_order": 1,
        },
    },
}


def _patch_roster(monkeypatch):
    from genesis.cc import roster

    monkeypatch.setattr(roster, "load_roster", lambda *a, **k: _HERMETIC_ROSTER)
    return roster


def test_roster_model_routes_to_peer(monkeypatch):
    _patch_roster(monkeypatch)
    monkeypatch.setenv("ZHIPU_TEST_KEY", "sk-secret")
    runner = _make_runner()
    req = DirectSessionRequest(prompt="t", profile="observe", roster_model="glm-5.2")
    inv = runner._build_invocation(req, "test-session")
    assert inv.model_id_override == "glm-5.2"
    assert inv.anthropic_base_url == "https://open.bigmodel.cn/api/anthropic"
    assert inv.anthropic_auth_token == "sk-secret"
    # routed → eligible so the chokepoint honors it AND attributes the right name.
    assert inv.roster_eligible is True


def test_roster_model_claude_pins_native(monkeypatch):
    _patch_roster(monkeypatch)
    runner = _make_runner()
    req = DirectSessionRequest(prompt="t", profile="observe", roster_model="claude")
    inv = runner._build_invocation(req, "test-session")
    assert inv.model_id_override is None
    assert inv.anthropic_base_url is None
    # native pin → NOT eligible so the chokepoint can't re-select the global default.
    assert inv.roster_eligible is False


def test_no_roster_model_uses_chokepoint_default(monkeypatch):
    _patch_roster(monkeypatch)
    runner = _make_runner()
    req = DirectSessionRequest(prompt="t", profile="observe")  # no roster_model
    inv = runner._build_invocation(req, "test-session")
    assert inv.roster_eligible is True  # chokepoint selects at invoke time
    assert inv.model_id_override is None


def test_unknown_roster_model_fails_loud(monkeypatch):
    roster = _patch_roster(monkeypatch)
    runner = _make_runner()
    req = DirectSessionRequest(prompt="t", profile="observe", roster_model="nope")
    with pytest.raises(roster.RosterError):
        runner._build_invocation(req, "test-session")


def test_keyless_roster_model_fails_loud(monkeypatch):
    roster = _patch_roster(monkeypatch)
    monkeypatch.delenv("ZHIPU_TEST_KEY", raising=False)
    runner = _make_runner()
    req = DirectSessionRequest(prompt="t", profile="observe", roster_model="glm-5.2")
    with pytest.raises(roster.RosterError):
        runner._build_invocation(req, "test-session")


# --- Mail profile: perimeter session restrictions ---


def test_mail_profile_exists():
    assert "mail" in PROFILES
    assert "mail" in VALID_PROFILES


def test_mail_blocks_universal():
    for tool in _UNIVERSAL_BLOCKED:
        assert tool in PROFILES["mail"], f"mail should block {tool}"


def test_mail_blocks_write():
    assert "Write" in PROFILES["mail"]


def test_mail_blocks_web_tools():
    assert "WebFetch" in PROFILES["mail"]
    assert "WebSearch" in PROFILES["mail"]


def test_mail_blocks_memory_writes():
    assert "mcp__genesis-memory__observation_write" in PROFILES["mail"]
    assert "mcp__genesis-memory__procedure_store" in PROFILES["mail"]
    assert "mcp__genesis-memory__reference_store" in PROFILES["mail"]


def test_mail_blocks_follow_ups():
    assert "mcp__genesis-health__follow_up_create" in PROFILES["mail"]


_MARKETING_SEND = "mcp__genesis-outreach__marketing_send"


@pytest.mark.parametrize(
    "profile",
    [p for p in PROFILES if p != "campaign"],
)
def test_marketing_send_denied_outside_campaign(profile):
    """The cold-marketing actuator marketing_send must be reachable ONLY from the
    `campaign` profile. Every other built-in profile (crucially the untrusted-inbound
    perimeter profiles mail + community-responder) must deny it, so an injected
    inbound message can never reach the actuator."""
    assert _MARKETING_SEND in PROFILES[profile], f"{profile} must deny {_MARKETING_SEND}"


def test_marketing_send_allowed_in_campaign():
    """campaign is the intended autonomous marketing caller — it must NOT deny
    marketing_send."""
    assert _MARKETING_SEND not in PROFILES["campaign"]


@pytest.mark.parametrize(
    "profile",
    [p for p in PROFILES if p != "campaign"],
)
def test_marketing_send_cannot_be_re_enabled_via_tool_exceptions(profile):
    """A per-request tool_exception must NOT be able to unblock marketing_send on a
    non-campaign profile — otherwise the exception mechanism is a hole in the F
    denylist (esp. from the untrusted-inbound mail/community-responder perimeter).
    Mirrors the recursive-spawn protection for direct_session_run."""
    runner = _make_runner()
    req = DirectSessionRequest(
        prompt="t",
        profile=profile,
        model=CCModel.SONNET,
        tool_exceptions=(_MARKETING_SEND,),
    )
    inv = runner._build_invocation(req, "test-session")
    assert _MARKETING_SEND in inv.disallowed_tools


@pytest.mark.parametrize("profile", list(PROFILES))
@pytest.mark.parametrize(
    "tool",
    [
        "mcp__genesis-memory__entity_adjudication_approve",
        "mcp__genesis-memory__entity_adjudication_apply",
        "mcp__genesis-memory__entity_adjudication_reject",
    ],
)
def test_entity_adjudication_writes_cannot_be_re_enabled_via_tool_exceptions(profile, tool):
    """A per-request tool_exception must NOT unblock approve/apply/reject on ANY
    profile — otherwise a background session could self-approve the human entity-
    merge gate through the exception hole, defeating the universal deny. Mirrors
    the marketing_send / recursive-spawn (direct_session_run) protections."""
    runner = _make_runner()
    req = DirectSessionRequest(
        prompt="t",
        profile=profile,
        model=CCModel.SONNET,
        tool_exceptions=(tool,),
    )
    inv = runner._build_invocation(req, "test-session")
    assert tool in inv.disallowed_tools


@pytest.mark.parametrize("profile", list(PROFILES))
@pytest.mark.parametrize(
    "tool",
    ["mcp__genesis-health__open_question_resolve", "mcp__genesis-health__open_question_block"],
)
def test_open_question_authority_cannot_be_re_enabled_via_tool_exceptions(profile, tool):
    """Answering the owner's open question, or unblocking work, is owner
    authority on every profile — a per-request tool_exception must not re-grant
    it, exactly as for the entity-adjudication gate above."""
    runner = _make_runner()
    req = DirectSessionRequest(
        prompt="t", profile=profile, model=CCModel.SONNET, tool_exceptions=(tool,)
    )
    inv = runner._build_invocation(req, "test-session")
    assert tool in inv.disallowed_tools


_MARKETING_LIST = "mcp__genesis-outreach__marketing_prospects_list"


@pytest.mark.parametrize(
    "profile",
    [p for p in PROFILES if p != "campaign"],
)
def test_marketing_prospects_list_denied_outside_campaign(profile):
    """The prospect ENUMERATION tool exposes private names+addresses from the
    marketing_prospects store. Like the actuator, it must be reachable ONLY from
    `campaign`; every other profile — crucially the untrusted-inbound perimeter
    (mail + community-responder) — must deny it, so an injected inbound message can
    never enumerate the list and echo it back through the reply tool."""
    assert _MARKETING_LIST in PROFILES[profile], f"{profile} must deny {_MARKETING_LIST}"


def test_marketing_prospects_list_allowed_in_campaign():
    """campaign is the intended marketing caller — it must NOT deny the enumeration."""
    assert _MARKETING_LIST not in PROFILES["campaign"]


@pytest.mark.parametrize(
    "profile",
    [p for p in PROFILES if p != "campaign"],
)
def test_marketing_prospects_list_cannot_be_re_enabled_via_tool_exceptions(profile):
    """A per-request tool_exception must NOT unblock the enumeration on a non-campaign
    profile — otherwise the exception mechanism is a prospect-PII exfil hole from the
    untrusted-inbound perimeter."""
    runner = _make_runner()
    req = DirectSessionRequest(
        prompt="t",
        profile=profile,
        model=CCModel.SONNET,
        tool_exceptions=(_MARKETING_LIST,),
    )
    inv = runner._build_invocation(req, "test-session")
    assert _MARKETING_LIST in inv.disallowed_tools


def test_mail_blocks_outreach_extras():
    assert "mcp__genesis-outreach__outreach_send_and_wait" in PROFILES["mail"]
    assert "mcp__genesis-outreach__outreach_poll" in PROFILES["mail"]
    assert "mcp__genesis-outreach__outreach_digest" in PROFILES["mail"]


def test_mail_allows_outreach_send():
    """Mail sessions need outreach_send to reply to emails."""
    assert "mcp__genesis-outreach__outreach_send" not in PROFILES["mail"]


def test_mail_blocks_browser_interaction():
    assert "mcp__genesis-health__browser_click" in PROFILES["mail"]


def test_mail_blocks_recon_writes():
    assert "mcp__genesis-recon__recon_store_finding" in PROFILES["mail"]


def test_mail_addendum_mentions_internals_private():
    addendum = _build_profile_addendum("mail")
    assert "internals private" in addendum


def test_mail_addendum_does_not_include_mission_injection():
    """Mail profile uses its own framing, not the mission injection."""
    addendum = _build_profile_addendum("mail")
    # Mail has its own directive instead of the generic mission text
    assert "outreach_send" in addendum


def test_mail_profile_does_not_upgrade_model():
    runner = _make_runner()
    req = DirectSessionRequest(prompt="test", profile="mail", model=CCModel.SONNET)
    inv = runner._build_invocation(req, "test-session")
    assert inv.model == CCModel.SONNET


# --- No profile ships with Bash ---------------------------------------------
#
# The `steward` profile was the only one that did, and it was REMOVED rather than
# confined (2026-09-26). Its own test block lived here. What replaces it is
# coverage that the removal is COMPLETE and that the mechanism it used is still
# intact for an install that wants it — those are different claims and both were
# easy to get wrong.


def test_the_steward_profile_is_gone_from_every_shipped_registry():
    """A profile lives in SIX registries, and a partial removal is a live bug.

    `VALID_PROFILES` derives from `PROFILES`, so dropping only that entry leaves the
    name un-dispatchable while `_PROFILE_BASH_ALLOWLIST` still answers `("gh",)` for
    it — and anything keying capability off the allowlist would then believe a
    profile that cannot run has a shell.

    Reads the SHIPPED snapshot, not the live dicts. An overlay may legitimately
    register a profile named `steward` now that the name is free, and that is the
    operator's business — asserting over live state would fail this repository's
    floor on their machine.

    Two honest limits, because an earlier version of this docstring overstated the
    sweep. It filters to `dict`, so a registry of another TYPE is not covered —
    `_PROFILE_ORIGIN_FIRST_PARTY` is a frozenset and gets its own line below. And
    the count assertion makes a RENAME loud; it does not prove completeness.
    """
    assert len(_SHIPPED_REGISTRY_KEYS) >= 6, (
        f"expected at least the six known dict registries, snapshotted "
        f"{sorted(_SHIPPED_REGISTRY_KEYS)} — has one been renamed?"
    )
    leaked = sorted(n for n, keys in _SHIPPED_REGISTRY_KEYS.items() if "steward" in keys)
    assert not leaked, f"`steward` still ships in {leaked}"
    assert "steward" not in _SHIPPED_PROFILE_NAMES
    assert "steward" not in _PROFILE_ORIGIN_FIRST_PARTY


def test_no_shipped_profile_grants_a_bash_allowlist():
    """The consequence worth stating: nothing ships with Bash-for-a-binary.

    Asserted as EMPTY rather than as "steward absent", because the interesting
    property is the floor — if a future profile is added here, this fails and
    sends the author to the specification comment above `_PROFILE_BASH_ALLOWLIST`,
    which is where the reasons live.
    """
    assert _SHIPPED_BASH_ALLOWLIST == {}, (
        f"a SHIPPED profile now declares a Bash allowlist "
        f"({sorted(_SHIPPED_BASH_ALLOWLIST)}). "
        f"Read the comment above that map first: a first-token allowlist does not "
        f"confine the binary, and `gh` specifically reads and writes arbitrary "
        f"files through its own documented flags."
    )


def test_no_shipped_profile_permits_bash_at_all():
    """Distinct from the allowlist claim, and the stronger of the two.

    An empty allowlist map is NOT the same as "no profile has Bash" — the map is a
    restriction on a profile that already grants it, so a profile permitting Bash
    with no entry runs it UNRESTRICTED. That is the shape this asserts against.
    """
    # SHIPPED names only — see the `_SHIPPED_*` note in direct_session.py. An
    # install granting Bash to its own overlay profile is using a supported
    # mechanism and must not redden this repository's floor.
    permitting = sorted(
        name for name in _SHIPPED_PROFILE_NAMES if "Bash" not in PROFILES[name]
    )
    assert not permitting, (
        f"profile(s) {permitting} permit Bash. If that is deliberate, they need an "
        f"allowlist entry AND the subcommand-level bound that does not exist yet — "
        f"an entry alone was measured insufficient."
    )


def test_an_overlay_granting_bash_does_not_redden_this_repositorys_floor():
    """THE CONTRADICTION THIS PR ALMOST SHIPPED, and why the snapshot exists.

    The retained-machinery story is "an install may grant `gh` to a profile of its
    own through `genesis.cc.profile_overlay`". The two floor guards above originally
    read `PROFILES` / `_PROFILE_BASH_ALLOWLIST` as live module attributes — which
    `add_profile` MUTATES — so on exactly that install both went RED while their
    names promised "no SHIPPED profile". A floor that breaks on the supported
    configuration is not a floor, and it contradicted the change's own thesis.

    Simulated the way the loader does it: mutate the live registries, then assert the
    SNAPSHOT is unmoved and the guards' predicates still hold. `monkeypatch.setitem`
    restores both dicts afterwards, so this cannot leak into another test.
    """
    import genesis.cc.direct_session as d

    # Pre-condition: the snapshot and the live dicts agree before we interfere, or
    # the assertions below would pass for having compared two already-different
    # things.
    assert set(d._PROFILE_BASH_ALLOWLIST) == set(d._SHIPPED_BASH_ALLOWLIST)

    import pytest as _pytest

    mp = _pytest.MonkeyPatch()
    try:
        mp.setitem(
            d.PROFILES,
            "install-local-gh",
            [t for t in d._UNIVERSAL_DISALLOW if t != "Bash"],
        )
        mp.setitem(d._PROFILE_BASH_ALLOWLIST, "install-local-gh", ("gh",))

        # The live dicts now carry a Bash-granting, gh-allowlisted profile — the
        # supported configuration.
        assert "Bash" not in d.PROFILES["install-local-gh"]
        assert d._PROFILE_BASH_ALLOWLIST["install-local-gh"] == ("gh",)

        # ...and this repository's floor is UNMOVED, because it reads the snapshot.
        assert d._SHIPPED_BASH_ALLOWLIST == {}
        assert "install-local-gh" not in d._SHIPPED_PROFILE_NAMES
        still_shipped_bash_free = sorted(
            name for name in d._SHIPPED_PROFILE_NAMES if "Bash" not in d.PROFILES[name]
        )
        assert not still_shipped_bash_free, (
            f"a SHIPPED profile appears to permit Bash ({still_shipped_bash_free}) — "
            f"the overlay leaked into the shipped view"
        )
        for name, keys in d._SHIPPED_REGISTRY_KEYS.items():
            assert "install-local-gh" not in keys, (
                f"the overlay profile leaked into the {name} snapshot"
            )
    finally:
        mp.undo()

    assert "install-local-gh" not in d.PROFILES, "monkeypatch did not restore PROFILES"
    assert "install-local-gh" not in d._PROFILE_BASH_ALLOWLIST


def test_the_binary_hardening_machinery_survives_the_removal():
    """The mechanism is keyed on the BINARY, so it must still work with no
    profile using it.

    Emptying `_PROFILE_BASH_ALLOWLIST` makes the seal look like dead code, and the
    next reader may delete it. It is not dead: an install that grants `gh` to its
    own profile through `genesis.cc.profile_overlay` gets the sealed config dir and
    the program-route pins with no further wiring. Driven with a synthetic
    allowlist rather than a registered profile, which is exactly the overlay's
    shape.
    """
    import genesis.cc.invoker as inv_mod

    assert "gh" in inv_mod._BINARY_HARDENING, (
        "the gh hardening was removed along with the profile; an overlay profile "
        "granting gh would now launch against the operator's own writable config"
    )
    hardened = inv_mod._BINARY_HARDENING["gh"]()
    assert hardened is not None
    assert hardened["GH_CONFIG_DIR"], "the seal is no longer pinned"


def test_non_steward_invocation_has_empty_bash_allowlist():
    runner = _make_runner()
    req = DirectSessionRequest(prompt="test", profile="research", model=CCModel.SONNET)
    inv = runner._build_invocation(req, "test-session")
    assert inv.bash_allowlist == ()


def test_research_profile_injects_shared_web_research_skill():
    runner = _make_runner()
    req = DirectSessionRequest(prompt="compare available libraries", profile="research")
    inv = runner._build_invocation(req, "test-session")

    assert "## Skill: web-research" in (inv.system_prompt or "")
    assert "Evidence standard" in (inv.system_prompt or "")


def test_research_profile_keeps_required_skill_with_explicit_skills():
    runner = _make_runner()
    explicit_skills = ["voice-master"]
    req = DirectSessionRequest(
        prompt="compare available libraries", profile="research", skills=explicit_skills,
    )
    inv = runner._build_invocation(req, "test-session")

    assert "## Skill: web-research" in (inv.system_prompt or "")
    assert explicit_skills == ["voice-master"]


def test_research_profile_fails_when_required_skill_is_missing(monkeypatch):
    runner = _make_runner()
    req = DirectSessionRequest(prompt="research", profile="research")
    monkeypatch.setattr("genesis.learning.skills.wiring.load_skill", lambda _name: None)

    with pytest.raises(RuntimeError, match="requires the web-research skill"):
        runner._build_invocation(req, "test-session")


@pytest.mark.parametrize(
    "load_error", [OSError("unreadable"), UnicodeError("invalid UTF-8")],
)
def test_research_profile_normalizes_required_skill_read_errors(monkeypatch, load_error):
    runner = _make_runner()
    req = DirectSessionRequest(prompt="research", profile="research")

    def fail(_name):
        raise load_error

    monkeypatch.setattr("genesis.learning.skills.wiring.load_skill", fail)
    with pytest.raises(RuntimeError, match="requires the web-research skill") as raised:
        runner._build_invocation(req, "test-session")
    assert raised.value.__cause__ is load_error


def test_research_profile_fails_when_mcp_config_is_missing():
    runner = _make_runner()
    runner._config_builder.build_mcp_config.return_value = None
    req = DirectSessionRequest(prompt="research", profile="research")

    with pytest.raises(RuntimeError, match="requires its MCP configuration"):
        runner._build_invocation(req, "test-session")


def test_research_profile_uses_derived_recon_boundary():
    runner = _make_runner()
    runner._config_builder.build_research_recon_disallowed.return_value = [
        "mcp__genesis-recon__recon_store_finding",
    ]
    req = DirectSessionRequest(
        prompt="research",
        profile="research",
        tool_exceptions=["mcp__genesis-recon__recon_store_finding"],
    )
    inv = runner._build_invocation(req, "test-session")

    assert "mcp__genesis-recon__recon_store_finding" in inv.disallowed_tools


# --- Profile overlay mechanism (generic; install-local profiles) ---
# Install-specific profiles live in an optional, gitignored
# genesis.cc.profile_overlay module — these tests exercise the loader + the
# ProfileOverlayContext contract WITHOUT depending on any overlay being present
# (upstream CI has none), so they assert the mechanism, not a specific profile.


def _make_ctx(added):
    """A ProfileOverlayContext wired to the real building blocks. `added`
    accumulates registered names so the caller can clean the global dicts."""
    from genesis.cc import direct_session as ds

    ctx = ProfileOverlayContext(
        universal_disallow=ds._UNIVERSAL_DISALLOW,
        no_browser_interaction=ds._NO_BROWSER_INTERACTION,
        no_file_write=ds._NO_FILE_WRITE,
        no_outreach_send=ds._NO_OUTREACH_SEND,
        no_outreach_extras=ds._NO_OUTREACH_EXTRAS,
        no_memory_writes=ds._NO_MEMORY_WRITES,
        no_follow_ups=ds._NO_FOLLOW_UPS,
        no_outreach_engagement=ds._NO_OUTREACH_ENGAGEMENT,
        no_recon_writes=ds._NO_RECON_WRITES,
        no_web_tools=ds._NO_WEB_TOOLS,
        no_marketing_send=ds._NO_MARKETING_SEND,
    )
    real_add = ctx.add_profile

    def _tracking_add(name, **kw):
        real_add(name, **kw)
        added.append(name)

    ctx.add_profile = _tracking_add  # type: ignore[method-assign]
    return ctx


def _drop(names):
    from genesis.cc import direct_session as ds

    for name in names:
        ds.PROFILES.pop(name, None)
        ds._PROFILE_ADDENDA.pop(name, None)
        ds._PROFILE_BASH_ALLOWLIST.pop(name, None)
        ds._PROFILE_TO_MCP.pop(name, None)
        ds._PROFILE_SKILLS.pop(name, None)


@pytest.fixture
def overlay_ctx():
    added: list[str] = []
    try:
        yield _make_ctx(added)
    finally:
        _drop(added)


def test_overlay_add_profile_registers_into_all_dicts(overlay_ctx):
    from genesis.cc import direct_session as ds

    overlay_ctx.add_profile(
        "ztest-profile",
        disallow=["Edit", "Bash"],
        addendum="hello",
        bash_allowlist=("gh",),
        mcp_profile="campaign",
        skills=["voice-master"],
    )
    assert ds.PROFILES["ztest-profile"] == ["Edit", "Bash"]
    assert ds._PROFILE_ADDENDA["ztest-profile"] == "hello"
    assert ds._PROFILE_BASH_ALLOWLIST["ztest-profile"] == ("gh",)
    assert ds._PROFILE_TO_MCP["ztest-profile"] == "campaign"
    assert ds._PROFILE_SKILLS["ztest-profile"] == ["voice-master"]


def test_overlay_add_profile_defaults(overlay_ctx):
    """Omitted allowlist/skills default to empty; mcp defaults to reflection."""
    from genesis.cc import direct_session as ds

    overlay_ctx.add_profile("ztest-profile", disallow=["Bash"], addendum="x")
    assert ds._PROFILE_BASH_ALLOWLIST["ztest-profile"] == ()
    assert ds._PROFILE_TO_MCP["ztest-profile"] == "reflection"
    assert ds._PROFILE_SKILLS["ztest-profile"] == []


def test_the_overlay_context_no_longer_advertises_an_interpreter_route():
    """WITHDRAWN 2026-09-26, and this is the lock that keeps it withdrawn.

    `ProfileOverlayContext` used to expose `venv_python` so a locally-defined
    Bash profile could allowlist the venv interpreter and run a module through
    it. That route stopped launching when `invoker._required_hardening` began
    refusing any allowlist entry in neither `_BINARY_HARDENING` nor
    `_NEEDS_NO_HARDENING` — MEASURED: `basename(sys.executable)` is in neither,
    so it raises out of `_build_env` before a session starts.

    The refusal is not the thing to relax. An interpreter runs arbitrary code
    from its own command line (`python -c`), so no environment pin confines it,
    and re-adding the field would restore an advertisement for a route that
    raises. Reviving it properly means a real `_BINARY_HARDENING` entry, each
    escape measured — which this test does not block, because such an entry
    would make the second assertion pass on its own.
    """
    import dataclasses
    import sys

    import genesis.cc.invoker as inv_mod
    from genesis.cc import direct_session as ds

    fields = {f.name for f in dataclasses.fields(ds.ProfileOverlayContext)}
    assert "venv_python" not in fields, (
        "the overlay context advertises an interpreter route again; it must not, "
        "unless invoker._required_hardening has gained a real entry for it"
    )
    assert not hasattr(ds, "_VENV_PYTHON"), "the withdrawn constant is back"

    # And the reason, asserted rather than trusted: the interpreter genuinely is
    # refused. If someone DOES write its hardening, this assertion is the one to
    # update, and the field may come back with it.
    with pytest.raises(RuntimeError, match="neither _BINARY_HARDENING"):
        inv_mod._required_hardening(sys.executable)


def test_overlay_cannot_override_builtin_profile(overlay_ctx):
    """An overlay may only ADD profiles, never silently redefine a shipped one."""
    with pytest.raises(ValueError, match="may not override"):
        overlay_ctx.add_profile("research", disallow=[], addendum="x")


def test_overlay_profile_flows_through_build_invocation(overlay_ctx, monkeypatch):
    """A registered overlay profile drives bash_allowlist + MCP selection in
    _build_invocation (VALID_PROFILES is frozen at import, so patch it to admit
    the test profile — the real load happens at import time)."""
    from genesis.cc import direct_session as ds

    overlay_ctx.add_profile(
        "ztest-profile",
        disallow=[t for t in ds._UNIVERSAL_DISALLOW if t != "Bash"],
        addendum="x",
        # `jq` deliberately: the point of this test is that an overlay's
        # bash_allowlist FLOWS THROUGH, and it should flow through with a value
        # that can actually launch. It used to name the venv interpreter, which
        # `invoker._required_hardening` now refuses — so the test stayed green
        # over a route that raises before exec.
        bash_allowlist=("jq",),
        mcp_profile="campaign",
    )
    monkeypatch.setattr(ds, "VALID_PROFILES", ds.VALID_PROFILES | {"ztest-profile"})
    runner = _make_runner()
    req = DirectSessionRequest(prompt="t", profile="ztest-profile", model=CCModel.SONNET)
    inv = runner._build_invocation(req, "test-session")
    assert inv.bash_allowlist == ("jq",)
    runner._config_builder.build_mcp_config.assert_called_with(profile="campaign")


def test_load_profile_overlays_survives_broken_overlay(monkeypatch):
    """A raising overlay is logged and ignored — it must not break spawning."""
    from genesis.cc import direct_session as ds

    def _boom(ctx):
        raise RuntimeError("overlay is broken")

    fake = types.SimpleNamespace(register=_boom)
    monkeypatch.setitem(sys.modules, "genesis.cc.profile_overlay", fake)
    before = set(ds.PROFILES)
    ds._load_profile_overlays()  # must not raise
    assert set(ds.PROFILES) == before  # built-ins untouched


def test_load_profile_overlays_registers_from_module(monkeypatch):
    """The loader wires the context and calls register(), so a profile added
    there lands in the live dicts."""
    from genesis.cc import direct_session as ds

    def _register(ctx):
        ctx.add_profile("zloaded-profile", disallow=["Bash"], addendum="x")

    fake = types.SimpleNamespace(register=_register)
    monkeypatch.setitem(sys.modules, "genesis.cc.profile_overlay", fake)
    try:
        ds._load_profile_overlays()
        assert "zloaded-profile" in ds.PROFILES
    finally:
        _drop(["zloaded-profile"])


def test_load_profile_overlays_raises_on_builtin_collision(monkeypatch):
    """A config error (overlay redefining a built-in) surfaces — not swallowed
    by the broad runtime-failure guard."""
    from genesis.cc import direct_session as ds

    def _register(ctx):
        ctx.add_profile("research", disallow=[], addendum="x")

    fake = types.SimpleNamespace(register=_register)
    monkeypatch.setitem(sys.modules, "genesis.cc.profile_overlay", fake)
    with pytest.raises(ValueError, match="may not override"):
        ds._load_profile_overlays()


def test_load_profile_overlays_noop_when_absent(monkeypatch):
    """With no overlay module importable, built-in profiles are unchanged."""
    from genesis.cc import direct_session as ds

    monkeypatch.setitem(sys.modules, "genesis.cc.profile_overlay", None)
    # `from genesis.cc import profile_overlay` with a None entry raises
    # ImportError, which the loader swallows.
    before = set(ds.PROFILES)
    ds._load_profile_overlays()
    assert set(ds.PROFILES) == before


# --- Per-session CC sandbox isolation (background dispatch) ---


def test_bg_session_sandbox_is_off_cc_tmp():
    """A session's sandbox lives under ~/tmp/bg-cc-sessions, NOT the
    watchgod-policed ~/.genesis/cc-tmp."""
    path = _bg_session_sandbox("sess-abc")
    assert path.endswith("/bg-cc-sessions/sess-abc/cc-sandbox")
    assert str(_BG_CC_TMP_ROOT) in path
    assert ".genesis/cc-tmp" not in path


def test_bg_session_sandbox_distinct_per_session():
    """Two sessions get distinct sandbox dirs (no cross-session collision)."""
    assert _bg_session_sandbox("sess-a") != _bg_session_sandbox("sess-b")
    assert _bg_session_root("sess-a") != _bg_session_root("sess-b")


def test_bg_session_sandbox_is_pure_no_mkdir():
    """Deriving the path must NOT create the dir (side-effect belongs to
    _run_session, so building an invocation is pure)."""
    sid = "sess-pure-check-xyz"
    root = _bg_session_root(sid)
    assert not root.exists()
    _bg_session_sandbox(sid)
    assert not root.exists()


def test_build_invocation_sets_isolated_tmpdir():
    """_build_invocation wires the per-session sandbox into the CCInvocation,
    off cc-tmp — the actual seam the fix depends on."""
    runner = _make_runner()
    req = DirectSessionRequest(prompt="t", profile="research", model=CCModel.SONNET)
    inv = runner._build_invocation(req, "sess-xyz")
    assert inv.claude_code_tmpdir == _bg_session_sandbox("sess-xyz")
    assert "bg-cc-sessions/sess-xyz" in (inv.claude_code_tmpdir or "")
    assert ".genesis/cc-tmp" not in (inv.claude_code_tmpdir or "")


# --- WS-3 session-origin plumbing (per-profile provenance) ---


def test_every_profile_has_an_origin_disposition():
    """Forcing function: a new profile cannot ship provenance-unclassified.
    Every profile routed by _PROFILE_TO_MCP must be classified external in
    _PROFILE_ORIGIN or deliberately first-party in _PROFILE_ORIGIN_FIRST_PARTY."""
    from genesis.cc.direct_session import (
        _PROFILE_ORIGIN,
        _PROFILE_ORIGIN_FIRST_PARTY,
    )

    unclassified = set(_PROFILE_TO_MCP) - set(_PROFILE_ORIGIN) - set(_PROFILE_ORIGIN_FIRST_PARTY)
    assert not unclassified, (
        f"Profiles without a WS-3 origin disposition: {sorted(unclassified)}. "
        "Classify each in _PROFILE_ORIGIN (external_untrusted) or "
        "_PROFILE_ORIGIN_FIRST_PARTY (with the reason in the comment block)."
    )
    # No profile may be in both (contradictory dispositions).
    both = set(_PROFILE_ORIGIN) & set(_PROFILE_ORIGIN_FIRST_PARTY)
    assert not both, f"Profiles classified BOTH external and first-party: {sorted(both)}"


def test_profile_origin_values_are_valid_classes():
    from genesis.cc.direct_session import _PROFILE_ORIGIN
    from genesis.memory.provenance import ORIGIN_CLASSES

    for profile, origin in _PROFILE_ORIGIN.items():
        assert origin in ORIGIN_CLASSES, f"{profile}: invalid origin {origin!r}"


def test_external_profile_invocation_carries_origin():
    """research (external by construction) stamps CCInvocation.origin."""
    runner = _make_runner()
    req = DirectSessionRequest(prompt="t", profile="research", model=CCModel.SONNET)
    inv = runner._build_invocation(req, "test-session")
    assert inv.origin == "external_untrusted"


def test_observe_profile_invocation_has_no_origin():
    """observe is deliberately first-party (self-observation) — origin unset."""
    runner = _make_runner()
    req = DirectSessionRequest(prompt="t", profile="observe", model=CCModel.HAIKU)
    inv = runner._build_invocation(req, "test-session")
    assert inv.origin is None


# --- follow_up_update tool-level block (idx 32) ---
# _NO_FOLLOW_UPS must block BOTH follow_up_create and follow_up_update in the
# perimeter/read-leaning profiles. follow_up_update is a registered health MCP
# tool (mcp/health/follow_up_tools.py) and was previously left callable.


def test_observe_blocks_follow_up_update():
    assert "mcp__genesis-health__follow_up_update" in PROFILES["observe"]


def test_mail_blocks_follow_up_update():
    assert "mcp__genesis-health__follow_up_update" in PROFILES["mail"]


def test_community_responder_blocks_follow_up_update():
    assert "mcp__genesis-health__follow_up_update" in PROFILES["community-responder"]


def test_community_responder_blocks_follow_up_create():
    assert "mcp__genesis-health__follow_up_create" in PROFILES["community-responder"]


def test_research_allows_follow_up_update():
    """research is a working profile — it may create AND update follow-ups."""
    assert "mcp__genesis-health__follow_up_update" not in PROFILES["research"]


def test_interact_allows_follow_up_update():
    assert "mcp__genesis-health__follow_up_update" not in PROFILES["interact"]


# --- research MCP profile mapping (idx 37) ---
# research must map to its own MCP profile (which loads genesis-recon), not to
# "reflection" (health + memory only). Recon is the discovery engine and was
# unreachable in research sessions.


def test_research_maps_to_research_mcp_profile():
    assert _PROFILE_TO_MCP["research"] == "research"


# --- perimeter outreach surface: ALLOWLIST polarity ---
# PROFILES entries are DENY lists, so a tool nobody enumerates is ALLOWED. Every
# test above is `in` / `not in` on a named tool, which by construction cannot fail
# for a tool that was just added — the `mail` profile's own comment claims "only
# outreach_send is available", but nothing enforced that claim.
#
# This test states it as an allowlist instead: enumerate what the genesis-outreach
# server actually registers, and require the perimeter profile to deny everything
# outside a small, explicitly-reasoned allowed set. A new outreach tool now fails
# this test until someone decides which side of the boundary it belongs on.
#
# It caught a real regression on the change that added it: outreach_pending (up to
# 50 queued messages with previews — an exfiltration surface for injected inbound
# content) and outreach_cancel (silently retracts the owner's queued alerts) were
# both reachable from `mail`.

# Deliberately allowed on the untrusted-inbound perimeter, with the reason:
#   outreach_send  — the profile exists to reply to email; this IS its actuator.
_PERIMETER_ALLOWED_OUTREACH = {"outreach_send"}


async def test_perimeter_profiles_deny_every_outreach_tool_but_the_reply_actuator():
    from genesis.mcp.outreach_mcp import mcp as outreach_mcp

    registered = set({tool.name: tool for tool in await outreach_mcp.list_tools()})
    assert "outreach_send" in registered, "enumeration is stale — the server changed"

    for profile in ("mail", "community-responder"):
        denied = set(PROFILES[profile])
        should_deny = registered - _PERIMETER_ALLOWED_OUTREACH
        missing = sorted(
            name for name in should_deny if f"mcp__genesis-outreach__{name}" not in denied
        )
        assert not missing, (
            f"profile {profile!r} does not deny outreach tool(s) {missing}. PROFILES is a "
            "DENY list, so an unlisted tool is ALLOWED to a session reading "
            "attacker-controlled inbound content. Add each to a _NO_OUTREACH_* group, "
            "or to _PERIMETER_ALLOWED_OUTREACH with a written reason."
        )


def test_no_background_profile_can_read_or_cancel_the_pending_queue():
    """EVERY background profile must deny the queue controls — allowed set is empty.

    PROFILES governs background sessions only; the owner's own interactive session
    does not go through it. No background session has business reading what the
    owner has scheduled or retracting it, so this is stated over ALL profiles
    rather than over a hand-maintained perimeter list.

    That distinction is the finding: enumerating the perimeter profile-by-profile
    left `steward` reachable. That profile HAS SINCE BEEN REMOVED (2026-09-26), so
    the example is historical — it ingested external GitHub PR content and could
    publish `gh` comments, so an injected PR body could have read queued-message
    previews out through a comment, or silently cancelled the owner's alerts.
    The finding it illustrates is not historical.
    `interact` (arbitrary browser pages) and `campaign` (external platform
    replies) have the same shape. Iterating PROFILES removes the judgement call,
    and a NEW profile is covered the moment it is added.
    """
    queue_controls = {
        "mcp__genesis-outreach__outreach_pending",
        "mcp__genesis-outreach__outreach_cancel",
    }
    gaps = {
        profile: sorted(queue_controls - set(denied))
        for profile, denied in PROFILES.items()
        if queue_controls - set(denied)
    }
    assert not gaps, (
        "background profile(s) can reach the pending-queue controls: "
        f"{gaps}. Add _NO_OUTREACH_QUEUE_CONTROL to each."
    )


# --- open questions: owner authority everywhere, reads off external profiles ---


def test_open_question_tool_scope_by_profile_origin():
    """Derived from the classification, not a hand list: EVERY shipped profile
    denies the owner-authority tools (resolve / block); every external-ingesting
    profile also denies the private-text read; the untrusted-inbound perimeter
    also denies raising one (attacker text in the owner's queue)."""
    from genesis.cc.direct_session import _PROFILE_ORIGIN

    authority = {"mcp__genesis-health__open_question_resolve", "mcp__genesis-health__open_question_block"}
    reads = {"mcp__genesis-health__open_question_list"}
    raise_ = {"mcp__genesis-health__open_question_raise"}
    perimeter = {"community-responder", "mail"}
    gaps = {}
    for name in _SHIPPED_PROFILE_NAMES:
        denied = set(PROFILES[name])
        want = set(authority)
        if _PROFILE_ORIGIN.get(name) == "external_untrusted":
            want |= reads
        if name in perimeter:
            want |= reads | raise_
        if name == "observe":
            want |= raise_  # read-only: it writes no question rows either
        if missing := want - denied:
            gaps[name] = sorted(missing)
    assert not gaps, f"profile(s) can reach open-question tools they must not: {gaps}"
    assert "mcp__genesis-health__open_question_raise" not in PROFILES["research"], (
        "a working background session may still park a fork"
    )


def test_open_question_authority_is_universal_so_overlay_profiles_inherit_it():
    """Install-local overlay profiles build their deny list from
    universal_disallow; the shipped-profile check above cannot see them, so the
    authority tools must live in the universal list itself."""
    from genesis.cc.direct_session import _UNIVERSAL_DISALLOW

    authority = {"mcp__genesis-health__open_question_resolve", "mcp__genesis-health__open_question_block"}
    assert authority <= set(_UNIVERSAL_DISALLOW)


def test_interact_profile_loads_browser_safety_rules():
    """Background browser sessions must see the payment, credential and hand-off
    rules, which live in browser-automation; stealth-browser is behaviour-only."""
    from genesis.cc.direct_session import _PROFILE_SKILLS

    assert {"stealth-browser", "browser-automation"} <= set(_PROFILE_SKILLS["interact"])


def test_explicit_skills_keep_the_interact_safety_rules():
    """An explicit skill list adds to interact's mandatory skills, never replaces them."""
    from genesis.cc.direct_session import DirectSessionRequest, _resolve_skills

    skills = _resolve_skills(
        DirectSessionRequest(prompt="x", profile="interact", skills=["genesis-voice"])
    )
    assert skills[0] == "genesis-voice"
    assert {"stealth-browser", "browser-automation"} <= set(skills)


def test_explicit_skills_keep_web_research():
    from genesis.cc.direct_session import DirectSessionRequest, _resolve_skills

    assert "web-research" in _resolve_skills(
        DirectSessionRequest(prompt="x", profile="research", skills=[])
    )


_EDGE_TRANSCRIPTS = "mcp__genesis-health__edge_transcripts"


def test_edge_transcripts_is_denied_on_every_profile_including_observe():
    """Edge transcript text is owner-private (#4856). observe keeps outbound web
    tools, so read + fetch would carry the text out: no profile may reach it."""
    allowed = {name for name in _SHIPPED_PROFILE_NAMES if _EDGE_TRANSCRIPTS not in PROFILES[name]}
    assert not allowed, sorted(allowed)


def test_edge_transcripts_is_universal_so_overlay_profiles_inherit_it():
    from genesis.cc.direct_session import _UNIVERSAL_DISALLOW

    assert _EDGE_TRANSCRIPTS in _UNIVERSAL_DISALLOW


@pytest.mark.parametrize("profile", list(PROFILES))
def test_edge_transcripts_cannot_be_re_enabled_via_tool_exceptions(profile):
    """A denial that a per-request exception can lift is not a denial."""
    runner = _make_runner()
    req = DirectSessionRequest(
        prompt="t", profile=profile, model=CCModel.SONNET, tool_exceptions=(_EDGE_TRANSCRIPTS,)
    )
    inv = runner._build_invocation(req, "test-session")
    assert _EDGE_TRANSCRIPTS in inv.disallowed_tools


def test_an_overlay_profile_without_the_universal_list_still_denies_edge_transcripts(
    monkeypatch,
):
    """An overlay profile can be registered without _UNIVERSAL_DISALLOW; the deny is
    added whatever the profile lists (review finding)."""
    from genesis.cc import direct_session as ds

    monkeypatch.setitem(PROFILES, "overlay-bare", ["Bash"])
    monkeypatch.setattr(ds, "VALID_PROFILES", frozenset(PROFILES))
    runner = _make_runner()
    req = DirectSessionRequest(prompt="t", profile="overlay-bare", model=CCModel.SONNET)
    inv = runner._build_invocation(req, "test-session")
    assert _EDGE_TRANSCRIPTS in inv.disallowed_tools and "Bash" in inv.disallowed_tools


# --- Protected denies hold on every profile, overlay or shipped -------------
# The deny for these tools must not depend on a profile composing its list
# from _UNIVERSAL_DISALLOW: _build_invocation adds them to the EFFECTIVE
# disallow list whatever the stored profile list contains. Hardcoded tool
# names, so the test is not tautological against the constants it checks.

_PROTECTED_TOOLS = (
    # Entity-merge human gate (_NO_ENTITY_ADJUDICATION_WRITE)
    "mcp__genesis-memory__entity_adjudication_approve",
    "mcp__genesis-memory__entity_adjudication_apply",
    "mcp__genesis-memory__entity_adjudication_reject",
    # Open-question owner authority (_NO_OPEN_QUESTION_AUTHORITY)
    "mcp__genesis-health__open_question_resolve",
    "mcp__genesis-health__open_question_block",
    # Owner-private edge transcripts (_NO_EDGE_TRANSCRIPTS)
    "mcp__genesis-health__edge_transcripts",
    # Recursive spawn
    "mcp__genesis-health__direct_session_run",
    # Pending-queue controls (_NO_OUTREACH_QUEUE_CONTROL): allowed set is empty
    "mcp__genesis-outreach__outreach_pending",
    "mcp__genesis-outreach__outreach_cancel",
)

_MARKETING_TOOLS = (
    "mcp__genesis-outreach__marketing_send",
    "mcp__genesis-outreach__marketing_prospects_list",
)


def test_a_bare_overlay_profile_still_denies_every_protected_tool(overlay_ctx, monkeypatch):
    """Register an overlay through the real add_profile path with a bare
    disallow list (no _UNIVERSAL_DISALLOW composition): every protected
    tool must still land in the effective disallow list."""
    from genesis.cc import direct_session as ds

    overlay_ctx.add_profile("ztest-bare-protected", disallow=["Bash"], addendum="x")
    monkeypatch.setattr(
        ds, "VALID_PROFILES", ds.VALID_PROFILES | {"ztest-bare-protected"}
    )
    runner = _make_runner()
    req = DirectSessionRequest(
        prompt="t", profile="ztest-bare-protected", model=CCModel.SONNET
    )
    inv = runner._build_invocation(req, "test-session")
    denied = set(inv.disallowed_tools)
    missing = [tool for tool in (*_PROTECTED_TOOLS, *_MARKETING_TOOLS) if tool not in denied]
    assert not missing, f"bare overlay profile can reach protected tool(s) {missing}"
    # The overlay's own list is still honoured alongside the protected denies.
    assert "Bash" in denied


def test_a_bare_overlay_cannot_re_enable_protected_tools_via_exceptions(monkeypatch):
    """Same guarantee through the direct-registration route and against
    tool_exceptions: a bare overlay plus exceptions naming every protected
    tool still denies all of them."""
    from genesis.cc import direct_session as ds

    monkeypatch.setitem(PROFILES, "overlay-bare", ["Bash"])
    monkeypatch.setattr(ds, "VALID_PROFILES", frozenset(PROFILES))
    runner = _make_runner()
    req = DirectSessionRequest(
        prompt="t",
        profile="overlay-bare",
        model=CCModel.SONNET,
        tool_exceptions=(*_PROTECTED_TOOLS, *_MARKETING_TOOLS),
    )
    inv = runner._build_invocation(req, "test-session")
    denied = set(inv.disallowed_tools)
    missing = [tool for tool in (*_PROTECTED_TOOLS, *_MARKETING_TOOLS) if tool not in denied]
    assert not missing, f"tool_exceptions re-enabled protected tool(s) {missing}"


@pytest.mark.parametrize("profile", sorted(_SHIPPED_PROFILE_NAMES))
def test_every_shipped_profile_effectively_denies_protected_tools(profile):
    """The effective (invocation) disallow list of every shipped profile
    contains every protected tool; marketing tools are denied everywhere
    except campaign, their one intended caller."""
    runner = _make_runner()
    req = DirectSessionRequest(prompt="t", profile=profile, model=CCModel.SONNET)
    inv = runner._build_invocation(req, "test-session")
    denied = set(inv.disallowed_tools)
    missing = [tool for tool in _PROTECTED_TOOLS if tool not in denied]
    assert not missing, f"{profile} can reach protected tool(s) {missing}"
    if profile == "campaign":
        assert not [tool for tool in _MARKETING_TOOLS if tool in denied], (
            "campaign is the intended marketing caller and must keep the tools"
        )
    else:
        missing_marketing = [tool for tool in _MARKETING_TOOLS if tool not in denied]
        assert not missing_marketing, (
            f"{profile} can reach marketing tool(s) {missing_marketing}"
        )


# --- Peer-turn sessions (#5502) -------------------------------------------------
# A managed request is a turn an enrolled peer's message started. It must not
# reach owner-authority control tools; owner and ego dispatches keep them.


def _peer_turn_request(profile: str, *, owner_relay: bool = False) -> DirectSessionRequest:
    """A request shaped exactly as ConversationService._admit builds one."""
    return DirectSessionRequest(
        prompt="t",
        profile=profile,
        model=CCModel.SONNET,
        managed=True,
        source_tag="agent_api",
        caller_context="agent_api:00000000-0000-4000-8000-000000000001",
        notify=False,
        owner_relay=owner_relay,
    )


def test_peer_turn_lists_are_the_owner_approved_sets():
    from genesis.cc.direct_session import _NO_PEER_TURN_CONTROL, _NO_PEER_TURN_RULINGS

    assert len(_NO_PEER_TURN_CONTROL) == len(set(_NO_PEER_TURN_CONTROL)) == 17
    assert _NO_PEER_TURN_RULINGS == ["mcp__genesis-health__ego_decision"]


async def test_every_peer_turn_tool_name_is_a_registered_tool():
    """A misspelled name denies nothing, silently: each must exist on its server."""
    import importlib

    from genesis.cc.direct_session import _NO_PEER_TURN_CONTROL, _NO_PEER_TURN_RULINGS

    servers = {
        "genesis-health": "genesis.mcp.health_mcp",
        "genesis-memory": "genesis.mcp.memory_mcp",
    }
    registered: dict[str, set[str]] = {}
    for server, module in servers.items():
        mcp = importlib.import_module(module).mcp
        registered[server] = {tool.name for tool in await mcp.list_tools()}
    missing = []
    for name in _NO_PEER_TURN_CONTROL + _NO_PEER_TURN_RULINGS:
        _, server, tool = name.split("__", 2)
        if tool not in registered.get(server, set()):
            missing.append(name)
    assert not missing, missing


@pytest.mark.parametrize("profile", ["interact", "observe"])
@pytest.mark.parametrize("owner_relay", [False, True])
def test_peer_turn_sessions_deny_every_control_tool(profile, owner_relay):
    from genesis.cc.direct_session import _NO_PEER_TURN_CONTROL

    inv = _make_runner()._build_invocation(
        _peer_turn_request(profile, owner_relay=owner_relay), "test-session"
    )
    missing = [t for t in _NO_PEER_TURN_CONTROL if t not in inv.disallowed_tools]
    assert not missing, missing


@pytest.mark.parametrize("profile", ["interact", "observe"])
def test_peer_turn_without_owner_relay_cannot_record_rulings(profile):
    from genesis.cc.direct_session import _NO_PEER_TURN_RULINGS

    inv = _make_runner()._build_invocation(_peer_turn_request(profile), "test-session")
    assert set(_NO_PEER_TURN_RULINGS) <= set(inv.disallowed_tools)


def test_peer_turn_with_owner_relay_can_record_rulings():
    """A decision the owner makes through a relaying peer is recordable as a ruling."""
    from genesis.cc.direct_session import _NO_PEER_TURN_RULINGS

    inv = _make_runner()._build_invocation(
        _peer_turn_request("interact", owner_relay=True), "test-session"
    )
    assert not set(_NO_PEER_TURN_RULINGS) & set(inv.disallowed_tools)


def test_owner_and_ego_dispatches_keep_the_control_tools():
    """The deny is keyed on peer turns only: an ordinary interact dispatch keeps them."""
    from genesis.cc.direct_session import _NO_PEER_TURN_CONTROL, _NO_PEER_TURN_RULINGS

    req = DirectSessionRequest(prompt="t", profile="interact", model=CCModel.SONNET)
    inv = _make_runner()._build_invocation(req, "test-session")
    leaked = set(_NO_PEER_TURN_CONTROL + _NO_PEER_TURN_RULINGS) & set(inv.disallowed_tools)
    assert not leaked, sorted(leaked)
