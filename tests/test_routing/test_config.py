"""Tests for routing config loader."""

from __future__ import annotations

from pathlib import Path

import pytest

from genesis.routing.config import load_config, load_config_from_string

MINIMAL_YAML = """\
providers:
  local:
    type: ollama
    model: qwen2.5:3b
    free: true
    open_duration_s: 60

call_sites:
  triage:
    chain: [local]

retry:
  default:
    max_retries: 2
    base_delay_ms: 100
    max_delay_ms: 1000
"""


def test_load_minimal():
    cfg = load_config_from_string(MINIMAL_YAML)
    assert "local" in cfg.providers
    assert cfg.providers["local"].is_free is True
    assert "triage" in cfg.call_sites
    assert cfg.call_sites["triage"].chain == ["local"]
    assert cfg.retry_profiles["default"].max_retries == 2


def test_missing_provider_in_chain():
    bad = """\
providers:
  local:
    type: ollama
    model: m
    free: true
call_sites:
  x:
    chain: [local, ghost]
"""
    with pytest.raises(ValueError, match="unknown provider 'ghost'"):
        load_config_from_string(bad)


def test_missing_retry_profile():
    bad = """\
providers:
  local:
    type: ollama
    model: m
    free: true
call_sites:
  x:
    chain: [local]
    retry_profile: nope
"""
    with pytest.raises(ValueError, match="unknown retry profile 'nope'"):
        load_config_from_string(bad)


def test_default_retry_created_when_missing():
    cfg = load_config_from_string("""\
providers:
  a:
    type: t
    model: m
    free: true
call_sites:
  s:
    chain: [a]
""")
    assert "default" in cfg.retry_profiles


def test_env_placeholders_expand(monkeypatch):
    monkeypatch.setenv("OLLAMA_URL", "http://example-ollama:11434")
    cfg = load_config_from_string("""\
providers:
  local:
    type: ollama
    model: qwen2.5:3b
    base_url: ${OLLAMA_URL:-http://localhost:11434}
    free: true
call_sites:
  triage:
    chain: [local]
""")
    assert cfg.providers["local"].base_url == "http://example-ollama:11434"


def test_env_placeholder_default_used_when_unset(monkeypatch):
    monkeypatch.delenv("OLLAMA_URL", raising=False)
    cfg = load_config_from_string("""\
providers:
  local:
    type: ollama
    model: qwen2.5:3b
    base_url: ${OLLAMA_URL:-http://localhost:11434}
    free: true
call_sites:
  triage:
    chain: [local]
""")
    assert cfg.providers["local"].base_url == "http://localhost:11434"


