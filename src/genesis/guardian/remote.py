"""GuardianRemote — CONTAINER-SIDE. Guardrailed SSH interface to host VM Guardian.

# GROUNDWORK(guardian-bidirectional): Container↔Host monitoring link

CONSTRAINT: This class ONLY calls guardian-gateway.sh operations via
command-restricted SSH. The SSH key on the host is locked to the gateway
script via an authorized_keys ``command=`` directive — even if this code
tried to run arbitrary commands, the host would reject them. OpenSSH
enforces this restriction, not our code.

Gateway allowlist: restart-timer, pause, resume, status, reset-state, version,
update, sync-gateway, redeploy, update-cc, update-node, test-approval, test-alert,
disk-status, host-profile, cc-tmp-apply, reharden-key, ping, provision-status,
provision-grow-disk, provision-grow-memory, provision-disk-limits, provision-vzdump,
provision-vzdump-status, storage-expand, grow-root,
set-container-limits, sent-log, set-timezone, bundle-status, ram-status,
canary-status.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from genesis.util.proc_kill import kill_process_group, reap_bounded

logger = logging.getLogger(__name__)

# Client-side validation (defense in depth — the gateway re-validates too).
_DISK_RE = re.compile(r"(scsi|virtio|sata)[0-9]{1,2}")
_LIMITS_DISK_RE = re.compile(r"(scsi|virtio|sata|ide)[0-9]{1,2}")
# One shared strict UPID charset, mirrored byte-for-byte by the gateway's
# bash regex (parity-tested): ':' '@' '!' are real UPID bytes, but nothing
# shell-active (whitespace/quotes/;/$) is admitted, and it is always expanded
# quoted on the host side.
_UPID_RE = re.compile(r"UPID:[A-Za-z0-9:@!._\-]{10,220}")

# Per-verb SSH wait timeouts. The grow/expand verbs run long host-side (a disk
# grow + LVM absorb), so the client waits slightly LONGER than the gateway's own
# `timeout N` so the gateway's timeout fires first with a clean JSON error
# rather than the client killing the connection mid-op.
_STATUS_TIMEOUT = 70.0       # gateway: timeout 60
# version now also runs `claude auth status` (node startup + a network round-trip,
# bounded host-side by `timeout 15`) on top of claude/node/git version reads, so
# the 10s instance default is too tight — a slow verb would return `unreachable`
# and silently skip EVERY drift/authkey/cc-auth reconciler that reuses this call.
_VERSION_TIMEOUT = 30.0      # gateway version verb: auth-status probe + version reads
_HOST_PROFILE_TIMEOUT = 50.0  # gateway: timeout 45 (pool lvs + incus probes)
_GROW_DISK_TIMEOUT = 660.0   # gateway: timeout 600 (PVE resize + storage-expand)
_GROW_MEM_TIMEOUT = 180.0    # gateway: timeout 120 (config PUT + pending check)
_DISK_LIMITS_TIMEOUT = 660.0  # gateway: timeout 600 (four reads, one config PUT, re-read)
_VZDUMP_TIMEOUT = 330.0      # gateway: timeout 300 (start: gate+POST / status:
                             # probe + on-verify prune task) — NEVER the backup
                             # itself; that runs host-side under its own UPID
_EXPAND_TIMEOUT = 660.0      # gateway: timeout 600 (pvresize + autoextend profile)
_GROW_ROOT_TIMEOUT = 330.0   # gateway: timeout 300 (incus LV + fs online resize)
_SET_LIMITS_TIMEOUT = 70.0   # gateway: timeout 60 (incus config set + verify)
_SENT_LOG_TIMEOUT = 20.0     # gateway: timeout 15 (read a bounded local JSONL;
                             # short, since it runs inside the awareness tick)


async def _reap(proc: asyncio.subprocess.Process) -> None:
    """SIGKILL an ssh child and wait for it — boundedly.

    Process.wait() returns only once every pipe is closed, so a grandchild that
    inherited them (an ssh ProxyCommand, say) would hold the caller past its own
    deadline: MEASURED, a child spawning `sleep 8 &` held an 0.5 s deadline for
    8 s. The kill is already sent; the bound only stops the wait hanging on pipes.
    """
    # ssh runs in its own session, so its pid is its process group: the group
    # kill also ends a ProxyCommand/ProxyJump helper, which a kill of the ssh pid
    # alone left holding the pipes (review, round 2). The shared helper guards
    # pid <= 1 and a refused killpg (round-2 audit).
    kill_process_group(proc)
    await reap_bounded(proc, 5)


class GuardianRemote:
    """SSH interface to the Guardian gateway on the host VM.

    All connection parameters are read from config — no hardcoded defaults
    for host_ip or host_user. If config is missing, the caller should not
    instantiate this class.
    """

    def __init__(
        self,
        host_ip: str,
        host_user: str,
        key_path: str = "~/.ssh/genesis_guardian_ed25519",
        timeout: float = 10.0,
    ) -> None:
        if not host_ip or not host_user:
            raise ValueError("host_ip and host_user are required")
        self._host_ip = host_ip
        self._host_user = host_user
        self._key_path = str(Path(key_path).expanduser())
        self._timeout = timeout

    async def _ssh_command(
        self, command: str, timeout: float | None = None,
    ) -> tuple[bool, str]:
        """Run a command via SSH to the guardian gateway.

        Returns (success, raw_stdout). The gateway returns JSON for all
        operations; failures return JSON on stderr with exit code 1.

        ``timeout`` overrides the instance default for verbs that legitimately
        run long (a disk grow + storage-expand can take minutes host-side).
        The ConnectTimeout stays pinned to the short instance default — only
        the post-connect wait is extended.
        """
        wait_timeout = timeout if timeout is not None else self._timeout
        cmd = [
            "ssh",
            "-i", self._key_path,
            "-o", "StrictHostKeyChecking=accept-new",
            "-o", f"ConnectTimeout={int(self._timeout)}",
            "-o", "BatchMode=yes",
        ]
        # Pin the address family for a v4 literal or a hostname so a dual-stack
        # resolution can't flip which source address the host's sshd sees — the
        # address the guardian key's from= is matched against. A v6 literal
        # (contains ':') is left alone: forcing inet would break the connection.
        if ":" not in self._host_ip:
            cmd += ["-o", "AddressFamily=inet"]
        cmd += [
            f"{self._host_user}@{self._host_ip}",
            command,
        ]
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,  # its own process group, for _reap
            )
            stdout, stderr = await asyncio.wait_for(
                proc.communicate(), timeout=wait_timeout + 5,
            )
            output = stdout.decode().strip() or stderr.decode().strip()
            return proc.returncode == 0, output
        except asyncio.CancelledError:
            # A caller's own deadline (an outer wait_for) cancelled us: the timeout
            # branch below never runs, so reap the child here or it outlives the call.
            # Even when ssh itself has exited: a helper it started can still hold
            # the pipes, and the kernel keeps the group until its last member dies.
            if proc is not None:
                await _reap(proc)
            raise
        except TimeoutError:
            # Kill the orphaned SSH process to prevent accumulation
            await _reap(proc)
            logger.warning(
                "SSH to %s@%s timed out after %.0fs",
                self._host_user, self._host_ip, wait_timeout,
            )
            return False, "timeout"
        except OSError as exc:
            logger.warning("SSH command failed: %s", exc)
            return False, str(exc)

    async def status(self) -> dict:
        """Query Guardian state from the host."""
        ok, output = await self._ssh_command("status")
        if ok:
            try:
                return json.loads(output)
            except json.JSONDecodeError:
                logger.warning("Guardian status returned non-JSON: %s", output[:200])
                return {"current_state": "unknown", "raw": output[:200]}
        return {"current_state": "unreachable", "error": output[:200]}

    async def restart(self) -> bool:
        """Restart the Guardian timer on the host. Returns True on success."""
        ok, output = await self._ssh_command("restart-timer")
        if ok:
            logger.info("Guardian restart-timer succeeded: %s", output[:200])
        else:
            logger.error("Guardian restart-timer failed: %s", output[:200])
        return ok

    async def pause(self) -> bool:
        """Pause Guardian checks on the host."""
        ok, output = await self._ssh_command("pause")
        if not ok:
            logger.error("Guardian pause failed: %s", output[:200])
        return ok

    async def resume(self) -> bool:
        """Resume Guardian checks on the host."""
        ok, output = await self._ssh_command("resume")
        if not ok:
            logger.error("Guardian resume failed: %s", output[:200])
        return ok

    async def version(self) -> dict:
        """Query Guardian version info (CC, Node, code) from the host."""
        ok, output = await self._ssh_command("version", timeout=_VERSION_TIMEOUT)
        if ok:
            try:
                return json.loads(output)
            except json.JSONDecodeError:
                logger.warning("Guardian version returned non-JSON: %s", output[:200])
                return {"cc_version": "unknown", "raw": output[:200]}
        return {"cc_version": "unreachable", "error": output[:200]}

    async def reset_state(self) -> dict:
        """Reset Guardian state to HEALTHY when stuck in confirmed_dead.

        The gateway only allows reset from stuck states (confirmed_dead,
        recovering, recovered). Returns the previous state on success.
        """
        ok, output = await self._ssh_command("reset-state")
        if ok:
            try:
                return json.loads(output)
            except json.JSONDecodeError:
                logger.warning("Guardian reset-state returned non-JSON: %s", output[:200])
                return {"ok": True, "raw": output[:200]}
        logger.error("Guardian reset-state failed: %s", output[:200])
        return {"ok": False, "error": output[:200]}

    async def update(self) -> dict:
        """Pull latest code on the host. Returns old/new commit hashes."""
        ok, output = await self._ssh_command("update")
        if ok:
            try:
                return json.loads(output)
            except json.JSONDecodeError:
                logger.warning("Guardian update returned non-JSON: %s", output[:200])
                return {"ok": False, "raw": output[:200]}
        logger.error("Guardian update failed: %s", output[:200])
        return {"ok": False, "error": output[:200]}

    async def sync_gateway(self) -> dict:
        """Redeploy the gateway script from the install dir, without a git pull.

        Recovery lever for a stale/frozen deployed gateway when the `update`
        self-update path is unavailable. Returns old/new sha on success.
        """
        ok, output = await self._ssh_command("sync-gateway")
        if ok:
            try:
                return json.loads(output)
            except json.JSONDecodeError:
                logger.warning("Guardian sync-gateway returned non-JSON: %s", output[:200])
                return {"ok": True, "raw": output[:200]}
        logger.error("Guardian sync-gateway failed: %s", output[:200])
        return {"ok": False, "error": output[:200]}

    async def reharden_key(self) -> dict:
        """Re-harden the guardian authorized_keys line on the host.

        The verb rewrites the key line to the canonical hardened options with a
        self-proving ``from=`` and arms a 120s dead-man's-switch that restores
        the previous file unless a fresh connection confirms the rewrite works.
        When the line actually changed we make that confirming connection HERE:
        a second call over a brand-new SSH process. Its success proves the
        rewritten key still authenticates AND cancels the pending restore
        (a no-op idempotent second reharden). If the confirm fails, we do NOT
        claim success — the host's switch will restore the known-good file, and
        we surface ``restore_pending`` so the next reconciler tick (5 min, well
        past the 120s window) observes the outcome rather than a wedge.

        Unlike sync-gateway, a non-JSON response is treated as failure: we must
        not guess whether the key file changed.
        """
        ok, output = await self._ssh_command("reharden-key")
        if not ok:
            logger.error("Guardian reharden-key failed: %s", output[:200])
            return {"ok": False, "error": output[:200]}
        try:
            result = json.loads(output)
        except json.JSONDecodeError:
            logger.warning("Guardian reharden-key returned non-JSON: %s", output[:200])
            return {"ok": False, "error": "non-JSON response", "raw": output[:200]}

        if not result.get("changed"):
            return result  # idempotent no-op — nothing to confirm

        # The line changed: prove it works with a fresh connection. This second
        # call is idempotent (changed:false) and cancels the restore switch.
        confirm_ok, confirm_out = await self._ssh_command("reharden-key")
        if confirm_ok:
            result["confirmed"] = True
            logger.info("Guardian reharden-key confirmed via fresh connection")
        else:
            result["ok"] = False
            result["confirmed"] = False
            result["restore_pending"] = True
            logger.error(
                "Guardian reharden-key confirm FAILED (%s) — host dead-man's-"
                "switch will restore the previous key", confirm_out[:200],
            )
        return result

    # ── provisioning executors (EXECUTE-ONLY — approval is the caller's job) ──
    # These invoke the host execute-core (fresh re-check + one attempt +
    # ledger) with NO Telegram gate. The container obtains APPROVE via its own
    # bot BEFORE calling these (see provisioning.container.coordinate_grow_*).

    @staticmethod
    def _as_json(ok: bool, output: str, action: str) -> dict:
        try:
            parsed = json.loads(output)
        except json.JSONDecodeError:
            if not ok:
                return {"ok": False, "action": action, "error": output[:300]}
            logger.warning("Guardian %s returned non-JSON: %s", action, output[:200])
            return {"ok": False, "action": action,
                    "error": "non-JSON response", "raw": output[:300]}
        if ok:
            return parsed
        # Preserve the provider handle when local result persistence fails.
        if isinstance(parsed, dict) and parsed.get("stage") in (
            "ledger_unavailable", "reconciliation_required", "busy",
        ):
            return {**parsed, "ok": False, "action": action}
        return {"ok": False, "action": action, "error": output[:300]}

    async def provision_status(self) -> dict:
        """Read-only host capacity (audit token). No approval, no mutation."""
        ok, out = await self._ssh_command("provision-status", timeout=_STATUS_TIMEOUT)
        return self._as_json(ok, out, "provision-status")

    async def host_profile(self) -> dict:
        """Read-only host body-schema blob for the infra_profile host plane.

        Returns the gateway's JSON verbatim on success. A pre-redeploy gateway
        answers ``denied`` (its unknown-verb default) — that surfaces here as
        ``{"ok": False, "error": "denied"}``, which the host-plane collector
        renders as plane-unavailable. No approval, no mutation.
        """
        ok, out = await self._ssh_command("host-profile", timeout=_HOST_PROFILE_TIMEOUT)
        return self._as_json(ok, out, "host-profile")

    async def bundle_status(self) -> dict:
        """Read-only offline repo-bundle archive status (F.4).

        Lists the host-only archived ``git bundle`` copies + the newest stamp so
        the container can confirm its offline re-clone lifeline exists and how
        fresh it is. A pre-redeploy gateway answers ``denied`` (its unknown-verb
        default) → ``{"ok": False, "error": "denied"}``. No approval, no mutation.
        """
        ok, out = await self._ssh_command("bundle-status", timeout=_STATUS_TIMEOUT)
        return self._as_json(ok, out, "bundle-status")

    async def canary_status(self) -> dict:
        """Read-only: the recovery brain's CC auth canary and the guardian's deployed_at.

        Returns the gateway's JSON (``canary`` is the last result or None when it
        never ran; ``guardian_deployed_at`` is None when unknown). Never runs the
        canary. A gateway older than the verb answers its unknown-verb default,
        which is reported as ``predates canary-status``.
        """
        ok, out = await self._ssh_command("canary-status", timeout=_STATUS_TIMEOUT)
        if not ok and _gateway_denied(out):
            return {"ok": False, "action": "canary-status",
                    "error": "gateway predates canary-status (redeploy the guardian)"}
        return self._as_json(ok, out, "canary-status")

    async def ram_status(self) -> dict:
        """Read-only RAM view (E-rest PR-E1) — what the guardian's out-of-band
        RAM alert sees: container cgroup + host-VM axes and the worst-of tier.

        Returns the gateway's JSON verbatim on success. A pre-redeploy gateway
        answers ``denied`` (its unknown-verb default) -> ``{"ok": False,
        "error": "denied"}``. No approval, no mutation.
        """
        ok, out = await self._ssh_command("ram-status", timeout=_STATUS_TIMEOUT)
        return self._as_json(ok, out, "ram-status")

    async def sent_log(self, since: float) -> tuple[bool, str]:
        """Read-only: alerts the guardian delivered since ``since`` (epoch s).

        Returns the raw ``(ok, output)``: JSON lines plus a terminal ok line,
        parsed and validated by ``guardian/sent_log_ingest.py``. A pre-redeploy
        gateway answers ``denied`` (its unknown-verb default) and one whose src
        predates the verb answers a skew error; both arrive as ``ok=False``.
        """
        if not (0 <= since < 1e10):
            return False, "invalid since"
        # Exactly the shape the gateway admits: <=10 integer digits, 6 fraction.
        return await self._ssh_command(
            f"sent-log --since {since + 0.0:.6f}", timeout=_SENT_LOG_TIMEOUT,
        )

    async def request_grow_disk(self, disk: str, add_gib: int) -> dict:
        """EXECUTE a pre-approved VM disk grow + absorb into the thin pool."""
        if not _DISK_RE.fullmatch(disk):
            return {"ok": False, "action": "provision-grow-disk",
                    "error": f"invalid disk {disk!r}"}
        if not 1 <= add_gib <= 999:
            return {"ok": False, "action": "provision-grow-disk",
                    "error": f"invalid GiB {add_gib} (1-999)"}
        ok, out = await self._ssh_command(
            f"provision-grow-disk {disk} {add_gib}", timeout=_GROW_DISK_TIMEOUT,
        )
        return self._as_json(ok, out, "provision-grow-disk")

    async def request_disk_limits(self, disk: str, limits: str) -> dict:
        """EXECUTE a pre-approved IO limit change on one VM disk (#5161).

        The guardian prints its result as JSON on stdout whatever its exit
        code, so a refused, failed or unverified outcome arrives as fields, not
        as a cut error string. A reply that is not JSON (an SSH timeout or a
        lost connection) proves nothing about whether the guardian ran, so it
        reads ``unverified``.
        """
        from genesis.guardian.provisioning import disk_limits

        if not _LIMITS_DISK_RE.fullmatch(disk):
            return {"ok": False, "action": "set_disk_limits", "outcome": "refused",
                    "error": f"invalid disk {disk!r}"}
        try:
            disk_limits.parse_request(limits)
        except disk_limits.RequestError as exc:
            return {"ok": False, "action": "set_disk_limits", "outcome": "refused",
                    "error": str(exc)}
        ok, out = await self._ssh_command(
            f"provision-disk-limits {disk} {limits}", timeout=_DISK_LIMITS_TIMEOUT,
        )
        try:
            result = json.loads(out)
        except json.JSONDecodeError:
            result = None
        if isinstance(result, dict) and result.get("outcome"):
            return result
        if isinstance(result, dict) and result.get("stage") in (
            "ledger_unavailable", "reconciliation_required", "busy",
        ):
            return {**result, "ok": False, "action": "set_disk_limits", "outcome": "refused",
                    "disk": disk, "requested": limits}
        if isinstance(result, dict) and result.get("error") == "denied":
            # The gateway's unknown-verb answer: it predates this verb, nothing ran.
            return {"ok": False, "action": "set_disk_limits", "outcome": "refused",
                    "disk": disk, "requested": limits,
                    "error": "the host gateway does not know this verb yet (redeploy the guardian)"}
        return {"ok": False, "action": "set_disk_limits", "outcome": "unverified",
                "disk": disk, "requested": limits,
                "error": f"no result from the guardian ({out[:200] or 'empty reply'}); "
                         "the change may or may not have been made"
                         + ("" if ok else " (the call did not complete)")}

    async def request_grow_memory(self, new_mib: int) -> dict:
        """EXECUTE a pre-approved VM memory grow (requires a later VM reboot)."""
        if not 100 <= new_mib <= 999999:
            return {"ok": False, "action": "provision-grow-memory",
                    "error": f"invalid MiB {new_mib} (100-999999)"}
        ok, out = await self._ssh_command(
            f"provision-grow-memory {new_mib}", timeout=_GROW_MEM_TIMEOUT,
        )
        return self._as_json(ok, out, "provision-grow-memory")

    async def request_vzdump_start(self) -> dict:
        """EXECUTE a pre-approved backup START (phase 1 — returns the UPID).

        The gateway verb only launches the vzdump (ledger-at-start host-side);
        the backup itself runs for tens of minutes+ under PVE. Poll
        :meth:`request_vzdump_status` to verify.
        """
        ok, out = await self._ssh_command("provision-vzdump", timeout=_VZDUMP_TIMEOUT)
        return self._as_json(ok, out, "provision-vzdump")

    async def request_vzdump_status(self, upid: str = "") -> dict:
        """One verify probe (phase 2). No upid = resume latest in-flight.

        The JSON's ``state`` is the contract: running/unknown = transient
        (retry on the caller's cadence), verified/failed = terminal. Transport
        failures surface as ``{"ok": False, "error": ...}`` — treat those as
        transient too (S7 discipline), never as a failed backup.
        """
        if upid and not _UPID_RE.fullmatch(upid):
            return {"ok": False, "action": "provision-vzdump-status",
                    "error": f"invalid UPID {upid[:60]!r}"}
        cmd = f"provision-vzdump-status {upid}" if upid else "provision-vzdump-status"
        ok, out = await self._ssh_command(cmd, timeout=_VZDUMP_TIMEOUT)
        # A terminally-FAILED task makes the host verb emit ok:false → SSH exits
        # nonzero. But its JSON body still carries the authoritative ``state``
        # ("failed"), and the poller keys on that to STOP + notify once. Parse
        # the body regardless of exit code so a determined terminal state is
        # never mistaken for a transient transport error (a real SSH/timeout
        # failure yields non-JSON and falls through to the transient form).
        try:
            parsed = json.loads(out)
        except (json.JSONDecodeError, TypeError):
            parsed = None
        if isinstance(parsed, dict) and "state" in parsed:
            return parsed
        return self._as_json(ok, out, "provision-vzdump-status")

    async def storage_expand(self) -> dict:
        """Absorb an already-grown virtual disk into the LVM-thin pool."""
        ok, out = await self._ssh_command("storage-expand", timeout=_EXPAND_TIMEOUT)
        return self._as_json(ok, out, "storage-expand")

    async def request_grow_root(self, new_gb: int) -> dict:
        """EXECUTE a pre-approved container root grow to <new_gb> GB total."""
        if not 1 <= new_gb <= 9999:
            return {"ok": False, "action": "grow-root",
                    "error": f"invalid GB {new_gb} (1-9999)"}
        ok, out = await self._ssh_command(
            f"grow-root {new_gb}", timeout=_GROW_ROOT_TIMEOUT,
        )
        return self._as_json(ok, out, "grow-root")

    async def request_set_container_limits(
        self, mem_mib: int | None, cpu: int | None,
    ) -> dict:
        """EXECUTE a pre-approved cgroup limit raise (grow-only). None = unchanged."""
        if mem_mib is not None and not 100 <= mem_mib <= 9999999:
            return {"ok": False, "action": "set-container-limits",
                    "error": f"invalid mem_mib {mem_mib} (100-9999999)"}
        if cpu is not None and not 1 <= cpu <= 999:
            return {"ok": False, "action": "set-container-limits",
                    "error": f"invalid cpu {cpu} (1-999)"}
        if mem_mib is None and cpu is None:
            return {"ok": False, "action": "set-container-limits",
                    "error": "nothing to do (both axes None)"}
        mem_tok = str(mem_mib) if mem_mib is not None else "-"
        cpu_tok = str(cpu) if cpu is not None else "-"
        ok, out = await self._ssh_command(
            f"set-container-limits {mem_tok} {cpu_tok}", timeout=_SET_LIMITS_TIMEOUT,
        )
        return self._as_json(ok, out, "set-container-limits")


def _gateway_denied(output: str) -> bool:
    """True only for the gateway's own unknown-verb answer, never for an ssh
    error (``Permission denied (publickey)``), which reaches the caller too."""
    try:
        return json.loads(output).get("error") == "denied"
    except (ValueError, AttributeError):
        return False


# The changes that can break CC auth, as the canary-status verb reports them.
_CANARY_CHANGES = ("guardian_deployed_at", "cc_binary_changed_at", "cc_token_changed_at")


def canary_freshness(payload: dict) -> str:
    """``yes`` when the canary last ran at or after every reported change (the
    guardian deploy, the CC binary it ran, the token), ``no`` when any change is
    newer, the synced token present at its run has since been removed, or its
    recorded binary path now reaches a different file, ``unknown`` when the
    run time, the deploy time or the CC binary's time is missing: a binary the
    canary did not record (a result from before it recorded one) or that has
    since vanished, or a deploy_state.json read torn by a deploy in progress, is
    never read as "unchanged". Only the token time may be absent (an install with
    no synced token file is normal), and then it is skipped."""
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        return "unknown"
    canary = payload.get("canary")
    try:
        last = datetime.fromisoformat(canary.get("last_run_at") if isinstance(canary, dict) else None)
        changes = [datetime.fromisoformat(v) for k in _CANARY_CHANGES if isinstance(v := payload.get(k), str)]
        if any(last < c for c in changes):
            return "no"
        # A removed file leaves no ctime to compare, so removal is its own change.
        if canary.get("cc_token_present") is True and payload.get("cc_token_present") is False:
            return "no"
        # The recorded path now reaches a different file (a symlinked directory in
        # it repointed, or a version directory swapped): no ctime it walks moves.
        ran, now = canary.get("cc_binary_id"), payload.get("cc_binary_id")
        if isinstance(ran, list) and isinstance(now, list) and ran != now:
            return "no"
        required = ("guardian_deployed_at", "cc_binary_changed_at")
        return "yes" if all(isinstance(payload.get(k), str) for k in required) else "unknown"
    except (TypeError, ValueError):
        return "unknown"


def canary_verified(payload: dict) -> str:
    """``yes`` only when the result is fresh AND the run passed; ``no`` when the
    last run failed (fresh or not: nothing verified it), or it is stale;
    ``unknown`` when freshness cannot be told of a run that passed."""
    canary = payload.get("canary") if isinstance(payload, dict) else None
    if isinstance(canary, dict) and payload.get("ok") is True and canary.get("ok") is False:
        return "no"
    fresh = canary_freshness(payload)
    if fresh != "yes":
        return "no" if fresh == "no" else "unknown"
    return "yes" if payload["canary"].get("ok") is True else "no"


# The read-only verbs the CLI exposes: what a session needs to verify a deploy.
_CLI_VERBS = {"canary-status": "canary_status", "status": "status", "version": "version"}
_REMOTE_CONFIG = Path.home() / ".genesis" / "guardian_remote.yaml"
_DEFAULT_KEY = "~/.ssh/genesis_guardian_ed25519"


def main(
    argv: list[str] | None = None,
    *,
    config_path: Path | None = None,
    remote_factory: Callable[[str, str, str], object] | None = None,
) -> int:
    """``python -m genesis.guardian.remote canary-status|status|version``: print the
    gateway's JSON for one read-only verb (canary-status adds ``fresh:`` and
    ``verified:`` lines). Exit 0 when the gateway answered, 1 with no usable host
    link or when the call failed (``ok: false``, unreachable), 2 on usage."""
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1 or argv[0] not in _CLI_VERBS:
        print(f"usage: python -m genesis.guardian.remote {{{'|'.join(_CLI_VERBS)}}}", file=sys.stderr)
        return 2
    path = config_path or _REMOTE_CONFIG
    try:
        import yaml

        config = yaml.safe_load(path.read_text()) or {}
    except FileNotFoundError:
        print(f"no host link configured ({path.name} absent)", file=sys.stderr)
        return 1
    except Exception as exc:  # noqa: BLE001 — any unreadable config is "no host link"
        print(f"cannot read {path.name}: {type(exc).__name__}", file=sys.stderr)
        return 1
    host_ip, host_user = config.get("host_ip"), config.get("host_user")
    if not host_ip or not host_user:
        print(f"{path.name} lacks host_ip/host_user", file=sys.stderr)
        return 1
    # Both go into ssh's argv as "user@ip": a leading "-" would be read as an option.
    if not all(isinstance(v, str) and re.fullmatch(r"[A-Za-z0-9._:-]+", v) and not v.startswith("-")
               for v in (host_ip, host_user)):
        print(f"{path.name} has an invalid host_ip/host_user", file=sys.stderr)
        return 1
    factory = remote_factory or (lambda ip, user, key: GuardianRemote(host_ip=ip, host_user=user, key_path=key))
    remote = factory(host_ip, host_user, config.get("ssh_key") or _DEFAULT_KEY)
    payload = asyncio.run(getattr(remote, _CLI_VERBS[argv[0]])())
    print(json.dumps(payload, indent=2))
    if argv[0] == "canary-status":
        print(f"fresh: {canary_freshness(payload)}")
        print(f"verified: {canary_verified(payload)}")
    # ok:false, unreachable, or a reply the client could not parse ("raw"/"error").
    failed = (not isinstance(payload, dict) or payload.get("ok") is False
              or "unreachable" in (payload.get("current_state"), payload.get("cc_version"))
              or "raw" in payload or "error" in payload)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
