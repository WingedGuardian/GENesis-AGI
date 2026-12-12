"""Real client/cache cleanup, without remote requests or embedding inference."""

import asyncio
import threading
import weakref

import diskcache
import httpx
import pytest

from genesis.memory import embeddings


class Transport(httpx.AsyncBaseTransport):
    def __init__(self):
        self.closes = 0

    async def handle_async_request(self, request):
        raise AssertionError("Lifecycle test must not issue requests")

    async def aclose(self):
        self.closes += 1


def backend(name, **options):
    if name == "ollama":
        return embeddings.OllamaBackend("http://127.0.0.1:1", **options)
    if name == "deepinfra":
        return embeddings.DeepInfraBackend("synthetic-key", **options)
    return embeddings.DashScopeBackend("synthetic-key", **options)


@pytest.mark.parametrize("name", ["ollama", "deepinfra", "dashscope"])
@pytest.mark.parametrize("owned", [False, True])
async def test_only_owned_client_closes_and_success_is_idempotent(monkeypatch, name, owned):
    transport = Transport()
    client = httpx.AsyncClient(transport=transport)
    monkeypatch.setattr(embeddings, "_build_embed_client", lambda *a, **kw: client)
    instance = backend(name, **({} if owned else {"client": client}))
    try:
        assert not client.is_closed
        await instance.aclose()
        await instance.aclose()
        assert client.is_closed is owned
        assert transport.closes == int(owned)
    finally:
        await client.aclose()


@pytest.mark.parametrize("name", ["ollama", "deepinfra", "dashscope"])
async def test_falsey_injected_client_is_still_borrowed(monkeypatch, name):
    class FalseyClient(httpx.AsyncClient):
        def __bool__(self):
            return False

    client = FalseyClient(transport=Transport())

    def unexpected(*args, **kwargs):
        raise AssertionError("Injected client must not allocate a replacement")

    monkeypatch.setattr(embeddings, "_build_embed_client", unexpected)
    try:
        instance = backend(name, client=client)
        assert instance._client is client
        await instance.aclose()
        assert not client.is_closed
    finally:
        await client.aclose()


@pytest.mark.parametrize("error", [RuntimeError, asyncio.CancelledError])
async def test_failed_close_does_not_forget_owned_client(monkeypatch, error):
    client = httpx.AsyncClient(transport=Transport())
    original = client.aclose
    monkeypatch.setattr(embeddings, "_build_embed_client", lambda *a, **kw: client)
    instance = backend("ollama")

    async def failed():
        raise error()

    monkeypatch.setattr(client, "aclose", failed)
    try:
        with pytest.raises(error):
            await instance.aclose()
        assert not client.is_closed
        monkeypatch.setattr(client, "aclose", original)
        await instance.aclose()
        assert client.is_closed
    finally:
        await original()


class CacheBackend:
    name = "synthetic-cache-backend"
    vector_space = "synthetic-vector-space"

    async def embed(self, text):
        raise AssertionError("Lifecycle test must not embed")

    async def is_available(self):
        return False


async def test_cache_cleanup_shares_a_connection_until_the_last_close(tmp_path, monkeypatch):
    opened = []
    closed = []
    initialize = diskcache.Cache.__init__
    close = diskcache.Cache.close

    def capture_open(cache, *args, **kwargs):
        initialize(cache, *args, **kwargs)
        opened.append((cache, threading.get_ident()))

    def capture_close(cache):
        close(cache)
        if opened:
            closed.append((cache, threading.get_ident()))

    monkeypatch.setattr(diskcache.Cache, "__init__", capture_open)
    monkeypatch.setattr(diskcache.Cache, "close", capture_close)
    first = embeddings.EmbeddingProvider(backends=[CacheBackend()], cache_dir=tmp_path)
    second = embeddings.EmbeddingProvider(backends=[CacheBackend()], cache_dir=tmp_path)
    try:
        await first._cache_put("key", [1.0])
        assert await second.embed("key") == [1.0]
        await first.close_cache()
        await first.close_cache()
        assert not closed
        second._cache.clear()
        assert await second.embed("key") == [1.0]
    finally:
        await first.close_cache()
        await second.close_cache()
    assert len(opened) == 1
    assert opened == closed
    assert opened[0][1] != threading.get_ident()


async def test_no_disk_cache_cleanup_is_idempotent():
    provider = embeddings.EmbeddingProvider(backends=[CacheBackend()], cache_dir=None)
    await provider.close_cache()
    await provider.close_cache()