def test_load_full_yaml(monkeypatch):
    # Ensure deterministic env for provider gating
    monkeypatch.setenv("GENESIS_ENABLE_OLLAMA", "true")
    monkeypatch.setenv("GENESIS_ENABLE_LM_STUDIO", "false")

    path = Path(__file__).resolve().parents[2] / "config" / "model_routing.yaml"
    cfg = load_config(path)
    # lmstudio-30b, github-o3mini, deepseek-chat disabled → 28 enabled
    # (cerebras disabled 2026-06 — reasoning-only models incompatible;
    # openrouter-deepseek-r1 removed entirely 2026-05-24;
    # nvidia-nim-deepseek + nvidia-nim-kimi added 2026-05-25)
    # 2026-06-23: 28 → 29 after groq-oss-120b added (free reasoning option,
    # not yet wired into any chain).
    # 2026-06-23 (WS2b): 29 → 28 after removing expired openrouter-trinity-free.
    # 2026-08-07: 28 → 26 after removing the redundant groq-oss-120b GROUNDWORK
    # alias (groq-free now serves gpt-oss-120b post-migration) + the dead,
    # unwired openrouter-qwen3coder (delisted qwen/qwen3-coder:free slug).
    # 2026-08-19: 26 → 25 after removing dead nvidia-nim-kimi (moonshotai/kimi-k2.6
    # 404-for-account on NIM); nvidia-nim-deepseek repointed v4-pro → v4-flash-0731.
    # 2026-09-05: 25 -> 26 with mistral-medium-free — the in-family rung
    # directly below Large (presumptive free tier; see model_routing.yaml).
    # 2026-10-07: 26 -> 28 with deepseek-flash (DeepSeek's own API, replacing the
    # never-answering nvidia-nim-deepseek in every chain; the NIM block stays,
    # unchained) and gemini-free-latest (the gemini-flash-latest alias).
    # 2026-12-18: 28 -> 38 with groq-qwen-free (second Groq 100-RPD bucket),
    # mistral-5-nano / mistral-5-flash (opt-in paid), and 7 live-probed free
    # NVIDIA NIM fallback providers (qwen4, nemotron-ultra, nemotron-super-vl,
    # nemotron-lightning, inkling-mini, inkling-small, poolside-laguna-xs).
    # 2026-12-22: 38 -> 39 with gemini-helium (the inbox second opinion, #2802).
    # 2026-12-30: 39 -> 40 with groq-oss20b-free (the observer's Groq lane).
    assert len(cfg.providers) == 40
    assert "deepseek-flash" in cfg.providers and "gemini-free-latest" in cfg.providers
    assert "gemini-helium" in cfg.providers
    # The direct route is priced at DeepSeek's own rate, never the OpenRouter
    # profile's (a cost fallback would under-record it ~4-9x).
    import yaml

    profiles = yaml.safe_load(
        (Path(__file__).resolve().parents[2] / "config" / "model_profiles.yaml").read_text()
    )["profiles"]
    direct = profiles[cfg.providers["deepseek-flash"].profile]
    assert (direct["cost_per_mtok_in"], direct["cost_per_mtok_out"]) == (0.30, 1.20)
    assert not any("nvidia-nim-deepseek" in site.chain for site in cfg.call_sites.values()), (
        "NIM DeepSeek never answers on NVIDIA's side (2026-10-07); keep it out of chains"
    )
    assert "lmstudio-30b" not in cfg.providers
    assert "github-o3mini" not in cfg.providers
    assert "openrouter-deepseek-r1" not in cfg.providers  # removed from config
    assert "groq-oss-120b" not in cfg.providers  # removed 2026-08-07 (redundant w/ groq-free)
    assert "openrouter-qwen3coder" not in cfg.providers  # removed 2026-08-07 (dead slug, unwired)
    # Call sites evolve — assert actual count matches config, and lock in
    # a few load-bearing ids rather than chasing the total on every edit.
    # 2026-05-10: 44 → 43 after net change (judge added by #304, 2_triage +
    # 7_task_retrospective removed by this PR).
    # 2026-05-12: 43 → 44 after 44_task_premortem added by #334.
    # 2026-05-14: 44 → 45 after 45_intelligence_intake added by #349.
    # 2026-05-15: 45 → 46 after dream_cycle_synthesis added by #359.
    # 2026-05-22: 46 → 47 after models_md_synthesis added by #410.
    # 2026-05-23: 47 → 48 after 40_ego_focus_selection added by #420.
    # 2026-05-23: 48 → 49 after voice_conversation added by #422.
    # 2026-05-24: 49 → 48 after models_md_synthesis removed (converted to CC session dispatch).
    # 2026-05-29: 48 → 49 after dream_cycle_entity_check added (Sprint 2).
    # 2026-06-06: 49 → 51 after dream_cycle_synthesis_challenge + dream_cycle_entity_challenge (immune system PR).
    # 2026-06-20: 51 → 52 after crag_grade added (W-CRAG selective corrective retrieval, PR #711).
    # 2026-06-30: 52 → 53 after 38a_procedure_novelty_llm added (C2b cross-type procedure dedup).
    # 2026-07-01: 53 → 54 after attention_salience added (PR3b L1.5 salience gate).
    # 2026-07-10: 54 → 55 after ambient_arbiter added (WS-C arbiter neural-monitor registration).
    # 2026-07-12: 55 → 56 after 46_infra_annotation added (infrastructure body-schema annotations).
    # 2026-07-13: 56 → 54 after removing orphaned legacy ego sites 7_ego_cycle
    # + 8_ego_compaction (superseded by 7_user/7_genesis_ego_cycle + ephemeral
    # compaction in #26; their model_routing.yaml entries were never cleaned up).
    # 2026-07-14: 54 → 55 after ambient_ledger_extractor added (session-manager
    # PR-3 shadow extractor neural-monitor registration).
    # 2026-07-15: 55 → 56 after wing_backfill added (one-shot legacy wing backfill).
    # 2026-07-16: 56 → 57 after repo_pulse added (session-manager PR-4a fuzzy
    # matcher neural-monitor registration).
    # 2026-07-17: 57 → 59 after entity_adjudication + entity_adjudication_challenge
    # added (entity-node merge-vs-distinct drainer).
    # 2026-08-07: 59 → 60 after 41_reflection_json_salvage added (deep-reflection
    # prose-output salvage retry).
    # 2026-09-15: 61 → 63 after desk_primary + desk_fast added (the desktop
    # assistant's two lanes behind /v1/desk/chat/completions — capable for
    # control-tag turns, fast for turns composed during a live call).
    # 2026-12-02: 63 → 66 after resume_done_judge_a / _judge_b / _auditor added
    # (the /resume done-marker classifier; headless CC, repo_pulse shape).
    # 2026-12-07: 66 → 67 after correction_classify added (learned-rules capture).
    # 2026-12-22: 67 → 68 after inbox_second_opinion added (#2802).
    assert len(cfg.call_sites) == 68
    assert "correction_classify" in cfg.call_sites
    assert "inbox_second_opinion" in cfg.call_sites
    for site in ("resume_done_judge_a", "resume_done_judge_b", "resume_done_auditor"):
        # Session excerpts go only to Anthropic via headless CC: no API chain.
        assert cfg.call_sites[site].dispatch == "cli"
        assert cfg.call_sites[site].chain == []
        assert cfg.call_sites[site].never_pays is True
    assert "dream_cycle_relationship_classify" in cfg.call_sites  # MW-2 classifier (2026-08-10)
    assert "desk_primary" in cfg.call_sites  # desktop assistant, capable lane (2026-09-15)
    assert "desk_fast" in cfg.call_sites  # desktop assistant, fast phone lane (2026-09-15)
    assert "41_reflection_json_salvage" in cfg.call_sites  # deep-reflection salvage (2026-08-07)
    assert cfg.call_sites["repo_pulse"].dispatch == "cli"
    assert cfg.call_sites["repo_pulse"].chain == []
    assert cfg.call_sites["repo_pulse"].never_pays is True
    assert "wing_backfill" in cfg.call_sites  # legacy wing backfill (2026-07-15)
    assert "crag_grade" in cfg.call_sites  # W-CRAG runtime grader (2026-06-20)
    assert "38a_procedure_novelty_llm" in cfg.call_sites  # C2b cross-type dedup (2026-06-30)
    assert "attention_salience" in cfg.call_sites  # PR3b L1.5 salience gate (2026-07-01)
    assert "46_infra_annotation" in cfg.call_sites  # body-schema annotations (2026-07-12)
    # ambient_arbiter: display-only cli site — the detached ambient worker spawns
    # CC directly (model pinned in session_awareness/arbiter.py); empty chain BY
    # DESIGN (no API fallback). First empty-chain cli site — lock the shape.
    assert cfg.call_sites["ambient_arbiter"].dispatch == "cli"
    assert cfg.call_sites["ambient_arbiter"].chain == []
    assert cfg.call_sites["ambient_arbiter"].never_pays is True
    # ambient_ledger_extractor: same shape (empty-chain cli, shadow-only —
    # session-manager PR-3); the detached ledger shadow worker spawns CC
    # directly (model pinned in session_awareness/ledger_extractor.py).
    assert cfg.call_sites["ambient_ledger_extractor"].dispatch == "cli"
    assert cfg.call_sites["ambient_ledger_extractor"].chain == []
    assert cfg.call_sites["ambient_ledger_extractor"].never_pays is True
    assert "models_md_synthesis" not in cfg.call_sites  # removed 2026-05-24
    assert "2_triage" not in cfg.call_sites  # removed 2026-05-10
    assert (
        "7_task_retrospective" not in cfg.call_sites
    )  # removed 2026-05-10 (duplicate; live one is 43_task_retrospective)
    assert "7_ego_cycle" not in cfg.call_sites  # removed 2026-07-13 (→ 7_user/7_genesis_ego_cycle)
    assert (
        "8_ego_compaction" not in cfg.call_sites
    )  # removed 2026-07-13 (ego went ephemeral; no LLM compaction)
    assert "background" in cfg.retry_profiles
    assert cfg.call_sites["12_surplus_brainstorm"].never_pays is True
    assert cfg.call_sites["5_deep_reflection"].default_paid is True
    assert cfg.call_sites["36_code_auditor"].never_pays is False
    assert cfg.call_sites["37_infrastructure_monitor"].default_paid is True
    # Owner-selected interim order: Flash direct, Flash gateway, then Pro.
    # This preference is not evidence of equivalent grading quality.
    assert cfg.call_sites["judge"].chain == [
        "deepseek-flash",
        "openrouter-deepseek-flash",
        "openrouter-deepseek-v4",
    ]
    assert cfg.call_sites["judge"].default_paid is True
    assert cfg.call_sites["judge"].dispatch == "api"

    # Phase 6 learning call sites
    assert cfg.call_sites["29_retrospective_triage"].chain == [
        "groq-free",
        "groq-qwen-free",
        "mistral-large-free",
        "mistral-medium-free",
        "openrouter-nemo",
    ]
    assert cfg.call_sites["30_triage_calibration"].default_paid is True
    # lmstudio-30b filtered out; the Mistral family rungs remain (Large, then
    # Medium directly below it — the in-family fallback added 2026-09-05).
    assert cfg.call_sites["30_triage_calibration"].chain == [
        "mistral-large-free",
        "mistral-medium-free",
    ]
    assert cfg.call_sites["31_outcome_classification"].chain == [
        "glm",
        "mistral-large-free",
        "mistral-medium-free",
    ]

    # mistral-large-free provider (consolidated from mistral-free + mistral-large).
    #
    # `free: true` since 2026-09-07, reverting a one-day `false`. The flag answers
    # MARGINAL COST ("does a successful call add to the bill?") and nothing else —
    # every consumer reads it that way (litellm_delegate sets cost=0.0 on it,
    # router.py's budget gate, _filter_chain's never_pays filter). Mistral's tier
    # is $0 per call under its rate limits, and the 403 tier_not_allowed this
    # account gets is an ENTITLEMENT refusal, so it costs no MONEY — the call
    # DOES happen and fails, on the three never_pays sites `free: true` re-admits
    # Large to. (An earlier draft said "costs nothing precisely because the call
    # never happens". That sentence was retracted in model_routing.yaml by this
    # same change and left standing here — the copy outliving its correction,
    # which is the instance-patching signature this PR is otherwise about.)
    # Entitlement now lives in the profile's `entitlement:` block, where it can
    # be stated without corrupting the budget.
    ml = cfg.providers["mistral-large-free"]
    assert ml.is_free is True
    assert ml.model_id == "mistral-large-latest"

    # Daily budgets (2026-09): groq ships both caps, each in Groq's OWN unit
    # (tpd measured from Groq's 429 text, rpd from its documented free tier);
    # gemini deliberately ships NEITHER (its per-day cap is inferred, not
    # proven). Pinning both directions keeps a wrong shipped cap loud.
    gq = cfg.providers["groq-free"]
    assert gq.rpd_limit == 100
    assert gq.tpd_limit == 200000
    gm = cfg.providers["gemini-free"]
    assert gm.rpd_limit is None
    assert gm.tpd_limit is None

    # groq-free provider — MIGRATED 2026-08-06: Groq deprecated
    # llama-3.3-70b-versatile (shutdown 2026-08-16) → openai/gpt-oss-120b, its
    # recommended free-tier replacement. The alias name is kept deliberately so
    # all 32 call-site chains + 8 code refs resolve the repoint in place.
    # reasoning_effort=low caps reasoning-token volume under the free-tier TPM
    # ceiling; no reasoning-suppression param is needed (Groq returns reasoning
    # in a separate field, so content stays clean JSON — benchmarked 10/10).
    gf = cfg.providers["groq-free"]
    assert gf.is_free is True
    assert gf.provider_type == "groq"
    assert gf.model_id == "openai/gpt-oss-120b"
    assert gf.profile == "gpt-oss-120b"
    assert gf.params == {"extra_body": {"reasoning_effort": "low"}}

    # openrouter-free provider — REPOINTED 2026-08-07 off the bare (paid)
    # qwen/qwen-2.5-72b-instruct slug (flagged free:true but bills at OpenRouter)
    # to a curated OpenRouter :free pool: gemma-4-26b-a4b primary +
    # nemotron-3-super-120b failover via extra_body.models. Both :free ⇒ $0.
    orf = cfg.providers["openrouter-free"]
    assert orf.is_free is True
    assert orf.provider_type == "openrouter"
    assert orf.model_id == "google/gemma-4-26b-a4b-it:free"
    assert orf.model_id.endswith(":free")  # the mislabel guard must pass on it
    assert orf.profile == "gemma-4-26b"
    assert orf.params == {
        "extra_body": {
            "models": [
                "google/gemma-4-26b-a4b-it:free",
                "~recursive/flint-latest:free",
            ]
        }
    }
    # The shipped config must be clean per the mislabel guard — no OpenRouter
    # free-flagged provider pointing at a paid (non-:free) slug. Regression lock:
    # reintroducing the openrouter-free bug (or a paid slug in a curated pool)
    # fails here.
    from genesis.routing.config import _detect_mislabeled_free_openrouter

    assert _detect_mislabeled_free_openrouter(cfg.providers) == []


