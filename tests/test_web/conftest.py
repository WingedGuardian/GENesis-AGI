"""Hermetic: no web test inherits the runner's proxy environment.

A proxy variable (or ``NO_PROXY=*``) in the environment changes where curl and
httpx send a request, so every test here starts without one; a proxy test sets
its own afterwards.
"""

from __future__ import annotations

import pytest

PROXY_VARIABLES = (
    "http_proxy",
    "HTTP_PROXY",
    "https_proxy",
    "HTTPS_PROXY",
    "all_proxy",
    "ALL_PROXY",
    "no_proxy",
    "NO_PROXY",
)


@pytest.fixture(autouse=True)
def _no_env_proxy(monkeypatch):
    for name in PROXY_VARIABLES:
        monkeypatch.delenv(name, raising=False)
