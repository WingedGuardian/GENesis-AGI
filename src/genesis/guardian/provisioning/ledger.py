"""Provisioning ledger + proposal state (atomic, 0600).

``ledger.json`` records every EXECUTED mutation (a PUT/POST was issued) —
verified or not — so the weekly rate caps count real hypervisor changes,
including ones that didn't verify (an unverified mutation may well have landed).
Rate caps are per action CLASS (``actions_in_window(action_prefix=...)``):
grows and backups have separate budgets so neither starves the other.
``proposal_state.json`` holds the autonomous-propose damper timestamp so a
sustained pool-crit doesn't re-propose every tick.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from genesis.util.atomic import atomic_write_text

logger = logging.getLogger(__name__)


class LedgerUnavailable(RuntimeError):
    """An existing ledger cannot be trusted as a record of mutations."""


class ProvisioningBusy(RuntimeError):
    """Another approved operation holds this action class's execution lock."""


class ProvisioningLedger:
    def __init__(self, state_dir: Path | str) -> None:
        self._dir = Path(state_dir).expanduser() / "provisioning"
        self._ledger = self._dir / "ledger.json"
        self._lock = self._dir / "ledger.lock"
        self._proposal = self._dir / "proposal_state.json"

    # ── io ────────────────────────────────────────────────────────────────
    def _read_json(self, path: Path, default: Any) -> Any:
        try:
            if not path.exists():
                return default
            return json.loads(path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("provisioning ledger read failed (%s): %s", path, exc)
            return default

    def _atomic_write(self, path: Path, obj: Any) -> bool:
        try:
            atomic_write_text(path, json.dumps(obj, indent=2), encoding="utf-8")
            if path == self._ledger:
                # A published intent must also survive power loss before a PUT.
                for directory in (self._dir, self._dir.parent):
                    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
                    try:
                        os.fsync(fd)
                    finally:
                        os.close(fd)
            return True
        except OSError as exc:
            logger.warning("provisioning ledger write failed (%s): %s", path, exc)
            return False

    def _read_entries(self) -> list[dict[str, Any]]:
        try:
            entries = json.loads(self._ledger.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            if self._ledger.is_symlink():
                raise LedgerUnavailable("provisioning ledger target is missing") from exc
            return []
        except (OSError, ValueError) as exc:
            raise LedgerUnavailable("cannot read the provisioning ledger") from exc
        if not isinstance(entries, list):
            raise LedgerUnavailable("provisioning ledger must contain a list of actions")
        for entry in entries:
            try:
                if not isinstance(entry["action"], str) or not entry["action"]:
                    raise ValueError("missing action")
                if datetime.fromisoformat(entry["ts"]).utcoffset() is None:
                    raise ValueError("timestamp has no offset")
                if "resolved_ts" in entry and datetime.fromisoformat(entry["resolved_ts"]).utcoffset() is None:
                    raise ValueError("resolution timestamp has no offset")
                for key in ("ok", "verified", "dispatch_pending"):
                    if key in entry and not isinstance(entry[key], bool):
                        raise ValueError(f"invalid {key} flag")
                for key in ("requested", "upid", "row_id", "outcome"):
                    if key in entry and not isinstance(entry[key], str):
                        raise ValueError(f"invalid {key}")
                if entry.get("dispatch_pending") and not entry.get("row_id"):
                    raise ValueError("unresolved dispatch has no operation ID")
                if entry["action"] == "grow_vm_disk" and not entry.get("requested"):
                    raise ValueError("disk grow target is missing")
                target = entry.get("target_bytes")
                if target is not None and (type(target) is not int or target <= 0):
                    raise ValueError("invalid disk size target")
            except (KeyError, TypeError, ValueError) as exc:
                raise LedgerUnavailable("provisioning ledger contains an invalid action") from exc
        return entries

    @contextmanager
    def execution_lock(self, action_prefix: str) -> Iterator[None]:
        """Keep fresh admission and one dispatch together across host processes."""
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            path = self._dir / f"{action_prefix}.execute.lock"
            fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
        except OSError as exc:
            raise LedgerUnavailable("cannot open the provisioning execution lock") from exc
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise ProvisioningBusy from exc
            except OSError as exc:
                raise LedgerUnavailable("cannot lock provisioning execution") from exc
            yield
        finally:
            os.close(fd)

    def pending_dispatch(self, action_prefix: str) -> dict | None:
        for entry in reversed(self._read_entries()):
            if entry.get("dispatch_pending") and entry["action"].startswith(action_prefix):
                return entry
        return None

    def reconcile_dispatch(self, row_id: str, outcome: str, reason: str) -> bool:
        """Record the operator's provider readback without issuing a mutation."""
        if not row_id or outcome not in ("applied", "failed") or not reason.strip():
            return False
        for prefix in ("grow_", "set_disk_limits", "vzdump"):
            pending = self.pending_dispatch(prefix)
            if pending and pending["row_id"] == row_id:
                with self.execution_lock(prefix):
                    return self.finish_dispatch(
                        row_id, outcome=outcome, ok=outcome == "applied",
                        verified=outcome == "applied", reason=reason,
                    )
        return False

    def _update_entries(self, update: Callable[[list[dict[str, Any]]], bool]) -> bool:
        try:
            self._dir.mkdir(parents=True, exist_ok=True)
            # Replacing the JSON must not replace the inode under the lock.
            with os.fdopen(os.open(self._lock, os.O_CREAT | os.O_RDWR, 0o600), "r+b") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                entries = self._read_entries()
                return update(entries) and self._atomic_write(self._ledger, entries)
        except (OSError, LedgerUnavailable) as exc:
            logger.warning("provisioning ledger update refused: %s", exc)
            return False

    # ── mutations ledger ──────────────────────────────────────────────────
    def record_action(
        self, action: str, requested: str, ok: bool, verified: bool,
        target_bytes: int | None = None, upid: str = "",
        outcome: str = "", row_id: str = "", *, dispatch_pending: bool = False,
    ) -> bool:
        """Append an executed mutation. Called only after a PUT/POST was issued.

        ``target_bytes`` records the absolute size the mutation aimed for (disk
        grows only) so an unverified-but-landed grow can be detected later and
        not stacked with a second relative grow.

        ``upid`` (two-phase actions, e.g. vzdump) is the PVE task handle. The
        start-time record IS the operation's durable state: the rate-cap entry,
        the in-flight latch, and the restart-resume handle all in one row —
        verification later flips ``verified`` in place, never appends.

        ``outcome`` and ``row_id`` (disk-limit sets, #5161) give the intent row
        its provisional outcome and the id its result is marked by. Returns
        whether the row was written, so a caller can refuse to mutate unledgered.
        """
        entry: dict[str, Any] = {
            "ts": datetime.now(UTC).isoformat(),
            "action": action,
            "requested": requested,
            "ok": ok,
            "verified": verified,
            "target_bytes": target_bytes,
        }
        if upid:
            entry["upid"] = upid
        if outcome:
            entry["outcome"] = outcome
        if row_id:
            entry["row_id"] = row_id
        if dispatch_pending:
            entry["dispatch_pending"] = True
        def append(entries: list[dict[str, Any]]) -> bool:
            entries.append(entry)
            return True

        return self._update_entries(append)

    def finish_dispatch(
        self, row_id: str, *, outcome: str, ok: bool, verified: bool,
        upid: str = "", reason: str = "",
    ) -> bool:
        """Resolve an identified intent, or retain its hold when outcome is unknown."""
        if not row_id:
            return False

        def mark(entries: list[dict[str, Any]]) -> bool:
            for entry in reversed(entries):
                if entry.get("row_id") != row_id or not entry.get("dispatch_pending"):
                    continue
                entry.update(outcome=outcome, ok=ok, verified=verified)
                if upid:
                    entry["upid"] = upid
                if outcome not in ("unverified", "started"):
                    entry["dispatch_pending"] = False
                    entry["resolved_ts"] = datetime.now(UTC).isoformat()
                if reason:
                    entry["resolution_reason"] = reason
                return True
            return False

        return self._update_entries(mark)

    def latest_unverified_disk(self, disk: str) -> dict | None:
        """The most recent disk-grow entry for ``disk`` IF it is unverified.

        Returns None when the latest grow for that disk is verified (or there is
        none) — i.e. no stacking risk. Used to detect a prior grow that may have
        landed after its verify re-read timed out, before issuing another.
        """
        prefix = f"{disk} "
        for e in reversed(self._read_entries()):
            if (e.get("action") == "grow_vm_disk"
                    and str(e.get("requested", "")).startswith(prefix)):
                return None if e.get("verified") or e.get("outcome") == "failed" else e
        return None

    def mark_latest_disk_verified(self, disk: str, *, expected: dict) -> bool:
        """Flip the latest unverified disk-grow entry for ``disk`` to verified.

        Clears the stacking latch once we confirm (by a live size re-read) that
        a previously-unverified grow actually landed. Records NO new mutation,
        so it never counts against the rate cap.
        """
        prefix = f"{disk} "

        def mark(entries: list[dict[str, Any]]) -> bool:
            for e in reversed(entries):
                if (e.get("action") == "grow_vm_disk"
                        and str(e.get("requested", "")).startswith(prefix)):
                    if e.get("verified") or e != expected:
                        return False
                    e["verified"] = True
                    return True
            return False

        return self._update_entries(mark)

    def actions_in_window(self, days: int = 7, action_prefix: str = "") -> int:
        """Count executed mutations within the rolling window.

        ``action_prefix`` scopes the count to one action class ("grow_" for the
        grow budget, "vzdump" for the backup budget) so the classes never
        consume each other's weekly cap. Empty prefix = all entries (legacy).
        """
        cutoff = datetime.now(UTC) - timedelta(days=days)
        count = 0
        for e in self._read_entries():
            if action_prefix and not str(e.get("action", "")).startswith(action_prefix):
                continue
            if datetime.fromisoformat(e["ts"]) >= cutoff:
                count += 1
        return count

    def latest_backup(self) -> dict | None:
        """The most recent vzdump entry, verified or not (None if none exist).

        The unverified case is the two-phase state machine's whole state: the
        in-flight latch (a second start must be refused while it is younger
        than the vzdump wall-bound) and the restart-resume handle (a no-arg
        status verb verifies THIS entry's upid).
        """
        for e in reversed(self._read_entries()):
            if str(e.get("action", "")).startswith("vzdump"):
                return e
        return None

    def mark_latest_backup_verified(self, upid: str, ok: bool = True) -> bool:
        """Flip the latest vzdump entry matching ``upid`` in place.

        ``ok=True`` marks it verified (clears the in-flight latch); ``ok=False``
        records the task terminally failed (also clears the latch — the work is
        over either way, and the entry keeps counting against the backup cap).
        Records NO new mutation. Returns True iff an entry was updated.
        """
        def mark(entries: list[dict[str, Any]]) -> bool:
            for e in reversed(entries):
                if (str(e.get("action", "")).startswith("vzdump")
                        and e.get("upid") == upid):
                    e["verified"] = bool(ok)
                    e["ok"] = bool(ok)
                    if e.get("dispatch_pending"):
                        e["dispatch_pending"] = False
                        e["outcome"] = "applied" if ok else "failed"
                    e["resolved_ts"] = datetime.now(UTC).isoformat()
                    return True
            return False

        return self._update_entries(mark)

    # ── proposal damper ───────────────────────────────────────────────────
    def load_proposal_state(self) -> dict:
        state = self._read_json(self._proposal, {})
        return state if isinstance(state, dict) else {}

    def save_proposal_state(self, state: dict) -> None:
        self._atomic_write(self._proposal, state)

    def hours_since_last_proposal(self, key: str = "pool_grow") -> float | None:
        """Hours since the last autonomous proposal of ``key``, or None if never."""
        state = self.load_proposal_state()
        raw = state.get(key)
        if not raw:
            return None
        try:
            last = datetime.fromisoformat(raw)
        except (TypeError, ValueError):
            return None
        return (datetime.now(UTC) - last).total_seconds() / 3600.0

    def mark_proposed(self, key: str = "pool_grow") -> None:
        state = self.load_proposal_state()
        state[key] = datetime.now(UTC).isoformat()
        self.save_proposal_state(state)