def test_retry_profiles_under_watchdog_threshold():
    """Every shipped retry profile must set max_total_s BELOW the watchdog's 900s
    scheduler-heartbeat zombie threshold.

    A background route_call that outlives 900s lets the surplus heartbeat go
    stale and the watchdog restarts the whole server (2026-07 outage: background
    was 1800s = 2x the threshold, so a single stalled dispatch kept re-killing
    the server ~25x/day). An omitted key parses to None (uncapped) and fails the
    ``is not None`` check too — an uncapped profile is exactly the footgun. Keep
    in lockstep with autonomy/watchdog.py _check_scheduler_heartbeats (900s).
    """
    watchdog_zombie_threshold_s = 900
    path = Path(__file__).resolve().parents[2] / "config" / "model_routing.yaml"
    cfg = load_config(path, check_api_keys=False)
    assert cfg.retry_profiles, "no retry profiles parsed"
    for name, rp in cfg.retry_profiles.items():
        assert rp.max_total_s is not None, (
            f"retry profile {name!r} has no max_total_s — an uncapped background "
            f"chain-walk can outlive the 900s watchdog zombie threshold"
        )
        assert rp.max_total_s < watchdog_zombie_threshold_s, (
            f"retry profile {name!r} max_total_s={rp.max_total_s} must stay under "
            f"the {watchdog_zombie_threshold_s}s watchdog zombie threshold"
        )


