"""The Codex helper-archive job: its rule, its lever, and runs against a fake app-server."""

import asyncio
import os
import shutil
import tempfile
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import web

from genesis.sentinel import codex_helper_archive as cha
from genesis.sentinel import codex_mcp_inventory, codex_mcp_stop
from genesis.sentinel.codex_helper_archive import Chat, FileInfo, select

H = 3600
# frozen-clock-ok: unbounded — nothing ages this seed: every time the tests compare is set
# from NOW (chat updatedAt, file mtimes and the job's clock via `now=`), and the one real
# clock read (the sample's sampled_at) only ever lands after it, which reads as fresh.
NOW = time.time()
IDLE_S = 6 * H
OLD = NOW - 7 * H
YOUNG = NOW - 5 * H
ALLOWED = {"initialize", "initialized", "thread/loaded/list", "thread/read", "thread/archive"}


def chat(cid, *, helper=True, status="idle", flags=(), updated=OLD, parent="main"):
    return Chat(cid, helper, status, tuple(flags), updated, parent if helper else None, None)


MAIN = chat("main", helper=False)


def pick(loaded, others=None, files=None, capped=frozenset()):
    if files is None:
        files = {cid: FileInfo("sessions", OLD) for cid in loaded}
    return select(loaded, others or {}, files, NOW, IDLE_S, capped)


# ---------------------------------------------------------------- the rule


def test_an_idle_old_helper_under_an_idle_main_chat_is_chosen():
    result = pick({"main": MAIN, "h": chat("h")})
    assert result.targets == ("h",)
    assert result.blocked is None


@pytest.mark.parametrize(
    "loaded, files",
    [
        pytest.param({"main": MAIN}, None, id="a main chat"),
        pytest.param({"main": MAIN, "h": chat("h", status="active")}, None, id="an active helper"),
        pytest.param(
            {"main": MAIN, "h": chat("h", updated=YOUNG)}, None, id="updated five hours ago"
        ),
        pytest.param(
            {"main": MAIN, "h": chat("h")},
            {"main": FileInfo("sessions", OLD), "h": FileInfo("sessions", YOUNG)},
            id="file written five hours ago",
        ),
        pytest.param(
            {"main": MAIN, "h": chat("h")},
            {"main": FileInfo("sessions", OLD), "h": None},
            id="unreadable file",
        ),
        pytest.param(
            {"main": chat("main", helper=False, status="active"), "h": chat("h")},
            None,
            id="main chat running",
        ),
        pytest.param(
            {
                "main": chat(
                    "main", helper=False, status="active", flags=["waitingOnApproval", "other"]
                ),
                "h": chat("h"),
            },
            None,
            id="main chat waiting and running",
        ),
        pytest.param({"main": MAIN, "h": chat("h", updated=None)}, None, id="no updatedAt"),
    ],
)
def test_these_are_not_chosen(loaded, files):
    assert pick(loaded, files=files).targets == ()


@pytest.mark.parametrize("flag", ["waitingOnApproval", "waitingOnUserInput"])
def test_a_main_chat_waiting_on_the_owner_does_not_hold_its_helpers(flag):
    main = chat("main", helper=False, status="active", flags=[flag])
    assert pick({"main": main, "h": chat("h")}).targets == ("h",)


def test_an_active_main_chat_with_no_flag_is_running():
    main = chat("main", helper=False, status="active", flags=[])
    assert pick({"main": main, "h": chat("h")}).targets == ()


def test_a_main_chat_that_is_not_loaded_is_read_and_does_not_hold_its_helpers():
    others = {"main": chat("main", helper=False, status="notLoaded")}
    assert pick({"h": chat("h")}, others).targets == ("h",)


def test_a_woken_helper_is_named_and_left_alone():
    files = {"main": FileInfo("sessions", OLD), "h": FileInfo("archived_sessions", OLD)}
    result = pick({"main": MAIN, "h": chat("h")}, files=files)
    assert result.targets == ()
    assert result.woken == ("h",)


def test_a_helper_with_a_loaded_helper_below_it_waits_for_that_one():
    loaded = {"main": MAIN, "h": chat("h"), "s": chat("s", parent="h")}
    assert pick(loaded).targets == ("s",)
    del loaded["s"]
    assert pick(loaded).targets == ("h",)


