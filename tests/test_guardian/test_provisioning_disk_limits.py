"""Disk IO limit requests (#5161, spec A A2): parse, merge, Proxmox's parse rules."""

from __future__ import annotations

import pytest

from genesis.guardian.config import ProvisioningConfig
from genesis.guardian.provisioning import disk_limits as dl
from genesis.guardian.provisioning import proxmox as proxmox_mod
from genesis.guardian.provisioning.proxmox import ProxmoxAdapter


def test_settable_keys_are_the_read_set_minus_the_deprecated_rates():
    assert dl.SETTABLE_KEYS == proxmox_mod._LIMIT_KEYS - dl.DEPRECATED_KEYS
    assert {"bps", "bps_rd", "bps_wr"} == dl.DEPRECATED_KEYS


def test_parse_request_keeps_order_and_values():
    assert dl.parse_request("iops_rd=500,mbps_wr=40.5") == {"iops_rd": "500", "mbps_wr": "40.5"}


@pytest.mark.parametrize(
    "text",
    [
        "",
        "iops",
        "bps_rd=1000",  # deprecated (AM-8)
        "size=10G",  # not a limit key
        "iops=5,iops=6",  # duplicate
        "iops=0",
        "mbps=0.000",
        "iops=1.5",  # integer key
        "iops_max_length=2.0",
        "mbps=1.2345",  # 4 decimals (AM-11)
        "mbps=1e3",  # AM-12: plain decimal only
        "mbps=inf",
        "mbps=.5",
        "iops=-5",
        "iops=1234567890",  # 10 digits (AM-12)
        "iops_rd=500, mbps_wr=40",  # whitespace: the host regex has none (AM-12)
        " iops=5",
        "iops=5,",
    ],
)
def test_parse_request_refuses(text):
    with pytest.raises(dl.RequestError):
        dl.parse_request(text)


@pytest.mark.parametrize("text", ["iops_rd=500, mbps_wr=40", "iops=5 ", "iops=5\tmbps=4"])
def test_whitespace_is_named_as_the_reason(text):
    # Other rules would refuse these too; the message must name the real cause.
    with pytest.raises(dl.RequestError, match="no spaces"):
        dl.parse_request(text)


def test_bps_max_length_is_settable():
    assert dl.parse_request("bps_max_length=60") == {"bps_max_length": "60"}


def test_merge_keeps_unnamed_keys_and_replaces_named_ones():
    assert dl.merge({"iops_rd": "100", "mbps": "50"}, {"iops_rd": "300"}) == {
        "iops_rd": "300",
        "mbps": "50",
    }


@pytest.mark.parametrize(
    ("merged", "fragment"),
    [
        ({"mbps_max": "100"}, "mbps_max requires mbps"),
        ({"iops_rd_max_length": "5", "iops_rd": "10"}, "iops_rd_max_length requires iops_rd_max"),
        ({"bps_max_length": "5", "mbps": "10"}, "bps_max_length requires mbps_max"),
        ({"mbps_rd": "10", "mbps": "50"}, "mbps_rd and mbps"),
        ({"iops_wr": "10", "iops": "50"}, "iops_wr and iops"),
        # S5: the deprecated rate is converted before the rules run.
        ({"bps": "52428800", "mbps_rd": "10"}, "mbps_rd and mbps"),
        ({"bps_rd": "1048576", "mbps_rd": "10"}, "carries bps_rd"),
    ],
)
def test_constraint_errors_mirror_proxmox(merged, fragment):
    errors = dl.constraint_errors(merged)
    assert any(fragment in e for e in errors), errors


@pytest.mark.parametrize(
    "merged",
    [
        {},
        {"iops_rd": "500", "iops_wr": "300", "mbps_rd": "200", "mbps_wr": "200"},
        {"mbps": "100", "mbps_max": "200", "bps_max_length": "30"},
        {"iops": "0", "iops_rd": "10"},  # "0" is false to Proxmox, as in Perl
        {"bps_rd": "1048576", "mbps_rd_max": "20"},  # converted to mbps_rd=1.000
    ],
)
def test_constraint_errors_accept_valid_sets(merged):
    assert dl.constraint_errors(merged) == []


