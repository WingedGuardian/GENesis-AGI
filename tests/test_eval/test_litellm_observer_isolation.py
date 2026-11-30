"""LiteLLM's observer lists are process-global, and LiteLLM fills some of them
itself on import. tests/_litellm_isolation.py restores them after every test, so a
test that made a real LiteLLM call cannot make a later qualification test in the
same worker refuse with "global LiteLLM observers are active" (#5221).

The tests below run in pairs and depend on file order (no ordering plugin is
installed, and --dist=loadfile keeps a file on one worker): each first test
pollutes the lists (the way LiteLLM does, then by rebinding), and the test after it
checks the fixture in tests/_litellm_isolation.py undid it. Run alone, a checking
test passes trivially."""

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


_ORIGINAL_LISTS = {}


def test_a_test_that_rebinds_an_observer_list():
    # Rebinding without monkeypatch: the fixture must put the original object back,
    # not just empty whatever list is bound at teardown.
    for name in ("success_callback", "callbacks"):
        _ORIGINAL_LISTS[name] = getattr(litellm, name)
        setattr(litellm, name, ["synthetic-observer"])
    with pytest.raises(pinned.LocalFailure, match="observers"):
        pinned.check_callback_isolation()


def test_the_next_test_sees_the_original_list_objects():
    pinned.check_callback_isolation()
    for name, original in _ORIGINAL_LISTS.items():
        assert getattr(litellm, name) is original, name