def test_a_young_helper_below_holds_its_parent():
    loaded = {"main": MAIN, "h": chat("h"), "s": chat("s", parent="h", updated=YOUNG)}
    assert pick(loaded).targets == ()


def test_a_helper_below_an_unloaded_middle_chat_still_counts_as_below():
    loaded = {"main": MAIN, "h0": chat("h0"), "s": chat("s", parent="h1")}
    others = {"h1": chat("h1", parent="h0", status="notLoaded")}
    assert pick(loaded, others).targets == ("s",)


@pytest.mark.parametrize(
    "others, parent",
    [
        pytest.param({"x": chat("x", parent="h")}, "x", id="a cycle"),
        pytest.param({}, None, id="no parent"),
        pytest.param({"p": None}, "p", id="an unreadable parent"),
        pytest.param(
            {f"c{i}": chat(f"c{i}", parent=f"c{i + 1}") for i in range(20)},
            "c0",
            id="a chain over 16",
        ),
    ],
)
def test_a_loaded_helper_with_no_known_main_chat_pauses_the_server(others, parent):
    for status in ("idle", "active"):
        result = pick(
            {"main": MAIN, "h": chat("h", parent=parent, status=status), "k": chat("k")}, others
        )
        assert result.targets == ()
        assert "no readable main chat" in result.blocked
    assert pick({"main": MAIN, "k": chat("k")}, others).targets == ("k",)


def test_a_loaded_chat_that_cannot_be_read_blocks_the_server():
    result = pick({"main": MAIN, "h": chat("h"), "x": None})
    assert result.targets == ()
    assert result.blocked is not None


def test_a_capped_chat_is_left_out():
    assert pick({"main": MAIN, "h": chat("h")}, capped={"h"}).targets == ()


def test_deepest_first_then_oldest():
    loaded = {
        "main": MAIN,
        "a": chat("a", updated=OLD - 100),
        "b": chat("b", updated=OLD - 200),
        "h": chat("h", updated=OLD - 50),
        "x": chat("x", parent="hh"),
    }
    others = {"hh": chat("hh", status="notLoaded")}
    assert pick(loaded, others).targets == ("x", "b", "a", "h")


def test_reading_a_thread():
    thread = {
        "id": "t",
        "source": {"subAgent": {"thread_spawn": {}}},
        "status": {"type": "active", "activeFlags": ["waitingOnApproval"]},
        "updatedAt": 1797299266,
        "parentThreadId": "p",
        "path": "/x",
    }
    assert cha._chat("t", {"thread": thread}) == Chat(
        "t", True, "active", ("waitingOnApproval",), 1797299266.0, "p", "/x"
    )
    assert cha._chat("other", {"thread": thread}) is None
    assert cha._chat("t", {"thread": {**thread, "source": "subAgent-ish"}}).helper is False
    assert cha._chat("t", {"thread": {**thread, "updatedAt": "1797299266"}}).updated_at is None
    assert cha._chat("t", {"thread": {**thread, "updatedAt": True}}).updated_at is None
    assert cha._chat("t", None) is None


# ---------------------------------------------------------------- the lever


def _cfg(tmp_path, text):
    path = tmp_path / "sentinel.yaml"
    path.write_text(text)
    return path