def test_rewrite_line_replaces_in_place_appends_and_keeps_the_rest():
    line = "local-lvm:vm-9-disk-1,cache=none,iops_rd=100,size=64G,ssd=1"
    out = dl.rewrite_line(line, {"iops_rd": "500", "mbps_wr": "40"})
    assert out == "local-lvm:vm-9-disk-1,cache=none,iops_rd=500,size=64G,ssd=1,mbps_wr=40"


def test_rewrite_line_never_touches_a_key_whose_name_is_a_suffix():
    out = dl.rewrite_line("vol,iops_rd_max=9", {"iops_rd": "5"})
    assert out == "vol,iops_rd_max=9,iops_rd=5"


def test_values_match_compares_numbers():
    assert dl.values_match({"mbps": "40.000", "iops": "5"}, {"mbps": "40", "iops": "5"})
    assert not dl.values_match({"mbps": "41"}, {"mbps": "40"})
    assert not dl.values_match({}, {"mbps": "40"})
    assert not dl.values_match(None, {"mbps": "40"})


# ── adapter: ProxmoxAdapter.set_vm_disk_limits (spec A Decided 10-12, AM-7, AM-10) ──

_LINE = "local-lvm:vm-100-disk-2,cache=writeback,iothread=1,iops_rd=100,size=32G"


class FakeLimitsPVE:
    """A Proxmox VM config with a digest, a pending list and a disk-line PUT.

    ``apply``: "live" writes the in-force config, "pending" writes /pending,
    "none" writes nothing. ``put_status``/``put_error`` set the PUT's reply;
    ``reread_fails`` makes every read after the PUT fail.
    """

    def __init__(self, apply="live", put_status=200, put_error="", reread_fails=False):
        self.config = {"scsi1": _LINE, "ide2": "local:iso/x.iso,media=cdrom", "digest": "abc"}
        self.pending: list = []
        self.apply, self.put_status, self.put_error = apply, put_status, put_error
        self.reread_fails = reread_fails
        self.calls: list[tuple] = []
        self.put_sent = False

    def __call__(self, method, path, params=None, token=""):
        self.calls.append((method, path, params, token))
        if method == "GET" and self.put_sent and self.reread_fails:
            return -1, None, "connection reset"
        if method == "GET" and path.endswith("/config"):
            assert params == {"current": 1}
            return 200, dict(self.config), ""
        if method == "GET" and path.endswith("/pending"):
            return 200, [dict(e) for e in self.pending], ""
        if method == "PUT" and path.endswith("/config"):
            self.put_sent = True
            disk = next(k for k in params if k != "digest")
            if self.apply == "live":
                self.config[disk] = params[disk]
            elif self.apply == "pending":
                self.pending.append(
                    {"key": disk, "value": self.config[disk], "pending": params[disk]}
                )
            if self.put_status != 200:
                return self.put_status, None, self.put_error or f"HTTP {self.put_status}: x"
            return 200, None, ""
        return 404, None, "not found"


def _limits_adapter(fake):
    cfg = ProvisioningConfig(
        enabled=True,
        api_host="10.0.0.9",
        api_port=8006,
        verify_tls=False,
        node="pve",
        vmid=100,
        target_disk="scsi1",
        storage="local-lvm",
    )
    a = ProxmoxAdapter(cfg, audit_token="AUDIT", provision_token="PROVISION")
    a._request_sync = fake  # type: ignore[assignment]
    return a


async def _set(fake, request=None, before_put=None):
    calls = []
    return await _limits_adapter(fake).set_vm_disk_limits(
        "scsi1",
        request or {"iops_rd": "500", "mbps_wr": "40"},
        before_put or calls.append,
    ), calls


async def test_applied_live_keeps_the_line_and_uses_the_provision_token():
    fake = FakeLimitsPVE()
    res, calls = await _set(fake)
    assert res.outcome == "applied" and res.attempted and not res.error
    assert res.before == {"iops_rd": "100"}
    assert res.after == {"iops_rd": "500", "mbps_wr": "40"}
    assert calls == [{"iops_rd": "500", "mbps_wr": "40"}]
    put = [c for c in fake.calls if c[0] == "PUT"]
    assert len(put) == 1
    _m, _p, params, token = put[0]
    assert token == "PROVISION"
    assert params == {
        "scsi1": "local-lvm:vm-100-disk-2,cache=writeback,iothread=1,iops_rd=500,size=32G,mbps_wr=40",
        "digest": "abc",
    }
    assert all(c[3] == "AUDIT" for c in fake.calls if c[0] == "GET")