def test_provider_enabled_default():
    """Providers without explicit enabled field default to enabled."""
    cfg = load_config_from_string(MINIMAL_YAML)
    assert cfg.providers["local"].enabled is True


def test_provider_enabled_false_excludes():
    """Providers with enabled: false are excluded from config."""
    cfg = load_config_from_string("""\
providers:
  active:
    type: ollama
    model: m
    free: true
  disabled:
    type: ollama
    model: m
    free: true
    enabled: false
call_sites:
  s:
    chain: [active, disabled]
""")
    assert "active" in cfg.providers
    assert "disabled" not in cfg.providers
    assert cfg.call_sites["s"].chain == ["active"]


def test_provider_enabled_string_parsing():
    """Enabled field parses string values from env var expansion."""
    for false_val in ["false", "False", "0", "no", "off", ""]:
        cfg = load_config_from_string(f"""\
providers:
  p:
    type: t
    model: m
    free: true
    enabled: "{false_val}"
call_sites:
  s:
    chain: [p]
""")
        assert "p" not in cfg.providers, f"'{false_val}' should disable provider"

    for true_val in ["true", "True", "1", "yes", "on"]:
        cfg = load_config_from_string(f"""\
providers:
  p:
    type: t
    model: m
    free: true
    enabled: "{true_val}"
call_sites:
  s:
    chain: [p]
""")
        assert "p" in cfg.providers, f"'{true_val}' should enable provider"