@pytest.mark.parametrize(
    "text, expected",
    [
        ("codex_mcp_stop:\n  mode: off\n", (cha.MODE_SHADOW, 6)),
        ("codex_helper_archive:\n  mode: live\n", (cha.MODE_LIVE, 6)),
        ("codex_helper_archive:\n  mode: shadow\n  idle_hours: 2\n", (cha.MODE_SHADOW, 2)),
        ("codex_helper_archive:\n  mode: off\n", (cha.MODE_OFF, 6)),
        ("codex_helper_archive:\n", (cha.MODE_OFF, 6)),
        ("codex_helper_archive:\n  mode: propose_only\n", (cha.MODE_OFF, 6)),
        ("codex_helper_archive:\n  mode: live\n  idle_hours: 0\n", (cha.MODE_OFF, 6)),
        ("codex_helper_archive:\n  mode: live\n  idle_hours: true\n", (cha.MODE_OFF, 6)),
        ("codex_helper_archive:\n  mode: live\n  idle_hours: '6'\n", (cha.MODE_OFF, 6)),
        ("codex_helper_archive:\n  mode: live\n  idle_hours: 2.5\n", (cha.MODE_OFF, 6)),
        ("codex_helper_archive: [live]\n", (cha.MODE_OFF, 6)),
        ("codex_helper_archive: {mode: live\n", (cha.MODE_OFF, 6)),
    ],
)
def test_the_lever(tmp_path, monkeypatch, text, expected):
    monkeypatch.delenv("GENESIS_CODEX_HELPER_ARCHIVE_DISABLED", raising=False)
    settings = cha.load_settings(_cfg(tmp_path, text))
    assert (settings.mode, settings.idle_hours) == expected


def test_a_missing_config_file_reads_as_no_section(tmp_path, monkeypatch):
    monkeypatch.delenv("GENESIS_CODEX_HELPER_ARCHIVE_DISABLED", raising=False)
    assert cha.load_settings(tmp_path / "absent.yaml") == cha.Settings(cha.MODE_SHADOW, 6)


def test_a_config_path_that_cannot_be_read_is_off(tmp_path, monkeypatch):
    monkeypatch.delenv("GENESIS_CODEX_HELPER_ARCHIVE_DISABLED", raising=False)
    directory = tmp_path / "sentinel.yaml"
    directory.mkdir()
    assert cha.load_settings(directory).mode == cha.MODE_OFF


def test_the_kill_switch(tmp_path, monkeypatch):
    monkeypatch.setenv("GENESIS_CODEX_HELPER_ARCHIVE_DISABLED", "1")
    assert (
        cha.load_settings(_cfg(tmp_path, "codex_helper_archive:\n  mode: live\n")).mode
        == cha.MODE_OFF
    )


def test_the_shipped_config_is_shadow(monkeypatch):
    monkeypatch.delenv("GENESIS_CODEX_HELPER_ARCHIVE_DISABLED", raising=False)
    assert cha.load_settings() == cha.Settings(cha.MODE_SHADOW, 6)


# ---------------------------------------------------------------- chat files


def test_chat_files(tmp_path):
    home = tmp_path / "codex"
    live = home / "sessions" / "2026" / "a.jsonl"
    live.parent.mkdir(parents=True)
    live.write_text("{}")
    archived = home / "archived_sessions" / "b.jsonl"
    archived.parent.mkdir(parents=True)
    archived.write_text("{}")
    outside = tmp_path / "elsewhere.jsonl"
    outside.write_text("{}")
    link = home / "sessions" / "link.jsonl"
    link.symlink_to(outside)
    os.utime(live, (OLD, OLD))
    info = cha._file_info(
        home,
        {
            "a": str(live),
            "b": str(archived),
            "out": str(outside),
            "link": str(link),
            "dir": str(home / "sessions" / "2026"),
            "none": None,
            "gone": str(home / "sessions" / "gone.jsonl"),
        },
    )
    assert info["a"] == FileInfo("sessions", OLD)
    assert info["b"].place == "archived_sessions"
    assert info["out"] is None
    assert info["link"] is None
    assert info["dir"] is None
    assert info["none"] is None
    assert info["gone"] is None


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 file")
def test_a_file_that_cannot_be_read_is_unusable(tmp_path):
    home = tmp_path / "codex"
    path = home / "sessions" / "a.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("{}")
    path.chmod(0)
    try:
        assert cha._file_info(home, {"a": str(path)})["a"] is None
    finally:
        path.chmod(0o600)


# ---------------------------------------------------------------- a fake app-server


