"""Invariants on the SHIPPED routing config (config/model_routing.yaml).

Guards the 2026-08 and 2026-10 NIM repoints (after NVIDIA NIM EOL'd deepseek-v4-pro (HTTP 410)
and made kimi-k2.6 404-for-account): no re-introduction of those dead NIM model
slugs, every call-site keeps a non-NIM fallback (NIM's free tier churns silently),
the adversarial `_challenge` sites stay model-independent from their base, and the
judge stays deepseek-family so the eval baseline doesn't shift under a model swap.
"""

from __future__ import annotations

from pathlib import Path

from genesis.routing.config import load_config

# NIM model slugs this repoint removed because they are dead for our account —
# deepseek-v4-pro (HTTP 410 EOL) and kimi-k2.6 (404-for-account), both verified by
# live probe 2026-08-19. V4 Flash 0731 retired in September (verified October 1).
# Reintroducing a retired slug forces otherwise-free calls onto paid fallbacks.
_DEAD_NIM_SLUGS = {
    "deepseek-ai/deepseek-v4-pro",
    "deepseek-ai/deepseek-v4-flash-0731",  # HTTP 410 EOL, verified 2026-10-01
    "moonshotai/kimi-k2.6",
}


def _cfg():
    # Resolve via __file__ (not genesis.env.repo_root(), which returns the install
    # location) so a worktree run validates its OWN config, not the main tree's —
    # matching the sibling test_config.py convention.
    path = Path(__file__).resolve().parents[2] / "config" / "model_routing.yaml"
    return load_config(str(path))


def _nim_providers(cfg) -> set[str]:
    """Provider names whose type is nvidia_nim (derived, so the guard tracks the
    live provider set instead of a stale hardcoded list)."""
    return {name for name, p in cfg.providers.items() if p.provider_type == "nvidia_nim"}


def test_no_dead_nim_model_slugs():
    """No nvidia_nim provider may point at a slug NIM has EOL'd / 404s for us."""
    cfg = _cfg()
    for name, p in cfg.providers.items():
        if p.provider_type == "nvidia_nim":
            assert p.model_id not in _DEAD_NIM_SLUGS, (
                f"provider {name} points at dead NIM slug {p.model_id}"
            )


def test_no_shipped_chain_holds_an_nvidia_nim_provider():
    """NVIDIA NIM's free tier may use what it receives, so it is in no shipped
    chain; its providers stay defined for a local overlay to add."""
    cfg = _cfg()
    nim = _nim_providers(cfg)
    assert nim, "the NIM providers stay defined for overlays"
    offenders = {name: [p for p in cs.chain if p in nim] for name, cs in cfg.call_sites.items()}
    offenders = {k: v for k, v in offenders.items() if v}
    assert not offenders, f"shipped chains holding NVIDIA NIM: {offenders}"


def test_observer_and_adjudication_keep_off_reflections_groq_lane():
    """The observer and entity adjudication must not spend groq-free, the Groq
    model reflection and the small jobs lean on; the observer leads on its own
    Groq model."""
    cfg = _cfg()
    observer = list(cfg.call_sites["21_session_observer"].chain)
    adjudication = list(cfg.call_sites["entity_adjudication"].chain)
    assert observer[0] == "groq-oss20b-free"
    assert "groq-free" not in observer and "groq-qwen-free" not in observer
    assert adjudication[:2] == ["groq-qwen-free", "groq-oss20b-free"]
    assert "groq-free" not in adjudication


def test_groq_free_tier_limits():
    """Groq's free tier allows 10 requests a minute and 100 a day per model."""
    cfg = _cfg()
    for name in ("groq-free", "groq-qwen-free", "groq-oss20b-free"):
        p = cfg.providers[name]
        assert (p.rpm_limit, p.rpd_limit, p.tpd_limit, p.is_free) == (10, 100, 200000, True), name
    oss = cfg.providers["groq-oss20b-free"]
    assert oss.model_id == "openai/gpt-oss-20b"
    assert oss.params == {"extra_body": {"reasoning_effort": "low"}}


