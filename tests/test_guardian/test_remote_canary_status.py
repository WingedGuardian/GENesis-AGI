"""GuardianRemote.canary_status and the read-only CLI (``python -m genesis.guardian.remote``).

The transport is faked (no SSH); the CLI takes an injected remote factory and a
config path, so nothing reaches a host or reads the real ~/.genesis.
"""

from __future__ import annotations

import json

import pytest

from genesis.guardian import remote as remote_mod
from genesis.guardian.remote import GuardianRemote, canary_freshness

_CANARY = {"last_run_at": "2026-12-01T21:00:00+00:00", "ok": True, "status": "ok"}


def _remote(monkeypatch, ok: bool, output: str) -> tuple[GuardianRemote, list]:
    r = GuardianRemote(host_ip="192.0.2.10", host_user="tester", key_path="/nonexistent/key")
    calls: list = []

    async def fake(cmd, timeout=None):
        calls.append((cmd, timeout))
        return ok, output

    monkeypatch.setattr(r, "_ssh_command", fake)
    return r, calls


async def test_canary_status_returns_the_gateway_json(monkeypatch):
    payload = {
        "ok": True,
        "action": "canary-status",
        "canary": _CANARY,
        "guardian_deployed_at": None,
    }
    r, calls = _remote(monkeypatch, True, json.dumps(payload))
    assert await r.canary_status() == payload
    assert calls[0][0] == "canary-status"


async def test_an_old_gateway_is_named_as_too_old(monkeypatch):
    # A gateway without the verb answers its unknown-verb default.
    r, _ = _remote(monkeypatch, False, '{"ok": false, "error": "denied"}')
    out = await r.canary_status()
    assert out["ok"] is False and "predates canary-status" in out["error"]


async def test_an_ssh_permission_error_is_not_called_an_old_gateway(monkeypatch):
    # ssh's own refusal reaches the caller through the stderr fallback.
    r, _ = _remote(monkeypatch, False, "tester@192.0.2.10: Permission denied (publickey).")
    out = await r.canary_status()
    assert out["ok"] is False and "predates" not in out["error"]
    assert "Permission denied" in out["error"]


async def test_garbage_is_not_json(monkeypatch):
    r, _ = _remote(monkeypatch, True, "not json")
    out = await r.canary_status()
    assert out["ok"] is False and out["error"] == "non-JSON response"


@pytest.mark.parametrize(
    ("canary", "deployed_at", "expected"),
    [
        (_CANARY, "2026-12-01T20:47:00+00:00", "yes"),
        (_CANARY, "2026-12-01T21:00:00+00:00", "yes"),
        (_CANARY, "2026-12-01T22:00:00+00:00", "no"),
        (None, "2026-12-01T20:47:00+00:00", "unknown"),
        (_CANARY, None, "unknown"),
        ({"last_run_at": "garbage"}, "2026-12-01T20:47:00+00:00", "unknown"),
        ({"ok": True}, "2026-12-01T20:47:00+00:00", "unknown"),
    ],
)
def test_freshness(canary, deployed_at, expected):
    payload = {"ok": True, "canary": canary, "guardian_deployed_at": deployed_at,
               "cc_binary_changed_at": "2026-11-01T00:00:00+00:00"}
    assert canary_freshness(payload) == expected


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        ({"guardian_deployed_at": "2026-12-01T20:00:00+00:00", "cc_binary_changed_at": "2026-12-01T20:30:00+00:00",
          "cc_token_changed_at": "2026-12-01T19:00:00+00:00"}, "yes"),
        ({"guardian_deployed_at": "2026-12-01T20:00:00+00:00", "cc_binary_changed_at": "2026-12-01T21:30:00+00:00"}, "no"),
        ({"guardian_deployed_at": "2026-12-01T20:00:00+00:00", "cc_token_changed_at": "2026-12-01T21:30:00+00:00"}, "no"),
        ({"cc_binary_changed_at": "2026-12-01T20:30:00+00:00"}, "unknown"),
        # The binary was not found: never "unchanged".
        ({"guardian_deployed_at": "2026-12-01T20:00:00+00:00", "cc_binary_changed_at": None}, "unknown"),
        # ...but a change that is known to be newer still says "no".
        ({"guardian_deployed_at": "2026-12-01T22:00:00+00:00", "cc_binary_changed_at": None}, "no"),
        ({"guardian_deployed_at": None, "cc_binary_changed_at": None, "cc_token_changed_at": None}, "unknown"),
    ],
)
def test_freshness_counts_every_change_that_can_break_auth(changes, expected):
    payload = {"ok": True, "canary": _CANARY, **changes}
    assert canary_freshness(payload) == expected