async def test_collected_cache_lease_is_released_on_the_next_worker_turn(tmp_path, monkeypatch):
    from genesis.memory import embedding_disk_cache

    first = embeddings.EmbeddingProvider(backends=[CacheBackend()], cache_dir=tmp_path / "first")
    await first._cache_put("key", [1.0])
    await embedding_disk_cache._disk_call(lambda: None)
    cache_ref = weakref.ref(first._disk_cache)
    submits = []
    submit = embedding_disk_cache._worker.submit

    def observe_submit(*args, **kwargs):
        submits.append(threading.get_ident())
        return submit(*args, **kwargs)

    monkeypatch.setattr(embedding_disk_cache._worker, "submit", observe_submit)
    del first
    assert cache_ref() is None
    assert not submits

    second = embeddings.EmbeddingProvider(backends=[CacheBackend()], cache_dir=tmp_path / "second")
    try:
        await second._cache_put("key", [2.0])
        assert tmp_path / "first" not in embedding_disk_cache._connections
        assert tmp_path / "second" in embedding_disk_cache._connections
    finally:
        await second.close_cache()


async def test_abandoned_first_call_closes_the_lease_it_opens(tmp_path, monkeypatch):
    from genesis.memory import embedding_disk_cache

    provider = embeddings.EmbeddingProvider(backends=[CacheBackend()], cache_dir=tmp_path)
    loop = asyncio.get_running_loop()
    submitted = asyncio.Event()
    release = threading.Event()
    submit = embedding_disk_cache._worker.submit

    def pause_first_submission(operation):
        def paused():
            loop.call_soon_threadsafe(submitted.set)
            assert release.wait(5)
            operation()

        return submit(paused)

    monkeypatch.setattr(embedding_disk_cache._worker, "submit", pause_first_submission)
    write = asyncio.create_task(provider._cache_put("key", [1.0]))
    try:
        await asyncio.wait_for(submitted.wait(), timeout=3)
        write.cancel()
        with pytest.raises(asyncio.CancelledError):
            await write
        # Run the registered finalizer at the exact interleaving. The separate
        # collection test covers GC calling it without a surviving owner.
        provider._disk_cache._finalizer()
    finally:
        release.set()
        monkeypatch.setattr(embedding_disk_cache._worker, "submit", submit)

    await embedding_disk_cache._disk_call(lambda: None)
    assert (tmp_path / "cache.db").is_file()
    assert tmp_path.resolve() not in embedding_disk_cache._connections


def test_constructor_tail_failure_never_opens_a_disk_cache(tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        raise ValueError("synthetic constructor tail failure")

    monkeypatch.setattr(embeddings.logger, "info", fail)
    with pytest.raises(ValueError, match="constructor tail failure"):
        embeddings.EmbeddingProvider(backends=[CacheBackend()], cache_dir=tmp_path)
    assert not (tmp_path / "cache.db").exists()


@pytest.mark.parametrize("fail_second,different_space", [(False, False), (False, True), (True, False)])
def test_registers_every_created_backend_before_next_constructor(monkeypatch, fail_second, different_space):
    from genesis import env

    events, registered = [], []
    monkeypatch.setattr(env, "ollama_enabled", lambda: True)
    monkeypatch.setattr(env, "ollama_url", lambda: "http://127.0.0.1:1")
    monkeypatch.setattr(env, "deepinfra_api_key", lambda: "synthetic-key")
    monkeypatch.setattr(env, "dashscope_api_key", lambda: "")

    class Local(CacheBackend):
        name = "local"

        def __init__(self, **kwargs):
            events.append("construct-local")

    class Cloud(CacheBackend):
        name = "cloud"

        def __init__(self, **kwargs):
            events.append("construct-cloud")
            if fail_second:
                raise ValueError("synthetic construction failure")

    monkeypatch.setattr(embeddings, "OllamaBackend", Local)
    monkeypatch.setattr(embeddings, "DeepInfraBackend", Cloud)
    if different_space:
        Cloud.vector_space = "different-synthetic-space"

    def register(instance):
        events.append("register-" + instance.name)
        registered.append(instance)

    if fail_second:
        with pytest.raises(ValueError, match="construction failure"):
            embeddings.EmbeddingProvider.build_chain(ollama_first=True, on_backend_created=register)
        assert events == ["construct-local", "register-local", "construct-cloud"]
        assert [item.name for item in registered] == ["local"]
    else:
        chain = embeddings.EmbeddingProvider.build_chain(ollama_first=True, on_backend_created=register)
        assert events == ["construct-local", "register-local", "construct-cloud", "register-cloud"]
        assert chain == registered[:1] if different_space else registered == chain
