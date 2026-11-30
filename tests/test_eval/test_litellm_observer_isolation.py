"""LiteLLM's observer lists are process-global, and LiteLLM fills some of them
itself on import. tests/conftest.py restores them after every test, so a test that
made a real LiteLLM call cannot make a later qualification test in the same worker
refuse with "global LiteLLM observers are active" (#5221).

The two tests below depend on running in file order (no ordering plugin is
installed, and --dist=loadfile keeps a file on one worker): the first pollutes the
lists the way LiteLLM does, the second checks that the next test starts clean. Run
alone, the second passes trivially."""

import importlib

import litellm
import pytest

from genesis.eval.qualification import pinned


def test_litellm_cache_import_registers_observers_and_the_check_refuses():
    # LiteLLM's Vertex context-caching module builds a Cache on first import,
    # which registers "cache" as an observer. Import it, or re-register the same
    # way when an earlier test in this process already imported it.
    module = importlib.import_module(
        "litellm.llms.vertex_ai.context_caching.vertex_ai_context_caching"
    )
    if "cache" not in litellm.success_callback:
        type(module.local_cache_obj)(type=module.LiteLLMCacheType.LOCAL)
    assert "cache" in litellm.success_callback
    assert litellm.cache is None
    with pytest.raises(pinned.LocalFailure, match="observers"):
        pinned.check_callback_isolation()


def test_the_next_test_starts_with_no_litellm_observers():
    pinned.check_callback_isolation()
    assert "cache" not in litellm.success_callback
