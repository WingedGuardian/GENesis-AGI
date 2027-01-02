"""The owner-relay helpers in peers/relay.py, directly."""

from uuid import uuid4

import aiosqlite
import pytest

from genesis.peers import relay


def test_framing_without_the_grant_keeps_the_authority_line():
    text = relay.framing(False, "interact", can_interact=True)
    assert text == relay.AUTHORITY_LINE + " " + relay.LOOKUP_RULE


@pytest.mark.parametrize(
    ("profile", "can_interact", "extra"),
    [
        ("interact", True, None),
        ("observe", True, relay.OBSERVE_RESEND),
        ("observe", False, relay.OBSERVE_NO_ACTION),
    ],
)
def test_framing_with_the_grant(profile, can_interact, extra):
    text = relay.framing(True, profile, can_interact=can_interact)
    assert text.startswith(relay.RELAY_FRAMING) and text.endswith(relay.LOOKUP_RULE)
    assert relay.AUTHORITY_LINE not in text
    for sentence in (relay.OBSERVE_RESEND, relay.OBSERVE_NO_ACTION):
        assert (sentence in text) is (sentence == extra)


def test_acting_skips_read_only_tools_and_keeps_unlisted_ones():
    names = [
        "Read",
        "mcp__genesis-memory__memory_recall",
        "mcp__genesis-outreach__outreach_send",
        "mcp__other__memory_recall",
        "write__Read",
    ]
    assert relay.acting(names) == ["Read", "memory_recall", "outreach_send"]
    assert relay.acting(None) == []


def test_reads_and_genesis_notes_are_not_acting():
    """Reads, harness lookups and Genesis noting an observation do not alert the
    owner; a shell, a skill, a sub-agent, a file write, or rewriting a learned
    procedure or a memory does (#5197; owner, 2027-01-01)."""
    quiet = [
        "ListAgents",
        "mcp__genesis-health__direct_session_list",
        "mcp__genesis-health__follow_up_list",
        "mcp__genesis-health__settings_list",
        "mcp__genesis-health__update_history_recent",
        "mcp__genesis-health__edge_transcripts",
        "mcp__genesis-memory__observation_write",
    ]
    assert relay.acting(quiet) == []
    # A read-only name counts only on the four classified servers.
    assert relay.acting(["mcp__genesis-plugin__follow_up_list"]) == ["follow_up_list"]
    loud = [
        "Monitor",
        "Skill",
        "Agent",
        "Write",
        "mcp__genesis-memory__reference_store",
        "mcp__genesis-memory__procedure_store",
        "mcp__genesis-memory__memory_store",
    ]
    assert relay.acting(quiet + loud) == [
        "Agent",
        "Monitor",
        "Skill",
        "Write",
        "memory_store",
        "procedure_store",
        "reference_store",
    ]
    # Anything but a (name, action) pair is judged as a bare name, never a crash.
    assert relay.acting([("mcp__genesis-health__follow_up_list", "list", "x")]) != []


def test_a_ruling_lookup_is_read_only_but_recording_one_acts():
    """ego_decision both lists and records rulings, so the call's action decides
    (#5197). Anything but the exact action "list" on the Genesis tool acts,
    including a bare name, which is all the capped stored summary holds."""
    ego = "mcp__genesis-health__ego_decision"
    assert relay.acting([(ego, "list")]) == []
    for call in [
        (ego, "record"),
        (ego, "supersede"),
        (ego, "List"),
        (ego, None),
        (ego, ["list"]),
        ego,
        ("mcp__othersrv__ego_decision", "list"),
        ("mcp__genesis-plugin__ego_decision", "list"),
        ("mcp__genesis-memory__ego_decision", "list"),
        ("mcp__genesis-health__ego_decision__x", "list"),
    ]:
        assert relay.acting([call]) == [
            str(call[0] if isinstance(call, tuple) else call).rsplit("__", 1)[-1]
        ], call