async def test_pending_outcome():
    res, _ = await _set(FakeLimitsPVE(apply="pending"))
    assert res.outcome == "pending" and not res.error


@pytest.mark.parametrize(
    ("kwargs", "outcome"),
    [
        # Re-read works and shows neither, after a non-200: nothing applied.
        (
            {"apply": "none", "put_status": 500, "put_error": "HTTP 500: checksum mismatch"},
            "failed",
        ),
        ({"apply": "none", "put_status": 400}, "failed"),
        # A 200 whose re-read shows neither: the write may still have landed.
        ({"apply": "none"}, "unverified"),
        # Re-read fails: only a pre-write error proves nothing landed.
        (
            {
                "apply": "none",
                "put_status": 500,
                "put_error": "HTTP 500: checksum mismatch",
                "reread_fails": True,
            },
            "failed",
        ),
        ({"apply": "none", "put_status": 403, "reread_fails": True}, "failed"),
        ({"apply": "none", "put_status": 401, "reread_fails": True}, "failed"),
        # AM-10: any 400 with a failed re-read may follow the pending write.
        (
            {
                "apply": "pending",
                "put_status": 400,
                "put_error": "HTTP 400: unable to apply pending change",
                "reread_fails": True,
            },
            "unverified",
        ),
        (
            {
                "apply": "pending",
                "put_status": 400,
                "put_error": "HTTP 400: hotplug problem",
                "reread_fails": True,
            },
            "unverified",
        ),
        ({"apply": "live", "reread_fails": True}, "unverified"),
        (
            {
                "apply": "none",
                "put_status": 500,
                "put_error": "HTTP 500: other",
                "reread_fails": True,
            },
            "unverified",
        ),
        # A 400 that still landed in pending reads pending, never failed.
        (
            {"apply": "pending", "put_status": 400, "put_error": "HTTP 400: hotplug problem"},
            "pending",
        ),
    ],
)
async def test_outcome_classes(kwargs, outcome):
    fake = FakeLimitsPVE(**kwargs)
    res, _ = await _set(fake)
    assert res.outcome == outcome, res
    assert res.attempted
    assert [c[0] for c in fake.calls].count("PUT") == 1  # no retry, whatever the outcome
    # A pending change after an HTTP error keeps the error: Proxmox tried and failed.
    keeps_error = outcome not in ("applied", "pending") or kwargs.get("put_status", 200) != 200
    assert bool(res.error) == keeps_error


async def test_transport_error_on_the_put_is_unverified_even_when_the_reread_shows_neither():
    fake = FakeLimitsPVE(apply="none", put_status=-1, put_error="timed out")
    res, _ = await _set(fake)
    assert res.outcome == "unverified"
    assert [c[0] for c in fake.calls].count("PUT") == 1


@pytest.mark.parametrize(
    ("setup", "fragment"),
    [
        (lambda f: f.pending.append({"key": "scsi1", "pending": "x"}), "pending change"),
        (lambda f: f.pending.append({"key": "scsi1", "delete": 1}), "pending change"),
        (lambda f: f.config.pop("digest"), "digest"),
        (lambda f: f.config.update(scsi1=_LINE + ",bps_rd=1048576"), "carries bps_rd"),
    ],
)
async def test_refused_before_any_put(setup, fragment):
    fake = FakeLimitsPVE()
    setup(fake)
    res, calls = await _set(fake, {"mbps_rd": "10", "iops_rd": "500"})
    assert res.outcome == "refused" and fragment in res.error
    assert not res.attempted and calls == []
    assert not any(c[0] == "PUT" for c in fake.calls)