@pytest.mark.parametrize(
    ("at_run", "now", "expected"),
    [
        # The token the canary ran with has been removed: its pass no longer counts (#5278).
        (True, False, "no"),
        (True, True, "yes"),
        # An install with no synced token never had one to lose.
        (False, False, "yes"),
        # A result from before the canary recorded presence: nothing to compare.
        (None, False, "yes"),
    ],
)
def test_a_removed_token_makes_the_canary_stale(at_run, now, expected):
    canary = dict(_CANARY) if at_run is None else {**_CANARY, "cc_token_present": at_run}
    payload = {"ok": True, "canary": canary, "guardian_deployed_at": "2026-12-01T20:00:00+00:00",
               "cc_binary_changed_at": "2026-11-01T00:00:00+00:00", "cc_token_present": now}
    assert canary_freshness(payload) == expected
    assert remote_mod.canary_verified(payload) == expected


@pytest.mark.parametrize(
    ("ran", "now", "expected"),
    [
        (["/v/2.0/claude", 1, 10], ["/v/1.0/claude", 1, 11], "no"),
        (["/v/2.0/claude", 1, 10], ["/v/2.0/claude", 1, 10], "yes"),
        # Either side unrecorded: nothing to compare, the ctimes still decide.
        (None, ["/v/1.0/claude", 1, 11], "yes"),
        (["/v/2.0/claude", 1, 10], None, "yes"),
    ],
)
def test_a_binary_path_that_now_reaches_another_file_is_stale(ran, now, expected):
    payload = {"ok": True, "canary": {**_CANARY, "cc_binary_id": ran},
               "guardian_deployed_at": "2026-12-01T20:00:00+00:00",
               "cc_binary_changed_at": "2026-11-01T00:00:00+00:00", "cc_binary_id": now}
    assert canary_freshness(payload) == expected


def test_a_failed_run_is_never_verified_even_when_freshness_is_unknown():
    payload = {"ok": True, "canary": {**_CANARY, "ok": False, "status": "failed"},
               "guardian_deployed_at": "2026-12-01T20:00:00+00:00", "cc_binary_changed_at": None}
    assert canary_freshness(payload) == "unknown"
    assert remote_mod.canary_verified(payload) == "no"


def test_freshness_of_a_failed_call_is_unknown():
    assert canary_freshness({"ok": False, "error": "x"}) == "unknown"


@pytest.mark.parametrize(
    ("canary", "deployed_at", "expected"),
    [
        ({**_CANARY, "ok": True}, "2026-12-01T20:47:00+00:00", "yes"),
        ({**_CANARY, "ok": False, "status": "failed"}, "2026-12-01T20:47:00+00:00", "no"),
        ({**_CANARY, "ok": True}, "2026-12-01T22:00:00+00:00", "no"),
        (None, "2026-12-01T20:47:00+00:00", "unknown"),
    ],
)
def test_verified_needs_fresh_and_passing(canary, deployed_at, expected):
    payload = {"ok": True, "canary": canary, "guardian_deployed_at": deployed_at,
               "cc_binary_changed_at": "2026-11-01T00:00:00+00:00"}
    assert remote_mod.canary_verified(payload) == expected


class _FakeRemote:
    def __init__(self):
        self.called: list[str] = []

    async def canary_status(self):
        self.called.append("canary_status")
        return {"ok": True, "canary": _CANARY, "guardian_deployed_at": "2026-12-01T20:47:00+00:00",
                "cc_binary_changed_at": "2026-11-01T00:00:00+00:00"}

    async def status(self):
        self.called.append("status")
        return {"current_state": "healthy"}

    async def version(self):
        self.called.append("version")
        return {"cc_version": "1.2.3"}


