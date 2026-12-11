"""LiteLLM observer lists do not outlive the test that filled them (#5221).

LiteLLM fills its process-global observer lists itself: its Vertex
context-caching module builds a ``Cache`` when first imported, which appends
``"cache"`` to three of them and never removes it (LiteLLM 1.100.4, measured).
The first test to reach that code (a routed Gemini call) left a later
qualification test in the same xdist worker refusing with "global LiteLLM
observers are active". The autouse fixture below puts the lists back after every
test; ``genesis.eval.qualification.pinned.check_callback_isolation`` itself is
unchanged.

Lists are restored in place and rebound, so both an append and a reassignment
are undone. Nothing is imported here; collection already imports LiteLLM in every
worker, so each test pays nine attribute reads and nine copies of (normally empty)
lists. State left by collection or by a session-scoped fixture is part of the
baseline and is kept."""

import sys

import pytest

# The lists check_callback_isolation reads.
LITELLM_OBSERVER_LISTS = (
    "callbacks",
    "input_callback",
    "success_callback",
    "failure_callback",
    "_async_input_callback",
    "_async_success_callback",
    "_async_failure_callback",
    "pre_call_rules",
    "post_call_rules",
)


@pytest.fixture(autouse=True)
def _restore_litellm_observers():
    module = sys.modules.get("litellm")
    saved = {}
    if module is not None:
        for name in LITELLM_OBSERVER_LISTS:
            value = getattr(module, name, None)
            if isinstance(value, list):
                saved[name] = (value, list(value))
    yield
    module = sys.modules.get("litellm")
    if module is None:
        return
    for name in LITELLM_OBSERVER_LISTS:
        if name in saved:
            original, items = saved[name]
            setattr(module, name, original)
            original[:] = items
        elif isinstance(getattr(module, name, None), list):
            # LiteLLM was first imported during this test; every list starts empty.
            getattr(module, name)[:] = []