class FakeCodex:
    """Answers the five methods the job may send; archive unloads the chat and its loaded subtree."""

    def __init__(self, home: Path):
        self.home = home
        self.threads: dict[str, dict] = {}
        self.loaded: set[str] = set()
        self.methods: list[str] = []
        self.archived: list[str] = []
        self.connections = 0
        self.counts: dict[tuple[str, str], int] = {}
        self.hook = None
        self.archive_reply = self.archive

    def add(
        self,
        cid,
        *,
        helper=True,
        parent="main",
        status="idle",
        flags=(),
        age=7 * H,
        loaded=True,
        folder="sessions",
    ):
        path = self.home / folder / f"rollout-{cid}.jsonl"
        path.write_text("{}")
        os.utime(path, (NOW - age, NOW - age))
        self.threads[cid] = {
            "id": cid,
            "source": {"subAgent": {"thread_spawn": {}}} if helper else "cli",
            "status": {"type": status, "activeFlags": list(flags)}
            if status == "active"
            else {"type": status},
            "updatedAt": int(NOW - age),
            "parentThreadId": parent if helper else None,
            "path": str(path),
        }
        if loaded:
            self.loaded.add(cid)

    def below(self, cid):
        out = set()
        for other in self.loaded:
            cur, seen = self.threads.get(other), set()
            while cur and cur.get("parentThreadId") and cur["id"] not in seen:
                seen.add(cur["id"])
                if cur["parentThreadId"] == cid:
                    out.add(other)
                    break
                cur = self.threads.get(cur["parentThreadId"])
        return out

    def archive(self, cid):
        self.loaded -= {cid} | self.below(cid)
        self.archived.append(cid)
        return {"result": {}}

    async def handler(self, request):
        self.connections += 1
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for message in ws:
            data = message.json()
            method = data["method"]
            self.methods.append(method)
            if method == "initialized":
                continue
            target = (data.get("params") or {}).get("threadId", "")
            key = (method, target)
            self.counts[key] = self.counts.get(key, 0) + 1
            reply = self.hook(method, target, self.counts[key]) if self.hook else None
            if reply is None:
                if method == "initialize":
                    reply = {"result": {"userAgent": "codex-test/0.180.0"}}
                elif method == "thread/loaded/list":
                    reply = {"result": {"data": sorted(self.loaded), "nextCursor": None}}
                elif method == "thread/read":
                    thread = self.threads.get(target)
                    if thread is None:
                        reply = {
                            "error": {"code": -32600, "message": f"thread not loaded: {target}"}
                        }
                    else:
                        shown = (
                            dict(thread)
                            if target in self.loaded
                            else {**thread, "status": {"type": "notLoaded"}}
                        )
                        reply = {"result": {"thread": shown}}
                else:
                    reply = self.archive_reply(target)
                    if asyncio.iscoroutine(reply):
                        reply = await reply
            await ws.send_json({"id": data["id"], **reply})
        return ws


@asynccontextmanager
async def serving(fake, sock):
    app = web.Application()
    app.router.add_get("/", fake.handler)
    runner = web.AppRunner(app)
    await runner.setup()
    try:
        await web.UnixSite(runner, str(sock)).start()
        yield
    finally:
        await runner.cleanup()


@pytest.fixture
def codex(tmp_path, monkeypatch):
    sock_dir = Path(tempfile.mkdtemp(prefix="cxa-", dir="/tmp"))
    sock = sock_dir / "s.sock"
    home = tmp_path / "codex"
    (home / "sessions").mkdir(parents=True)
    (home / "archived_sessions").mkdir()
    identity = codex_mcp_inventory._current_identity(os.getpid())
    env = SimpleNamespace(
        sock=sock,
        home=home,
        identity=identity,
        fake=FakeCodex(home),
        bus=AsyncMock(),
        db=object(),
        settings=cha.Settings(cha.MODE_LIVE, 6),
        observations=AsyncMock(return_value="id"),
    )
    env.sample = codex_mcp_inventory.Inventory(
        datetime.now(UTC).isoformat(), "complete", daemon=identity
    )
    monkeypatch.setattr(cha, "_servers", lambda: [(sock, home)])
    monkeypatch.setattr(cha, "load_settings", lambda path=None: env.settings)
    monkeypatch.setattr(codex_mcp_inventory, "latest", lambda: env.sample)
    monkeypatch.setattr(cha, "_STATE", cha._State())
    from genesis.db.crud import observations

    monkeypatch.setattr(observations, "create", env.observations)
    env.fake.add("main", helper=False)
    yield env
    shutil.rmtree(sock_dir, ignore_errors=True)