def test_provider_enabled_env_var(monkeypatch):
    """Enabled field works with env var expansion."""
    monkeypatch.setenv("MY_TOGGLE", "false")
    cfg = load_config_from_string("""\
providers:
  gated:
    type: t
    model: m
    free: true
    enabled: ${MY_TOGGLE:-true}
  always:
    type: t
    model: m
    free: true
call_sites:
  s:
    chain: [gated, always]
""")
    assert "gated" not in cfg.providers
    assert "always" in cfg.providers
    assert cfg.call_sites["s"].chain == ["always"]


def test_all_providers_disabled_skips_call_site():
    """Call site with all providers disabled is dropped with warning."""
    cfg = load_config_from_string("""\
providers:
  only:
    type: t
    model: m
    free: true
    enabled: false
call_sites:
  dead:
    chain: [only]
  alive:
    chain: [only]
""")
    assert "dead" not in cfg.call_sites
    assert "alive" not in cfg.call_sites


# ---------------------------------------------------------------------------
# Keyless providers stay registered as down (2026-05-10).
# ---------------------------------------------------------------------------


def test_keyless_provider_stays_registered_as_down(monkeypatch):
    """A provider whose API key env var is unset must stay in cfg.providers
    with has_api_key=False, NOT get filtered out at load time. The call
    site that references it must also remain visible in cfg.call_sites
    with its full chain intact.

    This is the normal install state for partial API-key configuration —
    the router treats keyless providers as down (same as a tripped CB),
    and the snapshot surfaces them on the neural monitor so the user can
    see what they need to add to enable the call site.
    """
    # Override the conftest autouse patch that forces has_api_key=True.
    # We want the real check to run so we can verify the load-time
    # marking. Local types (ollama) bypass the env check entirely.
    from unittest.mock import patch

    def _real_has_api_key(cfg):
        return cfg.provider_type in {"ollama", "lmstudio"}

    with patch(
        "genesis.observability.snapshots.api_keys.has_api_key",
        side_effect=_real_has_api_key,
    ):
        cfg = load_config_from_string(
            """\
providers:
  keyless:
    type: anthropic
    model: claude-haiku
    free: false
  keyed:
    type: ollama
    model: qwen2.5:3b
    free: true
call_sites:
  site:
    chain: [keyless, keyed]
""",
            check_api_keys=True,
        )

    assert "keyless" in cfg.providers
    assert cfg.providers["keyless"].has_api_key is False
    # Local providers always have keys
    assert cfg.providers["keyed"].has_api_key is True
    # Call site stays visible with full chain
    assert "site" in cfg.call_sites
    assert cfg.call_sites["site"].chain == ["keyless", "keyed"]


