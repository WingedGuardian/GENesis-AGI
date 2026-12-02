"""Provisioning ledger + proposal state (atomic, 0600, never-raise).

``ledger.json`` records every EXECUTED mutation (a PUT/POST was issued) —
verified or not — so the weekly rate caps count real hypervisor changes,
including ones that didn't verify (an unverified mutation may well have landed).
Rate caps are per action CLASS (``actions_in_window(action_prefix=...)``):
grows and backups have separate budgets so neither starves the other.
``proposal_state.json`` holds the autonomous-propose damper timestamp so a
sustained pool-crit doesn't re-propose every tick.
"""

from __future__ import annotations

import json
import logging
import os
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


class ProvisioningLedger:
    def __init__(self, state_dir: Path | str) -> None:
        self._dir = Path(state_dir).expanduser() / "provisioning"
        self._ledger = self._dir / "ledger.json"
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
            self._dir.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(path.suffix + ".tmp")
            tmp.write_text(json.dumps(obj, indent=2))
            os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)  # 0600
            os.replace(tmp, path)
            return True
        except OSError as exc:
            logger.warning("provisioning ledger write failed (%s): %s", path, exc)
            return False

    # ── mutations ledger ──────────────────────────────────────────────────
    def record_action(
        self, action: str, requested: str, ok: bool, verified: bool,
        target_bytes: int | None = None, upid: str = "",
        outcome: str = "", row_id: str = "",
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
        entries = self._read_json(self._ledger, [])
        if not isinstance(entries, list):
            entries = []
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
        entries.append(entry)
        return self._atomic_write(self._ledger, entries)

    def latest_unverified_disk(self, disk: str) -> dict | None:
        """The most recent disk-grow entry for ``disk`` IF it is unverified.

        Returns None when the latest grow for that disk is verified (or there is
        none) — i.e. no stacking risk. Used to detect a prior grow that may have
        landed after its verify re-read timed out, before issuing another.
        """
        entries = self._read_json(self._ledger, [])
        if not isinstance(entries, list):
            return None
        prefix = f"{disk} "
        for e in reversed(entries):
            if (e.get("action") == "grow_vm_disk"
                    and str(e.get("requested", "")).startswith(prefix)):
                return None if e.get("verified") else e
        return None

    def mark_latest_disk_verified(self, disk: str) -> None:
        """Flip the latest unverified disk-grow entry for ``disk`` to verified.

        Clears the stacking latch once we confirm (by a live size re-read) that
        a previously-unverified grow actually landed. Records NO new mutation,
        so it never counts against the rate cap.
        """
        entries = self._read_json(self._ledger, [])
        if not isinstance(entries, list):
            return
        prefix = f"{disk} "
        for e in reversed(entries):
            if (e.get("action") == "grow_vm_disk"
                    and str(e.get("requested", "")).startswith(prefix)):
                if not e.get("verified"):
                    e["verified"] = True
                    self._atomic_write(self._ledger, entries)
                return

    def mark_limits_result(self, row_id: str, outcome: str) -> bool:
        """Write a disk-limit set's outcome onto its intent row, matched by id.

        ``applied`` reads ok and verified; ``pending`` ok, not verified;
        ``failed`` and ``unverified`` neither (spec A Decided 13). Records NO
        new mutation. Returns True iff the row was found and written.
        """
        entries = self._read_json(self._ledger, [])
        if not isinstance(entries, list) or not row_id:
            return False
        for e in reversed(entries):
            if e.get("action") == "set_disk_limits" and e.get("row_id") == row_id:
                e["outcome"] = outcome
                e["ok"] = outcome in ("applied", "pending")
                e["verified"] = outcome == "applied"
                e["resolved_ts"] = datetime.now(UTC).isoformat()
                return self._atomic_write(self._ledger, entries)
        return False

    def actions_in_window(self, days: int = 7, action_prefix: str = "") -> int:
        """Count executed mutations within the rolling window.

        ``action_prefix`` scopes the count to one action class ("grow_" for the
        grow budget, "vzdump" for the backup budget) so the classes never
        consume each other's weekly cap. Empty prefix = all entries (legacy).
        """
        entries = self._read_json(self._ledger, [])
        if not isinstance(entries, list):
            return 0
        cutoff = datetime.now(UTC) - timedelta(days=days)
        count = 0
        for e in entries:
            if action_prefix and not str(e.get("action", "")).startswith(action_prefix):
                continue
            try:
                ts = datetime.fromisoformat(e["ts"])
            except (KeyError, TypeError, ValueError):
                continue
            if ts >= cutoff:
                count += 1
        return count

    def latest_backup(self) -> dict | None:
        """The most recent vzdump entry, verified or not (None if none exist).

        The unverified case is the two-phase state machine's whole state: the
        in-flight latch (a second start must be refused while it is younger
        than the vzdump wall-bound) and the restart-resume handle (a no-arg
        status verb verifies THIS entry's upid).
        """
        entries = self._read_json(self._ledger, [])
        if not isinstance(entries, list):
            return None
        for e in reversed(entries):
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
        entries = self._read_json(self._ledger, [])
        if not isinstance(entries, list):
            return False
        for e in reversed(entries):
            if (str(e.get("action", "")).startswith("vzdump")
                    and e.get("upid") == upid):
                e["verified"] = bool(ok)
                e["ok"] = bool(ok)
                e["resolved_ts"] = datetime.now(UTC).isoformat()
                self._atomic_write(self._ledger, entries)
                return True
        return False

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