async def run(env):
    async with serving(env.fake, env.sock):
        return await cha.run(env.bus, env.db, now=lambda: NOW)


def events(env):
    return [call.kwargs for call in env.bus.emit.call_args_list]


def archives(env):
    return env.fake.methods.count("thread/archive")


@pytest.fixture(autouse=True)
def _only_known_methods(request):
    yield
    env = request.node.funcargs.get("codex")
    if env is not None:
        assert set(env.fake.methods) <= ALLOWED, env.fake.methods


# ---------------------------------------------------------------- runs


async def test_shadow_records_the_set_once_and_archives_nothing(codex):
    codex.settings = cha.Settings(cha.MODE_SHADOW, 6)
    codex.fake.add("h1")
    codex.fake.add("h2")
    assert await run(codex) is None
    assert archives(codex) == 0
    assert [e["would_archive"] for e in events(codex)] == [["h1", "h2"]]
    assert events(codex)[0]["mode"] == cha.MODE_SHADOW
    assert events(codex)[0]["server"]["pid"] == os.getpid()
    await run(codex)
    assert len(events(codex)) == 1
    codex.fake.add("h3")
    await run(codex)
    assert [e["would_archive"] for e in events(codex)][-1] == ["h1", "h2", "h3"]
    assert archives(codex) == 0


async def test_live_archives_old_leaves_and_records_them(codex):
    codex.fake.add("h1", age=8 * H)
    codex.fake.add("h2", age=9 * H)
    codex.fake.add("young", age=1 * H)
    assert await run(codex) is None
    assert codex.fake.archived == ["h2", "h1"]
    assert codex.fake.loaded == {"main", "young"}
    [event] = events(codex)
    assert event["archived"] == ["h2", "h1"]
    assert event["sent"] == ["h2", "h1"]
    boot, pid, start = codex.identity
    assert event["server"] == {
        "boot_id": boot,
        "pid": pid,
        "start_time": start,
        "socket": str(codex.sock),
    }
    assert codex.bus.emit.call_args.args[2] == cha.EVENT_TYPE


@pytest.mark.parametrize("change", ["active", "new_child", "read_error"])
async def test_the_check_just_before_the_archive(codex, change):
    codex.fake.add("h1")

    def hook(method, target, count):
        if change == "active" and method == "thread/read" and target == "h1" and count == 2:
            codex.fake.threads["h1"]["status"] = {"type": "active", "activeFlags": []}
        if change == "new_child" and method == "thread/loaded/list" and count == 2:
            codex.fake.add("s1", parent="h1", age=60)
        if change == "read_error" and method == "thread/read" and target == "h1" and count == 2:
            return {"error": {"code": -32603, "message": "busy"}}
        return None

    codex.fake.hook = hook
    assert await run(codex) is None
    assert archives(codex) == 0
    [event] = events(codex)
    assert event["archived"] == []
    if change == "read_error":
        assert "could not be read" in event["blocked"]
    else:
        assert event["skipped_at_recheck"] == 1


async def test_a_helper_and_its_helper_are_archived_child_first_over_two_runs(codex):
    codex.fake.add("h1")
    codex.fake.add("s1", parent="h1")
    await run(codex)
    assert codex.fake.archived == ["s1"]
    await run(codex)
    assert codex.fake.archived == ["s1", "h1"]


async def test_an_error_reply_ends_the_run_and_counts_one_failure(codex):
    codex.fake.add("h1", age=9 * H)
    codex.fake.add("h2")
    codex.fake.archive_reply = lambda cid: (
        {"error": {"code": -32600, "message": "no rollout found"}}
        if cid == "h1"
        else codex.fake.archive(cid)
    )
    assert await run(codex) is None
    assert archives(codex) == 1
    [event] = events(codex)
    assert "h1" in event["failure"]
    assert codex.fake.loaded >= {"h1", "h2"}


async def test_a_chat_gone_after_an_error_reply_is_recorded_as_archived(codex):
    codex.fake.add("h1")

    def reply(cid):
        codex.fake.archive(cid)
        return {"error": {"code": -32603, "message": "late"}}

    codex.fake.archive_reply = reply
    await run(codex)
    [event] = events(codex)
    assert event["archived"] == ["h1"]
    assert event["failure"]


