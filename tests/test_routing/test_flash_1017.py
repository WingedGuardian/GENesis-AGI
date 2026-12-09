"""Check the shipped Flash model and upstream control at the HTTP boundary."""

import json
import socket
from pathlib import Path

import httpx
import pytest

from genesis.eval.qualification.pinned import ENDPOINT
from genesis.routing.config import load_config_from_string
from genesis.routing.litellm_delegate import LiteLLMDelegate


@pytest.mark.asyncio
async def test_shipped_openrouter_flash_serializes_1017_and_excludes_deepinfra(monkeypatch):
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    for method in ("connect", "connect_ex"):
        monkeypatch.setattr(socket.socket, method, lambda *_: pytest.fail("network forbidden"))
    from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler

    root = Path(__file__).resolve().parents[2]
    config = load_config_from_string(
        (root / "config/model_routing.yaml").read_text(), check_api_keys=False,
    )
    alias = "openrouter-deepseek-flash"
    model = "deepseek/deepseek-v4.1-flash-1017"
    assert config.call_sites["judge"].chain == [
        "deepseek-flash", alias, "openrouter-deepseek-v4",
    ]
    assert config.providers["deepseek-flash"].model_id == "deepseek-flash"

    requests = []

    async def respond(request):
        requests.append(request)
        return httpx.Response(200, json={
            "id": "synthetic-1017", "object": "chat.completion", "model": model,
            "choices": [{"index": 0, "finish_reason": "stop",
                         "message": {"role": "assistant", "content": "{}"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        })

    class MockHandler(AsyncHTTPHandler):
        def create_client(self, **kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(respond))

    monkeypatch.setattr(
        "genesis.routing.litellm_delegate._resolve_api_key", lambda _: "synthetic-only-key",
    )
    handler = MockHandler()
    try:
        result = await LiteLLMDelegate(config).call(
            alias, model, [{"role": "user", "content": "Return JSON."}], client=handler,
        )
    finally:
        await handler.close()

    assert result.success
    assert len(requests) == 1
    assert str(requests[0].url) == ENDPOINT + "/chat/completions"
    body = json.loads(requests[0].content)
    assert body["model"] == model
    assert body["provider"] == {"ignore": ["deepinfra"]}