@pytest.mark.parametrize("disk", ["scsi9", "ide2"])
async def test_missing_or_cdrom_disk_is_refused(disk):
    fake = FakeLimitsPVE()
    res = await _limits_adapter(fake).set_vm_disk_limits(disk, {"iops": "5"}, lambda r: None)
    assert res.outcome == "refused" and "not found" in res.error
    assert not any(c[0] == "PUT" for c in fake.calls)


async def test_a_before_put_that_raises_stops_the_put():
    fake = FakeLimitsPVE()

    def boom(_req):
        raise RuntimeError("ledger write failed")

    res, _ = await _set(fake, before_put=boom)
    assert res.outcome == "refused" and "ledger write failed" in res.error
    assert not any(c[0] == "PUT" for c in fake.calls)


async def test_the_base_adapter_default_refuses():
    from genesis.guardian.provisioning.base import ProvisioningAdapter

    class Stub(ProvisioningAdapter):
        async def get_capacity(self): ...
        async def grow_vm_disk(self, disk, add_gib): ...
        async def grow_vm_memory(self, new_mib): ...
        async def test_connectivity(self): ...

    res = await Stub().set_vm_disk_limits("scsi1", {"iops": "5"}, lambda r: None)
    assert res.outcome == "refused" and not res.attempted


# ── ledger: intent row by id (spec A Decided 13, AM-13) ──


def test_intent_row_reads_unverified_until_marked(tmp_path):
    from genesis.guardian.provisioning.ledger import ProvisioningLedger

    led = ProvisioningLedger(tmp_path)
    assert led.record_action(
        "set_disk_limits", "scsi1 iops=5", ok=False, verified=False,
        outcome="unverified", row_id="r1",
    )
    row = led._read_json(led._ledger, [])[-1]
    assert row["outcome"] == "unverified" and row["row_id"] == "r1"
    assert led.actions_in_window(action_prefix="set_disk_limits") == 1
    assert led.actions_in_window(action_prefix="grow_") == 0


@pytest.mark.parametrize(
    ("outcome", "ok", "verified"),
    [("applied", True, True), ("pending", True, False),
     ("failed", False, False), ("unverified", False, False)],
)
def test_finishing_a_limits_dispatch_matches_the_id_only(tmp_path, outcome, ok, verified):
    from genesis.guardian.provisioning.ledger import ProvisioningLedger

    led = ProvisioningLedger(tmp_path)
    led.record_action(
        "set_disk_limits", "scsi1 iops=5", False, False, row_id="old", dispatch_pending=True,
    )
    led.record_action(
        "set_disk_limits", "scsi1 iops=6", False, False,
        outcome="unverified", row_id="new", dispatch_pending=True,
    )
    assert led.finish_dispatch("old", outcome=outcome, ok=ok, verified=verified)
    rows = {r["row_id"]: r for r in led._read_json(led._ledger, [])}
    assert (rows["old"]["outcome"], rows["old"]["ok"], rows["old"]["verified"]) == (outcome, ok, verified)
    assert rows["old"]["dispatch_pending"] == (outcome == "unverified")
    assert ("resolved_ts" in rows["old"]) == (outcome != "unverified")
    assert rows["new"]["outcome"] == "unverified" and "resolved_ts" not in rows["new"]
    assert not led.finish_dispatch("absent", outcome="applied", ok=True, verified=True)
    assert not led.finish_dispatch("", outcome="applied", ok=True, verified=True)


def test_record_action_reports_a_failed_write(tmp_path, monkeypatch):
    from genesis.guardian.provisioning import ledger

    led = ledger.ProvisioningLedger(tmp_path)

    def fail(*_a, **_k):
        raise OSError("read-only")

    monkeypatch.setattr(ledger, "atomic_write_text", fail)
    assert led.record_action("set_disk_limits", "scsi1 iops=5", False, False, row_id="x") is False


# ── gate: evaluate_disk_limits ──


def _cap(disk_limits=None, detected=True):
    from genesis.guardian.provisioning.base import HostCapacity

    return HostCapacity(
        detected=detected,
        disk_limits={"scsi1": {"iops_rd": "100"}} if disk_limits is None else disk_limits,
    )


def test_gate_passes_a_valid_request():
    from genesis.guardian.provisioning.gate import evaluate_disk_limits

    rep = evaluate_disk_limits(_cap(), ProvisioningConfig(), "scsi1", "iops_wr=50", 0)
    assert rep.passed and rep.action == "set_disk_limits" and rep.requested == "scsi1 iops_wr=50"