def test_mixed_disabled_and_keyless_chain():
    """A chain mixing `enabled: false` (filtered out) + keyless (kept as
    down) must keep the chain reference for the keyless provider while
    dropping the explicitly-disabled one. This is the only regression
    path where the two filters could interact incorrectly.
    """
    from unittest.mock import patch

    def _has_key(cfg):
        return cfg.provider_type == "ollama"

    with patch(
        "genesis.observability.snapshots.api_keys.has_api_key",
        side_effect=_has_key,
    ):
        cfg = load_config_from_string(
            """\
providers:
  off:
    type: anthropic
    model: m
    free: false
    enabled: false
  keyless:
    type: zenmux
    model: m
    free: false
  keyed:
    type: ollama
    model: m
    free: true
call_sites:
  s:
    chain: [off, keyless, keyed]
""",
            check_api_keys=True,
        )

    # `off` is removed from cfg.providers (explicit enabled:false)
    assert "off" not in cfg.providers
    # keyless stays registered with has_api_key=False
    assert cfg.providers["keyless"].has_api_key is False
    assert cfg.providers["keyed"].has_api_key is True
    # Chain has `off` filtered out, keyless preserved
    assert cfg.call_sites["s"].chain == ["keyless", "keyed"]


def test_keyless_chain_preserves_site():
    """When a site's whole chain is keyless, the site stays visible —
    no silent drop. The snapshot will mark it 'disabled' so the user
    knows it's not running, but it's reachable in the dashboard.
    """
    from unittest.mock import patch

    # All providers come back as keyless
    with patch("genesis.observability.snapshots.api_keys.has_api_key", return_value=False):
        cfg = load_config_from_string(
            """\
providers:
  p1:
    type: anthropic
    model: claude-sonnet
    free: false
  p2:
    type: zenmux
    model: glm-4.5
    free: false
call_sites:
  only_keyless:
    chain: [p1, p2]
""",
            check_api_keys=True,
        )

    assert "only_keyless" in cfg.call_sites
    assert cfg.call_sites["only_keyless"].chain == ["p1", "p2"]
    assert all(not cfg.providers[p].has_api_key for p in ["p1", "p2"])