async def test_three_failures_then_skip_with_one_observation(codex):
    codex.fake.add("h1", age=9 * H)
    codex.fake.add("h2")
    codex.fake.archive_reply = lambda cid: (
        {"error": {"code": -32600, "message": "refused"}}
        if cid == "h1"
        else codex.fake.archive(cid)
    )
    for _ in range(3):
        await run(codex)
    assert codex.fake.archived == []
    assert codex.observations.await_count == 1
    kwargs = codex.observations.await_args.kwargs
    assert kwargs["source"] == "codex_helper_archive"
    assert kwargs["skip_if_duplicate"] is True
    assert kwargs["priority"] == "medium"
    await run(codex)
    assert codex.fake.archived == ["h2"]
    assert codex.observations.await_count == 1


async def test_a_second_capped_chat_leaves_the_server_alone(codex):
    codex.fake.add("h1", age=9 * H)
    codex.fake.add("h2", age=8 * H)
    codex.fake.add("h3")
    codex.fake.archive_reply = lambda cid: {"error": {"code": -32600, "message": "refused"}}
    for _ in range(6):
        await run(codex)
    # One for the first capped chat; the second writes the server's instead of its own (AM-7).
    assert codex.observations.await_count == 2
    assert codex.observations.await_args_list[-1].kwargs["content"].startswith("The Codex server")
    before = archives(codex)
    await run(codex)
    assert archives(codex) == before


async def test_method_not_found_leaves_the_server_alone(codex):
    codex.fake.add("h1")
    codex.fake.archive_reply = lambda cid: {
        "error": {"code": -32601, "message": "method not found"}
    }
    assert await run(codex) is None
    assert events(codex)[0]["unsupported"]
    sent = len(codex.fake.methods)
    await run(codex)
    assert "thread/archive" not in codex.fake.methods[sent:]


@pytest.mark.parametrize("same", [True, False])
async def test_only_the_identified_server_is_read(codex, monkeypatch, same):
    codex.fake.add("h1")
    boot, pid, start = codex.identity
    codex.sample = codex_mcp_inventory.Inventory(
        datetime.now(UTC).isoformat(), "complete", daemon=(boot, pid, start + 1)
    )
    scan = codex_mcp_stop.Scan(
        app_servers=[pid], app_server_starttimes={pid: start if same else start + 1}
    )
    monkeypatch.setattr(codex_mcp_stop, "scan", lambda: scan)
    await run(codex)
    if same:
        assert codex.fake.archived == ["h1"]
    else:
        assert codex.fake.methods == []


async def test_no_sample_and_a_running_scan_skips_the_run(codex, monkeypatch):
    codex.fake.add("h1")
    codex.sample = None
    pending = asyncio.get_running_loop().create_future()
    monkeypatch.setattr(codex_mcp_inventory, "_process_read", pending)
    try:
        assert await run(codex) is None
        assert await run(codex) is None
        assert "stayed busy" in (await run(codex) or "")
    finally:
        pending.cancel()
    assert codex.fake.methods == []


async def test_a_scan_that_fails_is_a_failure_not_a_busy_skip(codex, monkeypatch):
    codex.fake.add("h1")
    codex.sample = None
    monkeypatch.setattr(codex_mcp_inventory, "_process_read", None)

    def broken():
        raise ValueError("scan broke")

    monkeypatch.setattr(codex_mcp_stop, "scan", broken)
    assert "scan broke" in (await run(codex) or "")
    assert codex.fake.methods == []


@pytest.mark.parametrize("break_at", ["drop", "malformed"])
async def test_a_server_that_drops_or_garbles_is_a_text_failure_with_the_record(codex, break_at):
    codex.fake.add("h1")

    def hook(method, target, count):
        if method == "thread/loaded/list" and count == 3:
            if break_at == "malformed":
                return {"result": {"nope": []}}
            raise ConnectionResetError("server went away")
        return None

    codex.fake.archive_reply = lambda cid: codex.fake.archive(cid)
    codex.fake.hook = hook
    failure = await run(codex)
    assert failure and "failed" in failure
    [event] = events(codex)
    assert event["sent"] == ["h1"]