@pytest.mark.parametrize(
    ("cap_kwargs", "disk", "request_text", "count", "failed"),
    [
        ({"detected": False}, "scsi1", "iops_wr=5", 0, "capacity detected"),
        ({"disk_limits": None}, "scsi1", "iops=5", 0, None),  # placeholder, replaced below
        ({}, "scsi9", "iops_wr=5", 0, "disk exists"),
        ({}, "scsi1", "iops_rd=100", 0, "request valid"),  # already in force
        ({}, "scsi1", "iops=0", 0, "request valid"),
        ({}, "scsi1", "iops_rd_max_length=5", 0, "request valid"),  # requires iops_rd_max
        ({}, "scsi1", "iops_wr=5", 6, "rate cap"),
    ],
)
def test_gate_refuses(cap_kwargs, disk, request_text, count, failed):
    from genesis.guardian.provisioning.base import HostCapacity
    from genesis.guardian.provisioning.gate import evaluate_disk_limits

    if failed is None:
        cap, failed = HostCapacity(detected=True, disk_limits=None), "in-force limits readable"
    else:
        cap = _cap(**cap_kwargs)
    rep = evaluate_disk_limits(cap, ProvisioningConfig(), disk, request_text, count)
    assert not rep.passed
    assert failed in rep.failed_names()


# ── flow: execute_disk_limits_action (Part 4) ──


class _Dispatcher:
    def __init__(self):
        self.alerts = []

    async def send(self, alert):
        self.alerts.append(alert)
        return True


class _LimitsAdapter:
    """Records the call and runs the callback the way the real adapter does."""

    def __init__(self, outcome="applied", disk_limits=None, call_back=True):
        self.outcome, self.call_back = outcome, call_back
        self.disk_limits = {"scsi1": {"iops_rd": "100"}} if disk_limits is None else disk_limits
        self.calls = []

    async def get_capacity(self):
        from genesis.guardian.provisioning.base import HostCapacity

        return HostCapacity(detected=True, disk_limits=self.disk_limits)

    async def set_vm_disk_limits(self, disk, request, before_put):
        from genesis.guardian.provisioning.base import DiskLimitsResult

        self.calls.append((disk, request))
        try:
            if self.call_back:
                before_put(request)
        except Exception as exc:  # noqa: BLE001
            return DiskLimitsResult("refused", disk, request, error=f"not sent: {exc}")
        if self.outcome == "refused":
            return DiskLimitsResult("refused", disk, request, error="pending change")
        return DiskLimitsResult(
            self.outcome, disk, request, before={"iops_rd": "100"},
            after={"iops_rd": "500"} if self.outcome == "applied" else {"iops_rd": "100"},
            attempted=True, error="" if self.outcome in ("applied", "pending") else "boom",
        )


def _gcfg():
    from genesis.guardian.config import GuardianConfig

    c = GuardianConfig()
    c.provisioning.enabled = True
    return c


async def _run(adapter, tmp_path, text="iops_rd=500"):
    from genesis.guardian.provisioning.flow import execute_disk_limits_action
    from genesis.guardian.provisioning.ledger import ProvisioningLedger

    led = ProvisioningLedger(tmp_path)
    disp = _Dispatcher()
    out = await execute_disk_limits_action(_gcfg(), "scsi1", text, adapter, disp, led)
    return out, disp, led


@pytest.mark.parametrize(
    ("outcome", "ok", "severity", "row_ok", "row_verified"),
    [
        ("applied", True, "INFO", True, True),
        ("pending", True, "INFO", True, False),
        ("failed", False, "CRITICAL", False, False),
        ("unverified", False, "CRITICAL", False, False),
    ],
)
async def test_flow_ledgers_and_alerts_each_outcome(tmp_path, outcome, ok, severity, row_ok, row_verified):
    out, disp, led = await _run(_LimitsAdapter(outcome), tmp_path)
    assert out["ok"] is ok and out["outcome"] == outcome and out["action"] == "set_disk_limits"
    assert out["before"] == {"iops_rd": "100"}
    rows = led._read_json(led._ledger, [])
    assert len(rows) == 1
    row = rows[0]
    assert (row["action"], row["requested"], row["outcome"]) == ("set_disk_limits", "scsi1 iops_rd=500", outcome)
    assert (row["ok"], row["verified"]) == (row_ok, row_verified)
    assert len(disp.alerts) == 1 and disp.alerts[0].severity.name == severity


