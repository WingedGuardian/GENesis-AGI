# Guardian Deployment Sides

This package serves two deployment targets from one codebase.
Each file's module docstring starts with HOST-SIDE, CONTAINER-SIDE, or BOTH SIDES.

## HOST-SIDE (runs on host VM via systemd timer)

Entry point: `python -m genesis.guardian`
Install dir: `~/.local/share/genesis-guardian/`
CLAUDE.md: Generated from `config/guardian-claude.md` (NOT the repo root CLAUDE.md)

- `__main__.py` — systemd timer entry point
- `check.py` — core check cycle (signal collection → state machine → diagnosis → recovery)
- `diagnosis.py` — CC diagnosis engine (invokes `claude -p` on host)
- `diagnosis_writer.py` — writes diagnosis results to shared mount
- `collector.py` — gathers diagnostic metrics (memory, disk, processes, journal)
- `recovery.py` — executes recovery actions (restart, IO_TRIAGE, revert, rollback)
- `health_signals.py` — 5 probes + 6 suspicious checks (including I/O pressure)
- `state_machine.py` — confirmation protocol with event-driven Sentinel coordination
- `snapshots.py` — Incus snapshot management with headroom-based gating
- `pool.py` — storage-pool measurement (LVM-thin data/metadata, df fallback) + tiered alerts
- `pool_relief.py` — pool relief: frees guardian-owned snapshots when free
  space reaches its reserve, or early from the measured growth (runbook:
  `docs/reference/thin-pool-recovery.md`)
- `pool_runway.py` — bounded pool history (`pool_history.jsonl`), growth rate
  and hours-to-full for relief's early level
- `pool_extend.py` — relief's LVM partial extend into VG space autoextend
  cannot use
- `_subprocess.py` — shared async subprocess runner (used by 5+ modules)
- `cgroup_ops.py` — host-side cgroup operations (I/O pressure, PID enumeration, process kill)
- `approval.py` — HTTP approval server for recovery confirmation
- `dialogue.py` — Guardian↔Genesis dialogue protocol (sentinel_state aware)
- `alert/` — alert channels (Telegram, journal)
- `gate_record.py` — the saved owner-approval question of Gates 1 and 2 (it spans
  checks: written before its message is sent, serviced each tick by `check.py`),
  its nonce and proposal digest, how one tick's taps decide it, and the
  read-only reader of the tap relay Genesis's own bot writes to
  `shared/guardian/taps.jsonl`

## CONTAINER-SIDE (runs inside Genesis container via awareness loop)

Wired from `runtime/init/guardian.py`. Imports use function-level scoping
for container modules (genesis.db, genesis.observability) so the host
never needs them.

- `watchdog.py` — monitors Guardian heartbeat, triggers SSH recovery if stale
- `remote.py` — SSH interface to host (whitelisted gateway commands); run as
  `python -m genesis.guardian.remote canary-status|status|version` it prints one
  read-only verb's JSON (canary-status adds a `fresh:` line)
- `findings_ingest.py` — reads Guardian diagnosis results, creates observations + events

## BOTH SIDES (different functions for each deployment)

- `briefing.py` — Container writes briefings (write_guardian_briefing), host reads them (read_guardian_briefing)
- `credential_bridge.py` — Container propagates Telegram creds, host loads them
- `config.py` — YAML config loader (host reads guardian.yaml, container reads guardian_remote.yaml)

## Shared Mount

The Incus shared mount bridges the two sides:
- Host: `~/.local/state/genesis-guardian/shared/`
- Container: `~/.genesis/shared/`

Subdirectories:
- `briefing/` — Genesis→Guardian (service baselines, metric norms, recent activity)
- `findings/` — Guardian→Genesis (diagnosis results for post-recovery learning)
- `guardian/` — Genesis→Guardian (Telegram credentials; `taps.jsonl`, the owner's taps on a
  Guardian question that Genesis's bot caught and passed on: the host reads it every check
  and never writes it. A relayed tap counts only from the chat the question was sent to, by
  the numeric chat id Telegram returned for that send, so an `@name` chat works too)
- `sentinel/` — Sentinel→Guardian (state, last run, logs)
