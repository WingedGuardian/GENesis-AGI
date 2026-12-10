"""Proxmox VE provisioning adapter (stdlib urllib, never-raise).

Talks to the PVE API (``/api2/json``) with three privilege-separated tokens:
an AUDIT token for all reads (get_capacity, connectivity, verify re-reads,
backup-age/status), a PROVISION token — scoped to VM.Config.Disk/Memory on this
one VM only — for the two grow PUTs, and a BACKUP token — VM.Backup on this VM
+ Datastore.AllocateSpace on the backup storage only — for vzdump-start and
prune. Code never parses a token's user/realm; the whole token string goes into
the ``PVEAPIToken=`` header verbatim. Absent backup token ⇒ backup verbs refuse
pre-flight (safe degradation, never a crash, nothing ledgered).

Backups are TWO-PHASE: ``vzdump_start`` only launches the task (a full-VM dump
runs for tens of minutes+, far past ``_await_task``'s resize-sized default) and
returns the UPID; ``vzdump_status`` is a single verify probe the caller polls.
Verification anchors on the UPID's own embedded starttime — restart-safe with
zero persisted adapter state — and requires the task's ``exitstatus == OK``
AND a datastore content entry for this vmid with ``ctime >= starttime``.

Response shapes were captured live from PVE 9.1.4 (2026-07-06):
- ``/nodes/N/status`` → ``.data.memory{total,free,used,available}``, ``.data.cpuinfo.cpus``
- ``/nodes/N/storage`` → ``.data[]{storage,total,avail,used}``
- ``/nodes/N/qemu/V/config`` → ``.data{name,cores,memory:"21500",scsi1:"...,size=32G"}``
- writes: ``PUT /nodes/N/qemu/V/resize`` (disk,size=+NG) and
  ``PUT /nodes/N/qemu/V/config`` (memory=N); form-encoded bodies (PVE wants form).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

from genesis.guardian.config import ProvisioningConfig
from genesis.guardian.provisioning import disk_limits
from genesis.guardian.provisioning.base import (
    BackupStartResult,
    BackupStatus,
    DiskLimitsResult,
    HostCapacity,
    ProvisioningAdapter,
    ProvisionResult,
)

logger = logging.getLogger(__name__)

_GIB = 1024**3
_DISK_KEY = re.compile(r"^(scsi|virtio|sata|ide)\d+$")
_SIZE_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*([KMGTP]?)$", re.IGNORECASE)
_SIZE_MULT = {"": 1, "K": 1024, "M": 1024**2, "G": _GIB, "T": 1024**4, "P": 1024**5}
# The per-disk IO limit keys Proxmox documents for scsi[n]/virtio[n]/sata[n]/
# ide[n] (qm.conf manual, consulted 2026-11-28). A closed set: an unknown key
# on a disk line is ignored, never guessed at.
_LIMIT_KEYS = frozenset({
    "iops", "iops_max", "iops_max_length",
    "iops_rd", "iops_rd_max", "iops_rd_max_length",
    "iops_wr", "iops_wr_max", "iops_wr_max_length",
    "mbps", "mbps_max", "mbps_rd", "mbps_rd_max", "mbps_wr", "mbps_wr_max",
    "bps", "bps_max_length", "bps_rd", "bps_rd_max_length",
    "bps_wr", "bps_wr_max_length",
})


def _parse_size_to_bytes(size_str: str) -> int | None:
    """Parse a PVE size token ('32G', '32768M', '512K', plain bytes) to bytes."""
    m = _SIZE_RE.match(size_str.strip())
    if not m:
        return None
    return int(float(m.group(1)) * _SIZE_MULT[m.group(2).upper()])


def _human(num_bytes: int | None) -> str:
    if num_bytes is None:
        return "unknown"
    if num_bytes >= _GIB:
        return f"{num_bytes / _GIB:.1f}G"
    return f"{num_bytes / 1024**2:.0f}M"


class ProxmoxAdapter(ProvisioningAdapter):
    """PVE provisioning over urllib. Every public method is never-raise."""

    def __init__(
        self,
        config: ProvisioningConfig,
        audit_token: str,
        provision_token: str,
        backup_token: str = "",
        request_timeout: float = 30.0,
    ) -> None:
        self._config = config
        self._audit = audit_token
        self._provision = provision_token
        self._backup = backup_token
        self._timeout = request_timeout
        self._base = (
            f"https://{config.api_host}:{config.api_port}/api2/json"
        )
        if config.verify_tls:
            self._ctx: ssl.SSLContext | None = None  # default verification
        else:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            self._ctx = ctx

    # ── transport ────────────────────────────────────────────────────────
    @staticmethod
    def _auth_header(token: str) -> str:
        token = token.strip()
        if token.startswith("PVEAPIToken="):
            return token
        return f"PVEAPIToken={token}"

    def _request_sync(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        token: str = "",
    ) -> tuple[int, Any, str]:
        """Blocking HTTP. Returns (status, envelope['data'], error).

        status -1 = transport error (never raised). On non-2xx, data is None
        and error carries the code + body prefix.
        """
        url = f"{self._base}{path}"
        headers = {"Authorization": self._auth_header(token)}
        body: bytes | None = None
        if method in ("PUT", "POST") and params:
            body = urllib.parse.urlencode(params).encode()
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        elif method == "GET" and params:
            url = f"{url}?{urllib.parse.urlencode(params)}"
        req = urllib.request.Request(url, data=body, method=method, headers=headers)  # noqa: S310 - stdlib-only guardian; https endpoint from config
        try:
            with urllib.request.urlopen(  # noqa: S310 - stdlib-only guardian; https endpoint from config
                req, timeout=self._timeout, context=self._ctx,
            ) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                envelope = json.loads(raw) if raw.strip() else {}
                data = envelope.get("data") if isinstance(envelope, dict) else None
                return resp.status, data, ""
        except urllib.error.HTTPError as exc:
            try:
                err_body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                err_body = ""
            err = f"HTTP {exc.code}: {err_body[:200]}"
            # Older pve-http-server versions put the reason only in the status
            # line, not a JSON ``message``; the outcome rules match on its text.
            if '"message"' not in err_body and exc.reason:
                err += f" ({exc.reason})"
            return exc.code, None, err
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            return -1, None, str(exc)
        except Exception as exc:  # noqa: BLE001 — never-raise contract
            logger.warning("Proxmox request unexpected error: %s", exc, exc_info=True)
            return -1, None, f"unexpected: {exc}"

    async def _request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
        token: str = "",
    ) -> tuple[int, Any, str]:
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(
            None, self._request_sync, method, path, params, token,
        )

    async def _await_task(
        self, upid: str, timeout: float = 120.0, interval: float = 2.0,
    ) -> tuple[bool, str]:
        """Poll a PVE task UPID to completion. Returns (ok, exitstatus).

        A resize (and many PVE mutations) return HTTP 200 with a ``UPID:`` task
        string in ``data``; the actual work runs as a background worker that can
        FAIL *after* the 200 (e.g. a Datastore.AllocateSpace permission error
        surfaces only in the worker). We poll
        ``GET /nodes/N/tasks/{upid}/status`` (audit token — it has Sys.Audit)
        until ``status == "stopped"``, then map ``exitstatus == "OK"`` → ok.

        Never raises. On poll timeout or a persistent read failure we return
        ``(False, <reason>)`` so the caller treats the mutation as UNVERIFIED
        (and never auto-retries) rather than as a silent success. The ~``timeout``
        bound is a raw external poll with no other watchdog: a resize completes
        in seconds, so it only guards a pathologically slow/hung task worker or
        status endpoint from blocking the (already bounded) provisioning flow.
        Bounded two ways — a wall-clock deadline (honours the bound even when a
        connected-but-hung endpoint makes each read block up to the per-request
        timeout) AND a poll-count cap (deterministic when reads return fast).
        """
        cfg = self._config
        encoded = urllib.parse.quote(upid, safe="")
        path = f"/nodes/{cfg.node}/tasks/{encoded}/status"
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        max_polls = max(1, int(timeout / interval))
        last_err = "task did not reach 'stopped'"
        for _ in range(max_polls):
            st, data, err = await self._request("GET", path, token=self._audit)
            if st == 200 and isinstance(data, dict):
                if data.get("status") == "stopped":
                    exitstatus = str(data.get("exitstatus") or "").strip()
                    return exitstatus == "OK", exitstatus or "no exitstatus reported"
                # still running — keep polling
            else:
                last_err = err or f"task status read failed: {st}"
            if loop.time() >= deadline:
                break
            await asyncio.sleep(interval)
        return False, f"task poll timed out after ~{timeout:.0f}s ({last_err})"

    # ── parsing helpers ──────────────────────────────────────────────────
    @staticmethod
    def _disk_entries(cfg: dict[str, Any]) -> dict[str, int]:
        """Map disk-key → size bytes, skipping cdrom media and unparseable sizes."""
        out: dict[str, int] = {}
        for key, val in cfg.items():
            if not isinstance(key, str) or not _DISK_KEY.match(key):
                continue
            if not isinstance(val, str) or "media=cdrom" in val:
                continue
            for part in val.split(","):
                part = part.strip()
                if part.startswith("size="):
                    size = _parse_size_to_bytes(part[len("size="):])
                    if size is not None:
                        out[key] = size
                    break
        return out

    @staticmethod
    def _disk_limits(cfg: dict[str, Any]) -> dict[str, dict[str, str]]:
        """Map disk-key → its IO limit keys (raw values), skipping cdrom media.

        Every disk gets an entry, so a disk with no limits reads as ``{}``
        rather than being absent.
        """
        out: dict[str, dict[str, str]] = {}
        for key, val in cfg.items():
            if not isinstance(key, str) or not _DISK_KEY.match(key):
                continue
            if not isinstance(val, str) or "media=cdrom" in val:
                continue
            limits: dict[str, str] = {}
            for part in val.split(","):
                name, sep, value = part.strip().partition("=")
                name = disk_limits.ALIASES.get(name, name)
                if sep and name in _LIMIT_KEYS:
                    limits[name] = value
            out[key] = limits
        return out

    @staticmethod
    def _agent_enabled(vm_cfg: dict[str, Any]) -> bool | None:
        """Parse the qemu ``agent`` config key ("1", "0", "enabled=1,...").

        Absent key = agent not enabled (PVE default). Present-but-unparseable
        = None (unknown) — informational only, never gates anything.
        """
        raw = vm_cfg.get("agent")
        if raw is None:
            return False
        for part in str(raw).split(","):
            part = part.strip()
            if part in ("1", "0"):
                return part == "1"
            if part.startswith("enabled="):
                return part[len("enabled="):] == "1"
        return None

    @staticmethod
    def _upid_starttime(upid: str) -> int | None:
        """The task's own start epoch, parsed from the UPID's hex field.

        ``UPID:node:pid:pstart:starttime:type:id:user@realm!token:`` — field 4
        is the start time in hex. This is what makes verify restart-safe with
        no persisted state: "a backup newer than THIS task's start" is
        well-defined even hours later, unlike any "age ≈ 0" heuristic.
        """
        parts = upid.split(":")
        if len(parts) < 6 or parts[0] != "UPID":
            return None
        try:
            return int(parts[4], 16)
        except ValueError:
            return None

    # ── capacity (audit token, read-only) ────────────────────────────────
    async def get_capacity(self) -> HostCapacity:
        cfg = self._config
        if not (cfg.api_host and cfg.node and cfg.vmid):
            return HostCapacity(
                detected=False, detail="provisioning not fully configured",
            )
        vm_path = f"/nodes/{cfg.node}/qemu/{cfg.vmid}/config"
        # Independent reads, run concurrently so the worst case is one request
        # timeout, not four. The plain config read returns PENDING values,
        # which memory, cores and sizes keep using (the memory gate compares a
        # request against a pending grow). The IO limits come from a second
        # read with ``current=1``: PVE API schema (apidoc.js, vm_config),
        # "Get current values (instead of pending values)", default 0; a
        # pending-only limit must not read as in force (#5161).
        (
            (st1, node_status, e1),
            (st2, storages, e2),
            (st3, vm_cfg, e3),
            (st4, cur_cfg, e4),
        ) = await asyncio.gather(
            self._request("GET", f"/nodes/{cfg.node}/status", token=self._audit),
            self._request("GET", f"/nodes/{cfg.node}/storage", token=self._audit),
            self._request("GET", vm_path, token=self._audit),
            self._request("GET", vm_path, params={"current": 1}, token=self._audit),
        )
        # The VM config is the anchor; require all three (conservative — never
        # assume headroom from a partial read).
        if st3 != 200 or not isinstance(vm_cfg, dict):
            return HostCapacity(detected=False, detail=f"vm config read failed: {e3 or st3}")
        if st1 != 200 or not isinstance(node_status, dict):
            return HostCapacity(detected=False, detail=f"node status read failed: {e1 or st1}")
        if st2 != 200 or not isinstance(storages, list):
            return HostCapacity(detected=False, detail=f"storage read failed: {e2 or st2}")

        mem = node_status.get("memory") if isinstance(node_status.get("memory"), dict) else {}
        node_mem_total = mem.get("total")
        # DD finding: use available (free + reclaimable), NOT raw free.
        node_mem_available = mem.get("available")

        storage_free = storage_total = None
        backup_free = backup_total = None
        backup_storage = cfg.backup_storage or cfg.storage
        for s in storages:
            if not isinstance(s, dict):
                continue
            if s.get("storage") == cfg.storage:
                storage_free = s.get("avail")
                storage_total = s.get("total")
            if s.get("storage") == backup_storage:
                # May be the same entry as ``storage`` — that's fine, the gate
                # then checks the one shared datastore's headroom.
                backup_free = s.get("avail")
                backup_total = s.get("total")

        vm_mem_mib: int | None = None
        raw_mem = vm_cfg.get("memory")
        if raw_mem is not None:
            try:
                vm_mem_mib = int(raw_mem)
            except (TypeError, ValueError):
                vm_mem_mib = None
        cores = vm_cfg.get("cores") if isinstance(vm_cfg.get("cores"), int) else None

        disk_limits: dict[str, dict[str, str]] | None = None
        if st4 == 200 and isinstance(cur_cfg, dict):
            disk_limits, limits_detail = self._disk_limits(cur_cfg), "ok"
        elif st4 == 400 and '"current"' in (e4 or ""):  # PVE names the bad parameter as a JSON key
            limits_detail = f"in-force read not supported: {e4}"
        else:
            limits_detail = f"in-force read failed: {e4 or st4}"

        return HostCapacity(
            detected=True,
            vm_memory_mib=vm_mem_mib,
            cores=cores,
            disks=self._disk_entries(vm_cfg),
            storage_free_bytes=storage_free,
            storage_total_bytes=storage_total,
            node_mem_total_bytes=node_mem_total,
            node_mem_available_bytes=node_mem_available,
            backup_storage_free_bytes=backup_free,
            backup_storage_total_bytes=backup_total,
            vm_agent_enabled=self._agent_enabled(vm_cfg),
            disk_limits=disk_limits,
            disk_limits_detail=limits_detail,
            detail="ok",
        )

    async def test_connectivity(self) -> bool:
        cfg = self._config
        if not (cfg.api_host and cfg.node):
            return False
        st, data, _ = await self._request(
            "GET", f"/nodes/{cfg.node}/status", token=self._audit,
        )
        return st == 200 and isinstance(data, dict)

    # ── grow disk (provision token, verify by re-read) ───────────────────
    async def grow_vm_disk(
        self, disk: str, add_gib: int, before_put: Callable[[str, int], None] | None = None,
        on_task: Callable[[str], None] | None = None,
    ) -> ProvisionResult:
        action = "grow_vm_disk"
        requested = f"{disk} +{add_gib}G"
        cfg = self._config
        if add_gib <= 0:
            return ProvisionResult(
                ok=False, action=action, requested=requested,
                error="add_gib must be positive (grow-only)",
            )
        st, vm_cfg, e = await self._request(
            "GET", f"/nodes/{cfg.node}/qemu/{cfg.vmid}/config",
            params={"current": 1}, token=self._audit,
        )
        if st != 200 or not isinstance(vm_cfg, dict):
            return ProvisionResult(
                ok=False, action=action, requested=requested,
                error=f"pre-read failed: {e or st}",
            )
        before = self._disk_entries(vm_cfg).get(disk)
        if before is None:
            return ProvisionResult(
                ok=False, action=action, requested=requested,
                error=f"disk {disk} not found on VM {cfg.vmid}",
            )
        volume = vm_cfg[disk].split(",", 1)[0]
        expected = before + add_gib * _GIB
        if before_put is not None:
            try:
                before_put(requested, expected)
            except RuntimeError as exc:
                return ProvisionResult(ok=False, action=action, requested=requested, error=str(exc))
        # The one mutating PUT — provision token.
        stp, put_data, ep = await self._request(
            "PUT", f"/nodes/{cfg.node}/qemu/{cfg.vmid}/resize",
            params={"disk": disk, "size": f"+{add_gib}G"}, token=self._provision,
        )
        if stp != 200:
            return ProvisionResult(
                ok=False, action=action, requested=requested,
                before=_human(before), target_bytes=expected,
                error=f"resize PUT failed: {ep or stp}",
                definitely_refused=stp in (401, 403),
            )
        # The resize runs as an async PVE task: the 200 above only means
        # "accepted". When data is a UPID string, await the task so a resize
        # that FAILS in the worker (e.g. a storage permission error) is
        # reported as a failure — not misread as a slow-but-pending success by
        # the config re-read below.
        upid = put_data if isinstance(put_data, str) and put_data.startswith("UPID:") else ""
        if upid:
            if on_task is not None:
                on_task(upid)
            task_ok, exitstatus = await self._await_task(upid)
            if not task_ok:
                return ProvisionResult(
                    ok=False, action=action, requested=requested,
                    before=_human(before), target_bytes=expected, verified=False,
                    error=f"resize task failed: {exitstatus}",
                    upid=upid,
                )
        # Verify by re-read ONLY — never re-issue the PUT.
        after: int | None = None
        for _ in range(3):
            await asyncio.sleep(3)
            stc, vm_cfg2, _ec = await self._request(
                "GET", f"/nodes/{cfg.node}/qemu/{cfg.vmid}/config",
                params={"current": 1}, token=self._audit,
            )
            if stc == 200 and isinstance(vm_cfg2, dict):
                line = vm_cfg2.get(disk)
                if isinstance(line, str) and line.split(",", 1)[0] == volume:
                    after = self._disk_entries(vm_cfg2).get(disk)
                if after is not None and after >= expected:
                    break
        verified = after is not None and after >= expected
        return ProvisionResult(
            ok=verified, action=action, requested=requested,
            before=_human(before), after=_human(after),
            verified=verified, target_bytes=expected,
            upid=upid,
            error="" if verified else "resize issued but re-read did not confirm the new size",
        )

    # ── disk IO limits (provision token writes, audit token reads) ───────
    @staticmethod
    def _pending_entry(pending: Any, disk: str) -> dict | None:
        if not isinstance(pending, list):
            return None
        for entry in pending:
            if isinstance(entry, dict) and entry.get("key") == disk:
                return entry
        return None

    @classmethod
    def _limits_of_line(cls, disk: str, line: Any) -> dict[str, str] | None:
        return cls._disk_limits({disk: line}).get(disk) if isinstance(line, str) else None

    async def set_vm_disk_limits(
        self, disk: str, request: dict[str, str],
        before_put: Callable[[dict[str, str]], None],
    ) -> DiskLimitsResult:
        """Set ``request``'s limit keys on ``disk`` (#5161, spec A Decided 10-12).

        Reads the in-force config (``current=1``) for the line and its digest,
        then ``/pending`` (a disk with a pending change is refused; config is
        read first, so a change landing in between fails the digest). The line
        is re-sent with only the requested keys changed (AM-9), bound to that
        digest. Whatever the PUT returns, both are re-read and the outcome
        classed per AM-7 as amended by AM-10. Never retries, never raises.
        """
        cfg = self._config
        req = dict(request)
        base = f"/nodes/{cfg.node}/qemu/{cfg.vmid}"

        def refused(error: str, before: dict[str, str] | None = None) -> DiskLimitsResult:
            return DiskLimitsResult(
                outcome="refused", disk=disk, requested=req, before=before, error=error,
            )

        st, cur, e = await self._request(
            "GET", f"{base}/config", params={"current": 1}, token=self._audit,
        )
        if st != 200 or not isinstance(cur, dict):
            return refused(f"config read failed: {e or st}")
        line = cur.get(disk)
        digest = cur.get("digest")
        before = self._disk_limits(cur).get(disk)
        if before is None:
            return refused(f"disk {disk} not found on VM {cfg.vmid} (or a cdrom)")
        if not isinstance(digest, str) or not digest:
            return refused("config read carried no digest")
        stp, pending, ep = await self._request("GET", f"{base}/pending", token=self._audit)
        if stp != 200 or not isinstance(pending, list):
            return refused(f"pending read failed: {ep or stp}", before)
        entry = self._pending_entry(pending, disk)
        if entry and ("pending" in entry or "delete" in entry):
            return refused(
                f"{disk} already has a pending change; it applies at the next VM "
                "restart, or can be reverted in the Proxmox GUI", before,
            )
        errors = disk_limits.constraint_errors(disk_limits.merge(before, req))
        if errors:
            return refused("; ".join(errors), before)
        try:
            before_put(req)
        except Exception as exc:  # noqa: BLE001 - the callback's refusal stops the PUT
            return refused(f"not sent: {exc}", before)

        # The one mutating call: provision token.
        stw, _data, ew = await self._request(
            "PUT", f"{base}/config",
            params={disk: disk_limits.rewrite_line(line, req), "digest": digest},
            token=self._provision,
        )
        (sc, cur2, _e2), (sp, pend2, _e3) = await asyncio.gather(
            self._request("GET", f"{base}/config", params={"current": 1}, token=self._audit),
            self._request("GET", f"{base}/pending", token=self._audit),
        )
        after: dict[str, str] | None = None
        if sc == 200 and isinstance(cur2, dict) and sp == 200 and isinstance(pend2, list):
            after = self._disk_limits(cur2).get(disk)
            pend_entry = self._pending_entry(pend2, disk) or {}
            pend_limits = self._limits_of_line(disk, pend_entry.get("pending"))
            if disk_limits.values_match(after, req):
                outcome = "applied"
            elif disk_limits.values_match(pend_limits, req):
                outcome = "pending"
            elif stw not in (200, -1):
                outcome = "failed"
            else:
                outcome = "unverified"
        elif (stw == 500 and "checksum mismatch" in ew) or stw in (401, 403):
            # Raised before anything is written (AM-7): the digest check is a
            # plain die, returned as 500; a permission check precedes the write.
            outcome = "failed"
        else:
            # Any 400 may follow the pending write (a hotplug error, or a
            # stopped VM's apply error, AM-10), and a transport error may have
            # landed: without a re-read, nothing proves it did not.
            outcome = "unverified"
        if outcome == "applied" or (outcome == "pending" and stw == 200):
            error = ""
        elif ew:
            error = ew
        elif stw == 200:
            error = "PUT returned 200 but the re-read shows neither the in-force nor the pending values"
        else:
            error = f"re-read failed after PUT {stw}"
        return DiskLimitsResult(
            outcome=outcome, disk=disk, requested=req, before=before, after=after,
            attempted=True, error=error,
        )

    # ── grow memory (provision token, grow-only, may need reboot) ─────────
    async def grow_vm_memory(
        self, new_mib: int, before_put: Callable[[str, int | None], None] | None = None,
        on_task: Callable[[str], None] | None = None,
    ) -> ProvisionResult:
        action = "grow_vm_memory"
        requested = f"{new_mib}MiB"
        cfg = self._config
        st, vm_cfg, e = await self._request(
            "GET", f"/nodes/{cfg.node}/qemu/{cfg.vmid}/config", token=self._audit,
        )
        if st != 200 or not isinstance(vm_cfg, dict):
            return ProvisionResult(
                ok=False, action=action, requested=requested,
                error=f"pre-read failed: {e or st}",
            )
        current: int | None = None
        raw_mem = vm_cfg.get("memory")
        if raw_mem is not None:
            try:
                current = int(raw_mem)
            except (TypeError, ValueError):
                current = None
        if current is None:
            return ProvisionResult(
                ok=False, action=action, requested=requested,
                error="cannot read current VM memory",
            )
        if new_mib <= current:
            return ProvisionResult(
                ok=False, action=action, requested=requested,
                before=f"{current}MiB",
                error=f"grow-only: requested {new_mib} <= current {current} MiB",
            )
        if before_put is not None:
            try:
                before_put(requested, None)
            except RuntimeError as exc:
                return ProvisionResult(ok=False, action=action, requested=requested, error=str(exc))
        stp, put_data, ep = await self._request(
            "PUT", f"/nodes/{cfg.node}/qemu/{cfg.vmid}/config",
            params={"memory": new_mib}, token=self._provision,
        )
        if stp != 200:
            return ProvisionResult(
                ok=False, action=action, requested=requested,
                before=f"{current}MiB",
                error=f"config PUT failed: {ep or stp}",
                definitely_refused=stp in (401, 403),
            )
        # A config PUT is normally synchronous (data=null), but await defensively
        # if PVE ever returns a task UPID so a failed worker isn't misread as ok.
        upid = put_data if isinstance(put_data, str) and put_data.startswith("UPID:") else ""
        if upid:
            if on_task is not None:
                on_task(upid)
            task_ok, exitstatus = await self._await_task(upid)
            if not task_ok:
                return ProvisionResult(
                    ok=False, action=action, requested=requested,
                    before=f"{current}MiB", verified=False,
                    error=f"config task failed: {exitstatus}",
                    upid=upid,
                )
        # Confirm the config accepted the new value; the running VM needs a
        # reboot to actually use it (hotplug is off on this install → default
        # requires_reboot True unless /pending proves it took effect live).
        requires_reboot = True
        stq, pending, _eq = await self._request(
            "GET", f"/nodes/{cfg.node}/qemu/{cfg.vmid}/pending", token=self._audit,
        )
        if stq == 200 and isinstance(pending, list):
            for item in pending:
                if isinstance(item, dict) and item.get("key") == "memory":
                    # A 'pending' field differing from active 'value' = reboot needed.
                    requires_reboot = "pending" in item and str(
                        item.get("pending"),
                    ) != str(item.get("value"))
        # Verify the config now reads the new value (grow accepted).
        verified = False
        stc, vm_cfg2, _ec = await self._request(
            "GET", f"/nodes/{cfg.node}/qemu/{cfg.vmid}/config", token=self._audit,
        )
        if stc == 200 and isinstance(vm_cfg2, dict):
            try:
                verified = int(vm_cfg2.get("memory")) == new_mib
            except (TypeError, ValueError):
                verified = False
        return ProvisionResult(
            ok=verified, action=action, requested=requested,
            before=f"{current}MiB", after=f"{new_mib}MiB",
            verified=verified, requires_reboot=requires_reboot,
            upid=upid,
            error="" if verified else "memory PUT issued but re-read did not confirm",
        )

    # ── backups: two-phase vzdump + age + rotation ─────────────────────────
    def _backup_storage(self) -> str:
        return self._config.backup_storage or self._config.storage

    async def newest_backup_age_days(self) -> float | None:
        """Age in days of this VM's newest backup on the backup storage.

        Audit token (Datastore.Audit). None on any read failure or when no
        backup exists — the gate refuses on None when a recent backup is
        required, never assumes. Filters on the content entry's ``vmid``
        FIELD, never by volid substring (vmid-100 vs vmid-1000 collisions).
        """
        cfg = self._config
        st, items, _err = await self._request(
            "GET",
            f"/nodes/{cfg.node}/storage/{self._backup_storage()}/content",
            params={"content": "backup"},
            token=self._audit,
        )
        if st != 200 or not isinstance(items, list):
            return None
        newest: int | None = None
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                if int(item.get("vmid", -1)) != int(cfg.vmid):
                    continue
                ctime = int(item["ctime"])
            except (KeyError, TypeError, ValueError):
                continue
            if newest is None or ctime > newest:
                newest = ctime
        if newest is None:
            return None
        return max(0.0, (time.time() - newest) / 86400.0)

    async def vzdump_start(self, before_post: Callable[[str], None] | None = None) -> BackupStartResult:
        """Launch a vzdump of this VM (backup token). Returns the UPID only.

        Deliberately NOT awaited here: a full-VM dump runs for tens of
        minutes+. ``prune-backups`` is NOT passed inline — that parameter
        requires Datastore.Allocate; rotation uses the standalone prunebackups
        endpoint (owner semantics) after verification instead.
        """
        cfg = self._config
        requested = f"vzdump vmid {cfg.vmid} -> {self._backup_storage()}"
        if not self._backup:
            return BackupStartResult(
                ok=False, requested=requested, attempted=False,
                error="no backup token configured (PROXMOX_BACKUP_TOKEN)",
            )
        if before_post is not None:
            try:
                before_post(requested)
            except RuntimeError as exc:
                return BackupStartResult(ok=False, requested=requested, error=str(exc))
        st, data, err = await self._request(
            "POST", f"/nodes/{cfg.node}/vzdump",
            params={
                "vmid": cfg.vmid,
                "storage": self._backup_storage(),
                "mode": "snapshot",
                "compress": "zstd",
            },
            token=self._backup,
        )
        if st != 200 or not (isinstance(data, str) and data.startswith("UPID:")):
            return BackupStartResult(
                ok=False, requested=requested, attempted=True,
                error=f"vzdump POST failed: {err or st}",
                definitely_refused=st in (401, 403),
            )
        return BackupStartResult(ok=True, upid=data, requested=requested, attempted=True)

    async def vzdump_status(self, upid: str) -> BackupStatus:
        """Single verify probe for a started vzdump (audit token, no loop).

        verified = task ``exitstatus == OK`` AND a content entry for this vmid
        with ``ctime >= `` the UPID's own starttime (corroboration that the
        backup actually landed on the datastore). A probe that cannot tell
        returns ``unknown`` — the CALLER treats that as transient and retries;
        only the task's own terminal non-OK exitstatus is ``failed``.
        """
        cfg = self._config
        encoded = urllib.parse.quote(upid, safe="")
        st, data, err = await self._request(
            "GET", f"/nodes/{cfg.node}/tasks/{encoded}/status", token=self._audit,
        )
        if st != 200 or not isinstance(data, dict):
            return BackupStatus(state="unknown", detail=err or f"status read {st}")
        if data.get("status") != "stopped":
            return BackupStatus(state="running", detail="task still running")
        exitstatus = str(data.get("exitstatus") or "").strip()
        if exitstatus != "OK":
            return BackupStatus(
                state="failed", detail=f"task exitstatus: {exitstatus or 'unreported'}",
            )
        # Task says OK — corroborate on the datastore, anchored to the task's
        # own start time (restart-safe; no persisted state, no age heuristic).
        started = self._upid_starttime(upid)
        if started is None:
            raw = data.get("starttime")
            started = raw if isinstance(raw, int) else None
        stc, items, cerr = await self._request(
            "GET",
            f"/nodes/{cfg.node}/storage/{self._backup_storage()}/content",
            params={"content": "backup"},
            token=self._audit,
        )
        if stc != 200 or not isinstance(items, list):
            # Task finished OK but this probe can't see the datastore — let the
            # caller retry rather than declaring either outcome.
            return BackupStatus(
                state="unknown",
                detail=f"task OK; content corroboration unavailable ({cerr or stc})",
            )
        best_volid, best_ctime = "", None
        for item in items:
            if not isinstance(item, dict):
                continue
            try:
                if int(item.get("vmid", -1)) != int(cfg.vmid):
                    continue
                ctime = int(item["ctime"])
            except (KeyError, TypeError, ValueError):
                continue
            if started is not None and ctime < started:
                continue
            if best_ctime is None or ctime > best_ctime:
                best_ctime, best_volid = ctime, str(item.get("volid", ""))
        if best_ctime is None:
            # OK task but no new backup visible yet (listing lag is possible) —
            # transient for the caller; a persistent mismatch ends UNVERIFIED
            # at the wall bound, which is the honest outcome.
            return BackupStatus(
                state="unknown", detail="task OK but no new backup visible for this vmid yet",
            )
        return BackupStatus(
            state="verified", volid=best_volid,
            age_days=max(0.0, (time.time() - best_ctime) / 86400.0),
            detail="task OK; new backup visible",
        )

    async def prune_backups(self) -> tuple[bool, str]:
        """Rotate this VM's backups to ``backup_keep_last`` (backup token).

        Standalone prunebackups endpoint — owner semantics (VM.Backup +
        Datastore.AllocateSpace), unlike the inline vzdump ``prune-backups``
        param which would demand Datastore.Allocate. Dry-run GET first for the
        log, then the pruning POST, awaited (pruning is seconds, not minutes).
        """
        cfg = self._config
        if not self._backup:
            return False, "no backup token configured (PROXMOX_BACKUP_TOKEN)"
        keep = max(1, int(cfg.backup_keep_last))
        params = {
            "prune-backups": f"keep-last={keep}",
            "type": "qemu",
            "vmid": cfg.vmid,
        }
        path = f"/nodes/{cfg.node}/storage/{self._backup_storage()}/prunebackups"
        std, dry, _derr = await self._request("GET", path, params=params, token=self._audit)
        if std == 200 and isinstance(dry, list):
            doomed = [d.get("volid") for d in dry
                      if isinstance(d, dict) and d.get("mark") == "remove"]
            logger.info("prune dry-run (keep-last=%d): removing %s", keep, doomed or "nothing")
        stp, data, err = await self._request("POST", path, params=params, token=self._backup)
        if stp != 200:
            return False, f"prune POST failed: {err or stp}"
        if isinstance(data, str) and data.startswith("UPID:"):
            task_ok, exitstatus = await self._await_task(data)
            if not task_ok:
                return False, f"prune task failed: {exitstatus}"
        return True, f"pruned to keep-last={keep}"