async def test_an_unidentified_server_is_a_job_failure_on_the_third_run(codex, monkeypatch):
    codex.fake.add("h1")
    codex.sample = None
    monkeypatch.setattr(codex_mcp_stop, "scan", lambda: codex_mcp_stop.Scan())
    assert await run(codex) is None
    assert await run(codex) is None
    assert "identified" in (await run(codex) or "")
    codex.sample = codex_mcp_inventory.Inventory(
        datetime.now(UTC).isoformat(), "complete", daemon=codex.identity
    )
    assert await run(codex) is None
    assert cha._STATE.unidentified == {}
    assert codex.fake.archived == ["h1"]


async def test_no_socket_and_a_stale_socket_do_nothing(codex):
    assert await cha.run(codex.bus, codex.db, now=lambda: NOW) is None
    codex.sock.write_text("")
    assert await cha.run(codex.bus, codex.db, now=lambda: NOW) is None
    assert events(codex) == []


async def test_off_opens_no_socket(codex):
    codex.settings = cha.Settings(cha.MODE_OFF, 6)
    codex.fake.add("h1")
    assert await run(codex) is None
    assert codex.fake.connections == 0


async def test_a_timeout_still_records_what_was_archived(codex, monkeypatch):
    monkeypatch.setattr(cha, "_SERVER_BOUND_S", 1)
    codex.fake.add("h1", age=9 * H)
    codex.fake.add("h2")

    async def slow(cid):
        if cid == "h2":
            await asyncio.sleep(10)
        return codex.fake.archive(cid)

    codex.fake.archive_reply = slow
    failure = await run(codex)
    assert failure and "120" not in failure and "longer than" in failure
    [event] = events(codex)
    assert event["archived"] == ["h1"]
    assert event["sent"] == ["h1", "h2"]


async def test_a_run_cut_short_inside_the_call_still_names_the_chat(codex, monkeypatch):
    monkeypatch.setattr(cha, "_SERVER_BOUND_S", 1)
    codex.fake.add("h1")

    async def archive_then_hang(cid):
        codex.fake.archive(cid)
        await asyncio.sleep(10)

    codex.fake.archive_reply = archive_then_hang
    assert "longer than" in (await run(codex) or "")
    [event] = events(codex)
    assert event["sent"] == ["h1"]
    assert event["archived"] == []


# ---------------------------------------------------------------- the job


async def test_the_job_is_registered_and_records_its_outcome(monkeypatch):
    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    from genesis.runtime.init.learning import _wire_codex_helper_archive_job

    class _RT:
        paused = False
        _event_bus = object()
        _db = object()

        def __init__(self):
            self.successes, self.failures = [], []

        def record_job_success(self, name):
            self.successes.append(name)

        def record_job_failure(self, name, error=None, *, exc=None, retry=True, **_kw):
            self.failures.append((name, error, type(exc).__name__ if exc else None, retry))

    outcome = {"value": None}

    async def fake_run(bus, db):
        if isinstance(outcome["value"], Exception):
            raise outcome["value"]
        return outcome["value"]

    monkeypatch.setattr(cha, "run", fake_run)
    rt = _RT()
    sched = AsyncIOScheduler()
    _wire_codex_helper_archive_job(sched, rt)
    sched.start(paused=True)
    try:
        job = sched.get_job("codex_helper_archive")
        assert job.trigger.interval.total_seconds() == 600
        assert job.max_instances == 1
        assert job.coalesce is True
        await job.func()
        outcome["value"] = "the server could not be identified"
        await job.func()
        outcome["value"] = RuntimeError("boom")
        await job.func()
        rt.paused = True
        await job.func()
    finally:
        sched.shutdown(wait=False)
    assert rt.successes == ["codex_helper_archive"]
    assert rt.failures == [
        ("codex_helper_archive", "the server could not be identified", None, False),
        ("codex_helper_archive", None, "RuntimeError", True),
    ]


def test_its_observations_count_as_genesis_own():
    from genesis.memory.provenance import ORIGIN_FIRST_PARTY, derive_observation_origin

    assert (
        derive_observation_origin(origin_class=None, source="codex_helper_archive")
        == ORIGIN_FIRST_PARTY
    )