async def test_flow_refused_by_the_adapter_writes_no_row_and_warns(tmp_path):
    out, disp, led = await _run(_LimitsAdapter("refused", call_back=False), tmp_path)
    assert out["ok"] is False and out["outcome"] == "refused"
    assert led._read_json(led._ledger, []) == []
    assert disp.alerts[0].severity.name == "WARNING"


async def test_flow_gate_refusal_sends_nothing(tmp_path):
    adapter = _LimitsAdapter()
    out, disp, led = await _run(adapter, tmp_path, text="iops_rd=0")
    assert out["stage"] == "recheck_failed" and out["outcome"] == "refused"
    assert adapter.calls == []
    assert disp.alerts[0].severity.name == "WARNING"


async def test_flow_refuses_when_the_ledger_row_cannot_be_written(tmp_path, monkeypatch):
    from genesis.guardian.provisioning.ledger import ProvisioningLedger

    monkeypatch.setattr(ProvisioningLedger, "record_action", lambda *a, **k: False)
    out, _disp, _led = await _run(_LimitsAdapter(), tmp_path)
    assert out["outcome"] == "refused" and "ledger row could not be written" in out["error"]


async def test_flow_rate_cap_counts_only_limit_sets(tmp_path):
    from genesis.guardian.provisioning.ledger import ProvisioningLedger

    led = ProvisioningLedger(tmp_path)
    for i in range(6):
        led.record_action("grow_vm_disk", f"scsi1 +{i}G", True, True)
    out, _d, _l = await _run(_LimitsAdapter(), tmp_path)
    assert out["outcome"] == "applied"
    for i in range(5):
        led.record_action("set_disk_limits", f"scsi1 iops={i + 1}", False, False, row_id=str(i))
    out, _d, _l = await _run(_LimitsAdapter(), tmp_path)
    assert out["stage"] == "recheck_failed" and "rate cap" in out["failed_checks"]


@pytest.mark.parametrize("which", ["config", "pending"])
async def test_a_failed_pre_read_is_refused_before_the_callback(which):
    fake = FakeLimitsPVE()
    real = fake.__call__

    def broken(method, path, params=None, token=""):
        if method == "GET" and path.endswith(f"/{which}"):
            fake.calls.append((method, path, params, token))
            return 500, None, "HTTP 500: read failed"
        return real(method, path, params, token)

    res, calls = await _set(broken)
    assert res.outcome == "refused" and "read failed" in res.error
    assert calls == [] and not any(c[0] == "PUT" for c in fake.calls)


async def test_a_half_failed_reread_is_unverified():
    fake = FakeLimitsPVE()
    real = fake.__call__

    def pending_dies_after_put(method, path, params=None, token=""):
        if fake.put_sent and path.endswith("/pending"):
            return -1, None, "reset"
        return real(method, path, params, token)

    res, _ = await _set(pending_dies_after_put)
    assert res.outcome == "unverified"


def test_http_error_without_a_json_message_keeps_the_reason(monkeypatch):
    import io
    import urllib.error
    import urllib.request

    def raise_500(*_a, **_k):
        raise urllib.error.HTTPError(
            "https://x", 500, "checksum mismatch (file change by other user?)",
            {}, io.BytesIO(b'{"data":null}'),
        )

    monkeypatch.setattr(urllib.request, "urlopen", raise_500)
    a = _limits_adapter(FakeLimitsPVE())
    del a._request_sync  # use the real transport
    st, _data, err = a._request_sync("PUT", "/x", {"a": "b"}, "T")
    assert st == 500 and "checksum mismatch" in err