def _config(tmp_path, text="host_ip: 192.0.2.10\nhost_user: tester\n"):
    p = tmp_path / "guardian_remote.yaml"
    p.write_text(text)
    return p


def test_cli_canary_status_prints_json_and_freshness(tmp_path, capsys):
    fake = _FakeRemote()
    rc = remote_mod.main(
        ["canary-status"], config_path=_config(tmp_path), remote_factory=lambda *_: fake
    )
    out = capsys.readouterr().out
    assert rc == 0 and fake.called == ["canary_status"]
    body, fresh_line, fresh = out.rstrip("\n").rsplit("\n", 2)
    assert json.loads(body)["canary"] == _CANARY
    assert fresh == "verified: yes"
    assert fresh_line == "fresh: yes"


@pytest.mark.parametrize(
    "payload",
    [
        {"ok": False, "error": "x"},
        {"current_state": "unreachable"},
        {"cc_version": "unreachable"},
        {"current_state": "unknown", "raw": "garbage"},
    ],
)
def test_cli_exits_1_when_the_call_failed(tmp_path, capsys, payload):
    class _Failing(_FakeRemote):
        async def status(self):
            return payload

    rc = remote_mod.main(["status"], config_path=_config(tmp_path), remote_factory=lambda *_: _Failing())
    assert rc == 1


@pytest.mark.parametrize(("verb", "method"), [("status", "status"), ("version", "version")])
def test_cli_other_read_verbs(tmp_path, capsys, verb, method):
    fake = _FakeRemote()
    rc = remote_mod.main([verb], config_path=_config(tmp_path), remote_factory=lambda *_: fake)
    assert rc == 0 and fake.called == [method]
    assert "fresh:" not in capsys.readouterr().out


@pytest.mark.parametrize(
    "argv", [[], ["restart"], ["pause"], ["update-cc", "1.0.0"], ["status", "extra"]]
)
def test_cli_refuses_anything_but_the_read_verbs(tmp_path, capsys, argv):
    fake = _FakeRemote()
    rc = remote_mod.main(argv, config_path=_config(tmp_path), remote_factory=lambda *_: fake)
    assert rc == 2 and fake.called == []


def test_cli_without_a_host_link(tmp_path, capsys):
    rc = remote_mod.main(
        ["status"], config_path=tmp_path / "absent.yaml", remote_factory=lambda *_: _FakeRemote()
    )
    assert rc == 1 and "no host link configured" in capsys.readouterr().err


def test_cli_with_an_incomplete_host_link(tmp_path, capsys):
    rc = remote_mod.main(
        ["status"],
        config_path=_config(tmp_path, "host_ip: 192.0.2.10\n"),
        remote_factory=lambda *_: _FakeRemote(),
    )
    assert rc == 1 and "host_ip/host_user" in capsys.readouterr().err


@pytest.mark.parametrize(
    "text", ["host_ip: 192.0.2.10\nhost_user: -oProxyCommand=x\n", "host_ip: '-x'\nhost_user: tester\n",
             "host_ip: 192.0.2.10\nhost_user: a b\n"],
)
def test_cli_refuses_a_host_value_ssh_would_read_as_an_option(tmp_path, capsys, text):
    fake = _FakeRemote()
    rc = remote_mod.main(["status"], config_path=_config(tmp_path, text), remote_factory=lambda *_: fake)
    assert rc == 1 and fake.called == [] and "invalid" in capsys.readouterr().err


def test_cli_passes_the_configured_key(tmp_path):
    seen = []

    def factory(host_ip, host_user, key_path):
        seen.append((host_ip, host_user, key_path))
        return _FakeRemote()

    remote_mod.main(
        ["status"],
        config_path=_config(tmp_path, "host_ip: 192.0.2.10\nhost_user: tester\nssh_key: /k\n"),
        remote_factory=factory,
    )
    assert seen == [("192.0.2.10", "tester", "/k")]