async def test_skips_last_until_the_server_ends_not_until_a_missed_run(codex, monkeypatch):
    codex.fake.add("h1")
    codex.fake.archive_reply = lambda cid: {
        "error": {"code": -32601, "message": "method not found"}
    }
    await run(codex)
    assert codex.identity in cha._STATE.unsupported
    # A run that cannot reach the server keeps the skip: the server is still running.
    assert await cha.run(codex.bus, codex.db, now=lambda: NOW) is None
    assert codex.identity in cha._STATE.unsupported
    # A server whose process has ended is forgotten.
    ended = (codex.identity[0], codex.identity[1], codex.identity[2] + 1)
    cha._STATE.unsupported.add(ended)
    cha._STATE.capped[ended] = {"x"}
    await cha.run(codex.bus, codex.db, now=lambda: NOW)
    assert ended not in cha._STATE.unsupported
    assert ended not in cha._STATE.capped
    assert codex.identity in cha._STATE.unsupported


async def test_a_fresh_sample_is_judged_by_the_real_clock(codex, monkeypatch):
    """The rule's clock may be moved (the native tests do); the sample's age is real time."""
    codex.fake.add("h1")

    def no_scan():
        raise AssertionError("a fresh sample must be used, not a scan")

    monkeypatch.setattr(codex_mcp_stop, "scan", no_scan)
    async with serving(codex.fake, codex.sock):
        assert await cha.run(codex.bus, codex.db, now=lambda: NOW + 7 * H) is None
    assert codex.fake.archived == ["h1"]


def test_an_unreadable_proc_read_keeps_a_server_remembered(monkeypatch):
    from genesis.util import proc_io

    identity = codex_mcp_inventory._current_identity(os.getpid())
    monkeypatch.setattr(proc_io, "probe_stat", lambda pid: proc_io.UNREADABLE)
    assert cha._alive(identity) is True
    monkeypatch.setattr(proc_io, "probe_stat", lambda pid: proc_io.GONE)
    assert cha._alive(identity) is False


@pytest.mark.parametrize("value", ["1", "true", "yes", " 1", "on"])
def test_the_kill_switch_fails_toward_off(tmp_path, monkeypatch, value):
    monkeypatch.setenv("GENESIS_CODEX_HELPER_ARCHIVE_DISABLED", value)
    assert (
        cha.load_settings(_cfg(tmp_path, "codex_helper_archive:\n  mode: live\n")).mode
        == cha.MODE_OFF
    )


@pytest.mark.parametrize("value", ["0", "false", "off", ""])
def test_the_kill_switch_spelled_off_leaves_the_lever(tmp_path, monkeypatch, value):
    monkeypatch.setenv("GENESIS_CODEX_HELPER_ARCHIVE_DISABLED", value)
    assert (
        cha.load_settings(_cfg(tmp_path, "codex_helper_archive:\n  mode: live\n")).mode
        == cha.MODE_LIVE
    )


@pytest.mark.parametrize("value", [10**400, float("nan"), float("inf"), True, "1797299266"])
def test_an_updated_at_that_is_no_timestamp_reads_as_none(value):
    thread = {"id": "t", "source": {"subAgent": {}}, "status": {"type": "idle"}, "updatedAt": value}
    assert cha._chat("t", {"thread": thread}).updated_at is None


def test_a_relative_chat_path_is_never_followed(tmp_path, monkeypatch):
    home = tmp_path / "codex"
    (home / "sessions").mkdir(parents=True)
    (home / "sessions" / "a.jsonl").write_text("{}")
    monkeypatch.chdir(home)
    assert cha._file_info(home, {"a": "sessions/a.jsonl"})["a"] is None


async def test_a_long_error_from_the_server_is_bounded_and_marked(codex):
    codex.fake.add("h1")
    codex.fake.archive_reply = lambda cid: {"error": {"code": -32600, "message": "x" * 5000}}
    await run(codex)
    [event] = events(codex)
    assert len(event["failure"]) < 700
    assert "<omitted: 4500 more chars>" in event["failure"]