def test_http_error_with_a_json_message_does_not_repeat_the_reason(monkeypatch):
    import io
    import urllib.error
    import urllib.request

    def raise_400(*_a, **_k):
        raise urllib.error.HTTPError(
            "https://x", 400, "Parameter verification failed.",
            {}, io.BytesIO(b'{"data":null,"message":"hotplug problem"}'),
        )

    monkeypatch.setattr(urllib.request, "urlopen", raise_400)
    a = _limits_adapter(FakeLimitsPVE())
    del a._request_sync
    _st, _data, err = a._request_sync("PUT", "/x", {"a": "b"}, "T")
    assert "hotplug problem" in err and "Parameter verification" not in err


# ── container: coordinate_disk_limits (Part 6) ──


class _Remote:
    def __init__(self, status=None):
        self.status = status if status is not None else {
            "ok": True,
            "capacity": {"detected": True,
                         "disk_limits": {"scsi1": {"iops_rd": "100"}, "scsi0": {}}},
        }
        self.calls = []

    async def provision_status(self):
        return self.status

    async def request_disk_limits(self, disk, limits):
        self.calls.append((disk, limits))
        return {"ok": True, "action": "set_disk_limits", "outcome": "applied"}


def _asker(reply):
    asked = []

    async def ask(text):
        asked.append(text)
        return reply

    return ask, asked


async def test_coordinator_asks_with_before_and_after_then_dispatches():
    from genesis.guardian.provisioning.container import coordinate_disk_limits

    remote, (ask, asked) = _Remote(), _asker("APPROVE")
    out = await coordinate_disk_limits(remote, ask, disk="scsi1", limits="iops_wr=50")
    assert out["outcome"] == "applied"
    assert remote.calls == [("scsi1", "iops_wr=50")]
    text = asked[0]
    assert "Now: iops_rd=100" in text
    assert "After: iops_rd=100, iops_wr=50 (caps this disk's IO)" in text
    assert "next VM restart" in text and "pending" in text


async def test_coordinator_warns_when_the_result_sets_no_ceiling(monkeypatch):
    from genesis.guardian.provisioning.container import coordinate_disk_limits
    from genesis.infra_profile import hypervisor_disks

    monkeypatch.setattr(hypervisor_disks, "_has_ceiling", lambda _keys: False)
    remote, (ask, asked) = _Remote(), _asker("DENY")
    out = await coordinate_disk_limits(remote, ask, disk="scsi0", limits="iops=500")
    assert out["stage"] == "denied" and remote.calls == []
    assert "NO effective ceiling" in asked[0]


@pytest.mark.parametrize(
    ("status", "disk", "limits", "fragment"),
    [
        (None, "scsi1", "bps_rd=5", "deprecated"),
        (None, "scsi1", "iops=5", "iops_rd and iops"),
        (None, "scsi1", "iops_rd=100", "already in force"),
        (None, "scsi9", "iops=5", "not a disk"),
        ({"ok": True, "capacity": {"detected": True, "disk_limits": None,
                                   "disk_limits_detail": "in-force read failed"}},
         "scsi1", "iops_wr=5", "in-force read failed"),
        ({"ok": True, "capacity": {"detected": True}}, "scsi1", "iops_wr=5", "predates"),
    ],
)
async def test_coordinator_refuses_before_asking(status, disk, limits, fragment):
    from genesis.guardian.provisioning.container import coordinate_disk_limits

    remote, (ask, asked) = _Remote(status), _asker("APPROVE")
    out = await coordinate_disk_limits(remote, ask, disk=disk, limits=limits)
    assert out["outcome"] == "refused" and fragment in out["error"]
    assert asked == [] and remote.calls == []


async def test_coordinator_without_capacity_never_asks():
    from genesis.guardian.provisioning.container import coordinate_disk_limits

    remote, (ask, asked) = _Remote({"ok": False, "error": "timeout"}), _asker("APPROVE")
    out = await coordinate_disk_limits(remote, ask, disk="scsi1", limits="iops_wr=5")
    assert out["stage"] == "no_capacity" and asked == [] and remote.calls == []


async def test_coordinator_notes_the_bps_conversion():
    from genesis.guardian.provisioning.container import coordinate_disk_limits

    status = {"ok": True, "capacity": {"detected": True,
                                       "disk_limits": {"scsi1": {"bps_wr": "1048576"}}}}
    remote, (ask, asked) = _Remote(status), _asker("DENY")
    await coordinate_disk_limits(remote, ask, disk="scsi1", limits="iops_rd=50")
    assert "converts this disk's bps*" in asked[0]