# ---------------------------------------------------------------------------
# F1: ``dispatch`` field parsing on CallSiteConfig.
# ---------------------------------------------------------------------------

_DISPATCH_YAML = """\
providers:
  p:
    type: t
    model: m
    free: true
call_sites:
  default_site:
    chain: [p]
  dual_site:
    chain: [p]
    dispatch: dual
  cli_site:
    chain: [p]
    dispatch: cli
  api_site:
    chain: [p]
    dispatch: api
  legacy_cc_site:
    chain: [p]
    dispatch: cc
  unknown_site:
    chain: [p]
    dispatch: bogus
  upper_site:
    chain: [p]
    dispatch: CLI
"""


def test_dispatch_default_is_dual_when_missing():
    cfg = load_config_from_string(_DISPATCH_YAML)
    assert cfg.call_sites["default_site"].dispatch == "dual"


def test_dispatch_explicit_values_round_trip():
    cfg = load_config_from_string(_DISPATCH_YAML)
    assert cfg.call_sites["dual_site"].dispatch == "dual"
    assert cfg.call_sites["cli_site"].dispatch == "cli"
    assert cfg.call_sites["api_site"].dispatch == "api"


def test_dispatch_legacy_cc_alias_normalises_to_cli():
    """Earlier dashboard code wrote ``dispatch: cc`` before the three
    mode selector landed.  The parser must map that to ``cli`` so old
    yaml files keep working and the runtime router picks up the CLI
    path automatically."""
    cfg = load_config_from_string(_DISPATCH_YAML)
    assert cfg.call_sites["legacy_cc_site"].dispatch == "cli"


def test_dispatch_unknown_falls_back_to_dual():
    """Typos in dispatch must never silently disable the CLI gate.
    Falling back to 'dual' preserves safe default behaviour.

    The behavioural fallback is what matters. A previous version of
    this test also asserted on a caplog WARNING record, but that sniff
    was flaky under the full suite — caplog's logger-name filter
    interacts with other tests' logger configuration. Commit 0ad9567
    removed the same assertion; 3bbae15 re-introduced it; v3.0a3-hf1
    removes it again."""
    cfg = load_config_from_string(_DISPATCH_YAML)
    assert cfg.call_sites["unknown_site"].dispatch == "dual"


def test_dispatch_case_insensitive():
    cfg = load_config_from_string(_DISPATCH_YAML)
    assert cfg.call_sites["upper_site"].dispatch == "cli"


# ---------------------------------------------------------------------------
# Per-provider ``params`` (extra litellm kwargs) parsing.
# ---------------------------------------------------------------------------


def test_provider_params_parsed():
    """A provider with a ``params:`` block (e.g. Groq gpt-oss reasoning
    controls) must parse into ProviderConfig.params verbatim. A provider
    without one must get params=None."""
    cfg = load_config_from_string("""\
providers:
  gpt_oss:
    type: groq
    model: openai/gpt-oss-20b
    free: true
    params:
      extra_body:
        include_reasoning: false
        reasoning_effort: low
  plain:
    type: ollama
    model: m
    free: true
call_sites:
  s:
    chain: [gpt_oss, plain]
""")
    assert cfg.providers["gpt_oss"].params == {
        "extra_body": {"include_reasoning": False, "reasoning_effort": "low"},
    }
    assert cfg.providers["plain"].params is None


def test_sanitize_drops_local_call_site_absent_from_base():
    """A local overlay may override an existing base call site, not resurrect one
    the base removed. A stale .local.yaml entry (e.g. a dashboard edit to a
    since-deleted 7_ego_cycle) must be dropped at load time, not deep-merged back."""
    from genesis.routing.config import _sanitize_local_overlay

    base = {"providers": {"p1": {}}, "call_sites": {"live_site": {"chain": ["p1"]}}}
    local = {
        "call_sites": {
            "live_site": {"chain": ["p1"]},  # valid override of a base site — kept
            "7_ego_cycle": {"chain": ["p1"]},  # absent from base — must be dropped
        }
    }
    result = _sanitize_local_overlay(base, local)
    assert "7_ego_cycle" not in (result.get("call_sites") or {})
    assert "live_site" in result["call_sites"]