def test_adversarial_challenge_sites_are_model_independent():
    """A `_challenge` site adversarially re-checks its base site, so their chains
    MUST resolve to DISJOINT model sets across the WHOLE chain — not just the
    primary. Neither dream_cycle.py nor adversarial_review.py compares
    provider_used, so if a base and its challenge can BOTH fall through to the
    same model (e.g. both to groq-free under a DeepSeek outage), one model
    silently approves its own output — collapsing the two-model agreement gate
    that guards entity_adjudication's destructive merge_entity."""
    cfg = _cfg()
    pairs = [
        ("dream_cycle_synthesis", "dream_cycle_synthesis_challenge"),
        ("dream_cycle_entity_check", "dream_cycle_entity_challenge"),
        ("entity_adjudication", "entity_adjudication_challenge"),
    ]
    for base, chal in pairs:
        bc, cc = cfg.call_sites[base].chain, cfg.call_sites[chal].chain
        assert bc and cc, f"{base}/{chal} must have non-empty chains"
        base_models = {cfg.providers[p].model_id for p in bc}
        chal_models = {cfg.providers[p].model_id for p in cc}
        shared = base_models & chal_models
        assert not shared, (
            f"{base} and {chal} share model(s) {shared} across their fallback "
            "chains — an outage could route both to the same model, so the "
            "challenge could approve its own base output"
        )


def test_default_judge_chain_has_no_duplicates_and_mirrors_config():
    """The offline judge chain (bench / skill-replay) must not duplicate a
    provider — a duplicate makes StandaloneLiteLLMRouter re-attempt the same
    failed provider (a second timeout) — and must mirror the runtime judge."""
    from genesis.experimentation.standalone_router import default_judge_chain

    chain = default_judge_chain()
    assert len(chain) == len(set(chain)), f"duplicate provider in judge chain: {chain}"
    assert chain == list(_cfg().call_sites["judge"].chain), (
        "offline judge chain drifted from the runtime judge call site"
    )
    # the known-down-primary lever reorders without duplicating
    led = default_judge_chain("openrouter-deepseek-flash")
    assert led[0] == "openrouter-deepseek-flash"
    assert len(led) == len(set(led)), f"duplicate after reorder: {led}"


def test_judge_stays_deepseek_family():
    """judge scores evals — keep it deepseek-family so a model swap can't shift
    the longitudinal eval baseline (glm/other must not appear here)."""
    cfg = _cfg()
    for p in cfg.call_sites["judge"].chain:
        model = cfg.providers[p].model_id.lower()
        assert "deepseek" in model, (
            f"judge uses non-deepseek provider {p} ({model}) — breaks the eval baseline"
        )


# Current-generation Claude models reject sampling parameters, and routed call sites
# pass `temperature`. litellm's `drop_params` only drops what its own model table
# says a model rejects, and the pinned litellm predates these models, so a lane that
# routes to one must name the parameters itself. Derived from the live provider set,
# so a lane added or bumped later is checked without editing this test.
_SAMPLING_PARAMS = {"temperature", "top_p", "top_k"}


def _is_current_gen_claude(model_id: str) -> bool:
    import re

    # Opus 4.7 and 4.8 already reject sampling parameters; so does every
    # 5-generation-or-later Sonnet, Opus, Fable and Mythos model. A floating
    # OpenRouter '-latest' Claude alias (Haiku included) can resolve to such a
    # model at any time, so it counts as current-generation too.
    return bool(
        re.search(r"claude-(sonnet|opus|fable|mythos)-([5-9]|\d{2,})", model_id)
        or re.search(r"claude-opus-4[.-][78](?!\d)", model_id)
        or re.search(r"claude-[a-z]+-latest$", model_id)
    )


def test_current_gen_claude_lanes_drop_sampling_params():
    cfg = _cfg()
    lanes = {n: p for n, p in cfg.providers.items() if _is_current_gen_claude(p.model_id)}
    assert lanes, "no current-generation Claude lane found — the derivation matched nothing"
    for name, p in lanes.items():
        dropped = set((p.params or {}).get("additional_drop_params") or [])
        missing = _SAMPLING_PARAMS - dropped
        assert not missing, f"{name} ({p.model_id}) must drop {sorted(missing)}"


def test_older_claude_is_not_misclassified_as_current_gen():
    assert not _is_current_gen_claude("anthropic/claude-sonnet-4.6")
    assert not _is_current_gen_claude("anthropic/claude-haiku-4.5")
    assert _is_current_gen_claude("anthropic/claude-sonnet-5.5")
    assert _is_current_gen_claude("anthropic/claude-opus-5")
    assert _is_current_gen_claude("anthropic/claude-opus-4.7")
    assert _is_current_gen_claude("anthropic/claude-opus-4-8")
    assert _is_current_gen_claude("anthropic/claude-mythos-5.1")
    assert not _is_current_gen_claude("anthropic/claude-opus-4.6")
    assert _is_current_gen_claude("~anthropic/claude-haiku-latest")
    assert _is_current_gen_claude("~anthropic/claude-sonnet-latest")
    assert not _is_current_gen_claude("~deepseek/deepseek-flash-latest")