# Genesis MCP tools that act: they write state the owner would want to hear
# about, send or upload, spawn, change settings, click, or run a model job. A
# read tool's own upkeep (a cache refresh, table setup, recall's internal model
# calls) does not count, and neither does Genesis noting an observation
# (observation_write), which is listed read-only. procedure_store and
# memory_store act: they can overwrite a learned procedure or retire a memory. Listed deliberately so a new tool must be classified here or as
# read-only (#5197); acting() still alerts on any tool missing from the
# read-only set, so an unclassified tool is never silent.
_GENESIS_ACTING = frozenset(
    {
        # genesis-health
        "board_promote", "browser_clear_domain", "browser_click", "browser_collaborate",
        "browser_fill", "browser_fill_card", "browser_navigate", "browser_press_key",
        "browser_run_js", "browser_upload", "campaign_create", "campaign_pause",
        "campaign_resume", "campaign_trigger", "campaign_update",
        "cognitive_modification_rollback", "contributor_issue_propose", "deliberate",
        "direct_session_run", "ego_decision", "ego_directive", "ego_focus_reset",
        "ego_goal_create", "ego_goal_progress", "ego_goal_update", "ego_proposal_resolve",
        "evo_run", "experiment_run", "follow_up_create", "follow_up_update",
        "intake_complete", "module_call", "open_question_block", "open_question_raise",
        "open_question_resolve", "pr_verification_close", "reflex_signal_resolve",
        "session_address", "session_charter_update", "session_config",
        "session_ledger_add", "session_ledger_update", "settings_update",
        "skill_replay_run", "task_control", "task_submit", "web_agent", "zero_drop_ack",
        # genesis-memory
        "bookmark_shelve", "bookmark_unshelve", "document_delete", "document_index",
        "document_query", "entity_adjudication_apply", "entity_adjudication_approve",
        "entity_adjudication_reject", "knowledge_ingest", "knowledge_ingest_batch",
        "knowledge_ingest_source", "memory_extract", "memory_store", "memory_supersede", "procedure_store",
        "memory_synthesize", "observation_resolve", "reference_delete", "reference_store",
        "resume_review",
        # genesis-outreach (outreach_preferences also sets)
        "agent_send", "marketing_send", "outreach_cancel", "outreach_engagement",
        "outreach_poll", "outreach_preferences", "outreach_send", "outreach_send_and_wait",
        "provision_disk_io_limits", "provision_grow", "provision_vzdump",
        # genesis-recon (recon_config also updates; the check stores findings)
        "recon_cc_update_check", "recon_config", "recon_run_github_discovery",
        "recon_run_github_discovery_job", "recon_run_model_intelligence",
        "recon_run_skill_scan", "recon_store_finding", "recon_triage",
    }
)  # fmt: skip
_GENESIS_SERVERS = (
    "genesis.mcp.health",
    "genesis.mcp.memory",
    "genesis.mcp.outreach_mcp",
    "genesis.mcp.recon_mcp",
)


def test_every_genesis_mcp_tool_is_classified_read_only_or_acting():
    """A new Genesis MCP tool fails here until it is classified (#5197). The
    same registry read as tests/test_cc/test_reflection_tool_scope.py."""
    from genesis.cc.session_config import _registered_mcp_tool_names

    live = {name for mod in _GENESIS_SERVERS for name in _registered_mcp_tool_names(mod)}
    assert live, "the registry read found no tools"
    read_only = relay._GENESIS_READ_ONLY
    assert not read_only & _GENESIS_ACTING
    assert sorted(live - read_only - _GENESIS_ACTING) == [], "classify the new tool"
    assert sorted((read_only | _GENESIS_ACTING) - live) == [], "stale entry"
    assert {k.rsplit("__", 1)[-1] for k in relay._READ_ACTIONS} <= _GENESIS_ACTING, (
        "a per-call read rule needs an acting tool"
    )


def test_quoted_caps_and_flattens_the_summary():
    assert relay.quoted(None) == "No summary recorded."
    assert relay.quoted("  one\n two ") == 'Session said: "one two"'
    long = relay.quoted("x" * 500)
    assert len(long) == len('Session said: ""') + relay.SUMMARY_CHARS and long.endswith('..."')


def test_notice_id_is_fixed_per_session():
    sid = str(uuid4())
    assert relay.notice_id(sid) == relay.notice_id(sid) != relay.notice_id(str(uuid4()))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("decision", "granted"), [("allow", True), ("ask", False), ("deny", False), (None, False)]
)
async def test_granted_reads_only_an_allow(decision, granted):
    async with aiosqlite.connect(":memory:") as db:
        await db.execute(
            "CREATE TABLE peer_grants (peer_id TEXT, capability TEXT, decision TEXT, "
            "PRIMARY KEY (peer_id, capability))"
        )
        await db.execute("INSERT INTO peer_grants VALUES ('alpha', 'conversation', 'allow')")
        if decision:
            await db.execute(
                "INSERT INTO peer_grants VALUES ('alpha', 'owner_relay', ?)", (decision,)
            )
        assert await relay.granted(db, {"peer_id": "alpha"}) is granted


# Tools a reflection may call as reads that still alert the owner after a relay:
# the two lists ask different questions ("writes no state" and "does the owner
# need to hear of it"). document_query uploads a local file for indexing.
_REFLECTION_READS_THAT_ACT = frozenset({"document_query"})


def test_the_reflection_read_list_and_the_relay_list_agree_or_say_why():
    """Each reflection or research read is a relay read unless listed above, so
    the two hand-kept lists cannot drift apart unnoticed (#5197 review)."""
    from genesis.cc.session_config import _REFLECTION_READ_MCP, _RESEARCH_RECON_READ_MCP

    reads = set(_REFLECTION_READ_MCP) | set(_RESEARCH_RECON_READ_MCP)
    assert reads >= _REFLECTION_READS_THAT_ACT, "stale exception"
    assert _REFLECTION_READS_THAT_ACT <= _GENESIS_ACTING
    assert sorted(reads - relay._GENESIS_READ_ONLY - _REFLECTION_READS_THAT_ACT) == []