def test_detect_mislabeled_free_openrouter_flags_paid_slug_marked_free():
    """Class-fix guard: a `type:openrouter` provider flagged free:true whose slug
    (or any curated `params.extra_body.models` member) is not `:free` is a
    paid-slug-mislabeled-free billing leak (the openrouter-free bug). The guard
    must flag it while NOT flagging genuine `:free` slugs, the `openrouter/free`
    meta-router, or non-openrouter free providers (which are free-by-account-tier
    and legitimately carry list prices in their profiles)."""
    from genesis.routing.config import _detect_mislabeled_free_openrouter
    from genesis.routing.types import ProviderConfig

    def pc(name, ptype, model, free, params=None):
        return ProviderConfig(
            name=name,
            provider_type=ptype,
            model_id=model,
            is_free=free,
            rpm_limit=None,
            open_duration_s=120,
            params=params,
        )

    providers = {
        # THE BUG: paid OpenRouter slug (no :free) flagged free -> silent billing
        "or-paid-as-free": pc("or-paid-as-free", "openrouter", "qwen/qwen-2.5-72b-instruct", True),
        # OK: genuine :free slug
        "or-free-ok": pc("or-free-ok", "openrouter", "google/gemma-4-26b-a4b-it:free", True),
        # OK: the free-pool meta-router (allowlisted — genuinely $0, no :free suffix)
        "or-meta": pc("or-meta", "openrouter", "openrouter/free", True),
        # OK: non-openrouter free provider (free-by-account-tier; :free convention N/A)
        "groq-ok": pc("groq-ok", "groq", "openai/gpt-oss-120b", True),
        # OK: not free -> paid providers legitimately bill
        "or-paid": pc("or-paid", "openrouter", "anthropic/claude-opus-4.6", False),
        # THE BUG hiding in a curated pool: a paid slug in extra_body.models
        "or-curated-bad": pc(
            "or-curated-bad",
            "openrouter",
            "google/gemma-4-26b-a4b-it:free",
            True,
            params={
                "extra_body": {
                    "models": [
                        "google/gemma-4-26b-a4b-it:free",  # ok
                        "qwen/qwen-2.5-72b-instruct",  # paid, no :free -> must be caught
                    ]
                }
            },
        ),
    }
    flagged = _detect_mislabeled_free_openrouter(providers)
    # findings are "<name>: <reason>" — compare the leading names as a set
    # (substring checks collide: "or-paid" is inside "or-paid-as-free").
    flagged_names = {f.split(":", 1)[0] for f in flagged}
    assert flagged_names == {"or-paid-as-free", "or-curated-bad"}, flagged


class TestDailyLimitValuesAreRejectedNotCoerced:
    """`int(value)` is not integer validation, and the parser's docstring said it
    was. YAML gives `1.9` as a float and `true` as a bool, and both survive it:
    1.9 truncates to 1, and `True` IS 1. So a typo in a user overlay silently
    becomes a ONE-REQUEST daily limit that deselects the provider after a single
    call, with no correction until the UTC day rolls over (Codex P2, PR #1624).

    Booleans matter twice over: `isinstance(True, int)` is True, so a type check
    placed AFTER coercion would let them through.
    """

    @staticmethod
    def _yaml(value: str) -> str:
        return f"""
providers:
  p:
    type: groq
    model: m
    free: true
    rpd_limit: {value}
call_sites:
  s:
    chain: [p]
"""

    @pytest.mark.parametrize("bad", ["1.9", "0.5", "true", "false", '"abc"', "[1]"])
    def test_a_non_integer_limit_is_refused(self, bad):
        with pytest.raises(ValueError, match="must be an integer|must be positive"):
            load_config_from_string(self._yaml(bad))

    @pytest.mark.parametrize("good", ["1", "1000"])
    def test_an_integer_limit_still_loads(self, good):
        """CONTROL: rejecting more must not reject the valid shape — and a
        quoted integer string stays acceptable, which is why the check admits
        `str` rather than demanding `int`."""
        cfg = load_config_from_string(self._yaml(good))
        assert cfg.providers["p"].rpd_limit == int(good)

    def test_a_quoted_integer_string_is_accepted(self):
        cfg = load_config_from_string(self._yaml('"250"'))
        assert cfg.providers["p"].rpd_limit == 250
