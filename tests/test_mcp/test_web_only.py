"""The two-tool web MCP server (#2802, D30, A-13)."""

from __future__ import annotations

import os

from genesis.mcp import web_only


async def test_it_lists_exactly_two_tools():
    """A-13: the tool list is two by construction, not by a filter."""
    tools = await web_only.mcp.list_tools()
    assert sorted(tool.name for tool in tools) == ["web_fetch", "web_search"]


async def test_neither_tool_takes_a_backend():
    """A named backend is how the health tools reach paid providers."""
    for tool in await web_only.mcp.list_tools():
        assert "backend" not in tool.parameters["properties"], tool.name


def test_it_is_not_the_health_server():
    from genesis.mcp import health

    assert web_only.mcp is not health.mcp and web_only.mcp.name == "genesisweb"


async def test_fetch_goes_through_the_shared_path(monkeypatch):
    from genesis.mcp.health import web_tools

    calls = []

    async def fetch_pages(urls, max_chars):
        calls.append((urls, max_chars))
        return {"url": urls[0], "content": "page"}

    monkeypatch.setattr(web_tools, "fetch_pages", fetch_pages)
    assert (await web_only.web_fetch(url="https://example.com", max_chars=9))["content"] == "page"
    await web_only.web_fetch(urls=["https://a.example", " ", "https://b.example"])
    assert calls == [
        (["https://example.com"], 9),
        (["https://a.example", "https://b.example"], 50000),
    ]
    assert "error" in await web_only.web_fetch() and len(calls) == 2


async def test_search_uses_the_automatic_chain_only(monkeypatch):
    from genesis.mcp.health import web_tools

    seen = {}

    async def search(query, backend="auto", max_results=10, **kw):
        seen.update(query=query, backend=backend, max_results=max_results, extra=kw)
        return {"results": []}

    monkeypatch.setattr(web_tools, "_impl_web_search", search)
    await web_only.web_search("widgets", max_results=3)
    assert seen == {"query": "widgets", "backend": "auto", "max_results": 3, "extra": {}}


def test_only_the_four_names_are_loaded_from_the_secrets_file(tmp_path, monkeypatch):
    """D30: the paid fetch backend's key, and every other secret, stays out."""
    from genesis.routing import standalone

    secrets = tmp_path / "secrets.env"
    secrets.write_text(
        "API_KEY_TINYFISH=tiny\nAPI_KEY_BRAVE=brave\nSEARXNG_URL=http://search.invalid\n"
        "BRAVE_API_URL=http://brave.invalid\nFIRECRAWL_API_KEY=paid\nGOOGLE_API_KEY=other\n"
        "API_KEY_TAVILY=paid2\n"
    )
    names = [
        "API_KEY_TINYFISH", "API_KEY_BRAVE", "SEARXNG_URL", "BRAVE_API_URL",
        "FIRECRAWL_API_KEY", "GOOGLE_API_KEY", "API_KEY_TAVILY",
    ]  # fmt: skip
    for name in names:
        monkeypatch.delenv(name, raising=False)
    from genesis.caller_context import EXTERNAL_IDENTITY_ENV_VARS

    for marker in EXTERNAL_IDENTITY_ENV_VARS:  # the loader removes these: restore after
        if marker in os.environ:
            monkeypatch.setenv(marker, os.environ[marker])
    monkeypatch.setattr(standalone, "_external_secret_keys", None)
    monkeypatch.setattr("genesis.env.secrets_path", lambda: secrets)
    web_only.load_keys()
    loaded = {name for name in names if name in os.environ}
    for name in loaded:  # set by the loader, not by monkeypatch: remove by hand
        monkeypatch.delenv(name)
    assert loaded == {"API_KEY_TINYFISH", "API_KEY_BRAVE", "SEARXNG_URL", "BRAVE_API_URL"}
    assert loaded == web_only.SECRET_KEYS