# ── QEMU throttle rules (AM-14), aliases, audit fixes ──


@pytest.mark.parametrize(
    ("merged", "fragment"),
    [
        ({"iops_max": "500"}, "iops_max needs iops"),
        ({"iops": "500", "iops_max": "100"}, "iops_max cannot be lower than iops"),
        ({"mbps": "300", "mbps_max": "200"}, "mbps_max cannot be lower than mbps"),
        ({"mbps": "999999999"}, "10^15"),
        ({"iops": "10", "iops_max": "999999999", "iops_max_length": "999999999"}, "too long"),
        ({"mbps": "100", "mbps_max": "999999", "bps_max_length": "999999999"}, "too long"),
    ],
)
def test_qemu_rules_refuse(merged, fragment):
    errors = dl.constraint_errors(merged)
    assert any(fragment in e for e in errors), errors


@pytest.mark.parametrize(
    "merged",
    [
        {"iops": "500", "iops_max": "500"},
        {"mbps": "100", "mbps_max": "200", "bps_max_length": "60"},
        {"iops_rd": "1300", "iops_rd_max": "2600", "iops_rd_max_length": "60"},
        {"mbps": "953674316"},  # just under 10^15 bytes per second
    ],
)
def test_qemu_rules_accept(merged):
    assert dl.constraint_errors(merged) == []


def test_mbps_max_alone_is_reported_once():
    errors = dl.constraint_errors({"mbps_max": "100"})
    assert errors == ["mbps_max requires mbps"]


def test_legacy_aliases_read_as_their_targets_and_are_rewritten_in_place():
    line = "vol,iops_rd=5,iops_rd_max=9,iops_rd_length=4,size=8G"
    assert proxmox_mod.ProxmoxAdapter._disk_limits({"scsi1": line})["scsi1"] == {
        "iops_rd": "5", "iops_rd_max": "9", "iops_rd_max_length": "4",
    }
    out = dl.rewrite_line(line, {"iops_rd_max_length": "6"})
    assert out == "vol,iops_rd=5,iops_rd_max=9,iops_rd_max_length=6,size=8G"


async def test_flow_pending_after_an_error_warns_with_the_error(tmp_path):
    from genesis.guardian.provisioning.base import DiskLimitsResult

    class _PendingAfter400(_LimitsAdapter):
        async def set_vm_disk_limits(self, disk, request, before_put):
            before_put(request)
            return DiskLimitsResult("pending", disk, request, before={"iops_rd": "100"},
                                    after={"iops_rd": "100"}, attempted=True,
                                    error="HTTP 400: hotplug problem")

    out, disp, _led = await _run(_PendingAfter400(), tmp_path)
    assert out["ok"] is True and out["outcome"] == "pending"
    alert = disp.alerts[0]
    assert alert.severity.name == "WARNING" and "hotplug problem" in alert.body


async def test_flow_reports_an_unmarked_ledger_row(tmp_path, monkeypatch):
    from genesis.guardian.provisioning.ledger import ProvisioningLedger

    monkeypatch.setattr(ProvisioningLedger, "finish_dispatch", lambda *a, **k: False)
    out, _disp, _led = await _run(_LimitsAdapter("applied"), tmp_path)
    assert out["outcome"] == "applied" and out["ledger_marked"] is False


@pytest.mark.parametrize(
    "merged",
    [{"bps_rd": "1", "mbps_rd_max": "10"}, {"mbps_rd": "0.0000001", "mbps_rd_max": "10"}],
)
def test_a_burst_over_a_base_that_truncates_to_zero_is_refused(merged):
    errors = dl.constraint_errors(merged)
    assert any("mbps_rd_max needs mbps_rd" in e for e in errors), errors


def test_a_line_with_an_alias_and_its_target_keeps_one_copy():
    out = dl.rewrite_line("vol,iops_rd_length=4,iops_rd_max_length=5", {"iops_rd_max_length": "6"})
    assert out == "vol,iops_rd_max_length=6"

