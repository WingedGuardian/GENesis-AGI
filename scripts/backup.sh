#!/usr/bin/env bash
# Genesis automated backup — runs every 6h via the genesis-backup.timer
# systemd user unit. Unit files are installed by bootstrap.sh; enabling is a
# deliberate step once backup is configured (see SETUP.md "Backups"):
#   systemctl --user enable --now genesis-backup.timer
# Writes your Genesis state to <your-gh-user>/genesis-backups.
# All PII-bearing payloads are GPG-encrypted with GENESIS_BACKUP_PASSPHRASE.
#
# Backs up: SQLite DB, Qdrant snapshots, CC transcripts, auto-memory,
# local config overlays, secrets, credentials and the card vault (§8).
#
# Restore via scripts/restore.sh or `python -m genesis restore`.
#
# To scrub pre-encryption plaintext payloads from the backup repo's git
# history, run scripts/migrate-backup-history.sh (one-shot, user-invoked).
#
# Environment variables (all optional unless noted):
#   GENESIS_BACKUP_REPO        — Git URL for backup repo (auto-detected from existing clone)
#   GENESIS_BACKUP_PASSPHRASE  — GPG passphrase (REQUIRED for secrets + encrypted payloads)
#   GENESIS_DIR                — Genesis repo root (default: ~/genesis)
#   QDRANT_URL                 — Qdrant server URL (default: http://localhost:6333)
#   SECRETS_PATH               — Path to secrets.env (default: $GENESIS_DIR/secrets.env)
#   GENESIS_BACKUP_NAS_HOST    — Tier-2 off-site host dir label under Genesis/
#                                (default: $(hostname)). SET THIS to a distinct
#                                value when two machines share a hostname and back
#                                up to the same NAS, so each has its own
#                                snapshot history. Read symmetrically by
#                                restore.sh to locate the source snapshot dir.
#   GENESIS_BACKUP_EXTRA_DIRS  — ':'-separated directories under $HOME (`~/` ok) to
#                                keep as encrypted, off-site-only tar archives
#                                (§6f). Unset = none. Restored by restore.sh §4c.
#   GENESIS_BACKUP_EXTRA_EXCLUDES — ':'-separated names excluded at any depth from
#                                those archives, on top of the built-in rebuildable
#                                caches (.venv, node_modules, __pycache__, …).
#   GENESIS_BACKUP_UPDATE_LOCK_WAIT_S — how long an update-triggered run waits
#                                for a running scheduled backup before failing
#                                lock_busy (default 3600; a plain positive integer).
set -euo pipefail
umask 077

# Resolve HOME when unset: stripped-env/systemd/sandbox invocations can leave
# HOME unset, which under `set -u` aborts at the first ${HOME} use. Fall back
# to the passwd entry for the current uid (same source Path.home() uses); fail
# closed if unresolvable. See CC memory sandbox_shell_no_home.
if [ -z "${HOME:-}" ]; then
    HOME="$(getent passwd "$(id -u)" 2>/dev/null | cut -d: -f6)" || HOME=""
    [ -n "$HOME" ] || { echo "ERROR: HOME is unset and could not be resolved from passwd." >&2; exit 1; }
    export HOME
fi

# Pluggable Tier-2 (off-site) backend interface — selects none/local/smb at runtime
# (backward-compat: a configured GENESIS_BACKUP_NAS with no selector → smb).
_SCRIPT_DIR="$(unset CDPATH; cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Test fence first (sourced): this script acts on ${GENESIS_DIR:-$HOME/genesis},
# and the refusal must precede the lock open and status writes below — so
# GENESIS_DIR resolves here, not at its old later site. No-op unless the
# suite-wide fence arms GENESIS_TEST_FENCE_LIVE_ROOTS.
GENESIS_DIR="${GENESIS_DIR:-$HOME/genesis}"
# shellcheck source=scripts/lib/live_system_guard.sh
source "$_SCRIPT_DIR/lib/live_system_guard.sh"
refuse_if_test_fenced_live "$GENESIS_DIR" || exit 97
# shellcheck source=scripts/lib/backup_backends.sh
source "$_SCRIPT_DIR/lib/backup_backends.sh"
# shellcheck source=scripts/lib/transcript_pool.sh
source "$_SCRIPT_DIR/lib/transcript_pool.sh"
# shellcheck source=scripts/lib/transcript_pool_seed.sh
source "$_SCRIPT_DIR/lib/transcript_pool_seed.sh"
# shellcheck source=scripts/lib/backup_verified_pool.sh
source "$_SCRIPT_DIR/lib/backup_verified_pool.sh"
# shellcheck source=scripts/lib/db_contain.sh
source "$_SCRIPT_DIR/lib/db_contain.sh"
# shellcheck source=scripts/lib/telegram_direct.sh
source "$_SCRIPT_DIR/lib/telegram_direct.sh"
# Durable alert queue (F.3): if a Telegram alert can't send, persist it so the
# container drainer delivers it on recovery instead of losing it to a log line.
# Guarded no-op fallback if the lib is ever not co-located.
if [ -f "$_SCRIPT_DIR/lib/alert_queue.sh" ]; then
    # shellcheck source=scripts/lib/alert_queue.sh
    source "$_SCRIPT_DIR/lib/alert_queue.sh"
else
    queue_alert() { :; }
    alert_stable_key() { printf '%s:\n' "${1:-alert}"; }
fi

# ── Mutual exclusion (SF5): backup↔restore share one whole-run lock ──
# Non-blocking: a 6h timer run SKIPS (exit 0) when a restore — or another
# backup — holds the lock; it must never queue behind a multi-minute DR
# restore. An update-triggered run instead waits, bounded, for a running
# BACKUP (never a restore) and then runs its own (#5288). The skip deliberately does NOT touch backup_status.json: writing
# success:false would page a false CRITICAL (health `backup:last_failed`)
# during a legitimate restore, so the prior run's status stays put and the
# existing `backup:overdue` staleness alert (>9h) detects a wedged holder
# honestly. That is why this block sits BEFORE the EXIT trap below — a skip
# must write nothing (log() isn't defined yet either; the echo is inline).
# The lock fd is held for the script's lifetime and released at exit; the
# open is APPEND mode so a losing contender never truncates the holder line
# (only the winner rewrites it, by path, after acquiring).
# NOTE deliberately NOT checked here: ~/.genesis/update_in_progress.pid —
# update.sh invokes this script AS its pre-update backup while the dashboard
# orchestrator holds that marker; honoring it would silently skip every
# pre-deploy backup while update.sh prints "Backup complete".
# shellcheck source=scripts/lib/dr_lock.sh
source "$_SCRIPT_DIR/lib/dr_lock.sh"
# Absolute from the start: §8 runs after `cd "$BACKUP_DIR"`, so a relative
# GENESIS_HOME would otherwise resolve against the backups clone. -s keeps a
# symlinked component as written, so the card vault step can still refuse a
# symlinked vault directory (#3245 tracks where GENESIS_HOME is read from). A
# leading ~ is expanded first, as the runtime's Path.expanduser does: the lib is
# sourced here, before any cd, so its home rule is the one both scripts use.
# shellcheck source=scripts/lib/backup_core_paths.sh
source "$_SCRIPT_DIR/lib/backup_core_paths.sh"
# shellcheck source=scripts/lib/backup_push.sh
source "$_SCRIPT_DIR/lib/backup_push.sh"
_GENESIS_HOME="$(realpath -s -m -- "$(_backup_core_home)")"
# This legacy derivation can select a different path from the raw lock home.
refuse_if_test_fenced_live "$_GENESIS_HOME" || exit 97
_STATUS_FILE="$_GENESIS_HOME/backup_status.json"
_RUN_ID="${GENESIS_BACKUP_RUN_ID:-$(date -u +%Y%m%dT%H%M%SZ)-$$}"
_TRIGGER="${GENESIS_BACKUP_TRIGGER:-timer}"
dr_lock_open
_lock_acquired=0
_waited=""
if flock -n "$DR_LOCK_FD"; then
    _lock_acquired=1
elif [ "$_TRIGGER" = "update" ] && [ "$(dr_lock_holder_role)" = "backup" ]; then
    # A scheduled backup is running (#5288). The update still needs a verified
    # backup of its own, so wait for that one to finish, then run normally, rather
    # than failing the update. Steps of at most 30 s, re-reading the holder at each:
    # anything but a running backup (a restore taking over) ends the wait at once.
    # Still above the EXIT trap, so nothing is written while waiting and a wait that
    # succeeds raises no backup:last_failed.
    _wait_bound="$(dr_lock_update_wait_s)"
    _wait_start=$SECONDS
    echo "[genesis-backup] $(date -Iseconds) lock held by $(cat "$DR_LOCK_FILE" 2>/dev/null || true) — waiting up to ${_wait_bound}s for it to finish"
    while :; do
        _wait_left=$(( _wait_bound - (SECONDS - _wait_start) ))
        [ "$_wait_left" -gt 0 ] || break
        _wait_step=$(( _wait_left < 30 ? _wait_left : 30 ))
        if flock -w "$_wait_step" "$DR_LOCK_FD"; then
            _lock_acquired=1
            echo "[genesis-backup] $(date -Iseconds) lock acquired after $(( SECONDS - _wait_start ))s"
            break
        fi
        [ "$(dr_lock_holder_role)" = "backup" ] || break
    done
    _waited=" after waiting $(( SECONDS - _wait_start ))s"
fi
if [ "$_lock_acquired" -ne 1 ]; then
    _holder="$(cat "$DR_LOCK_FILE" 2>/dev/null || true)"
    _holder="${_holder}${_waited:-}"
    if [ "$_TRIGGER" = "update" ]; then
        mkdir -p "$(dirname "$_STATUS_FILE")"
        _safe_holder=$(printf '%s' "${_holder:-unknown}" | sed 's/\\/\\\\/g; s/"/\\"/g; s/[[:cntrl:]]/ /g')
        cat > "$_STATUS_FILE" <<STATUSEOF
{"timestamp":"$(date -u +%Y-%m-%dT%H:%M:%SZ)","run_id":"$_RUN_ID","success":false,"sqlite_lines":0,"failure_reason":"backup-restore lock held by $_safe_holder","failure_class":"db_integrity","failure_stage":"lock_busy","db_integrity_status":"indeterminate","sqlite_backup_verified":false,"tier2_status":"unknown","tier2_backend":"none","tier1_pushed":false}
STATUSEOF
        echo "[genesis-backup] $(date -Iseconds) FAILED: backup-restore lock held by ${_holder:-unknown} — update backup not run" >&2
        exit 73
    fi
    echo "[genesis-backup] $(date -Iseconds) SKIPPED: backup-restore lock held by ${_holder:-unknown} — backup not run"
    exit 0
fi
dr_lock_stamp backup

# ── Status tracking ──────────────────────────────────────────────────
_STARTED_AT=$(date +%s)
_SQLITE_LINES=0
_QDRANT_COUNT=0
_TRANSCRIPT_COUNT=0
_T2_OMITTED_CREDS=()
_T2_OMITTED_SSH=0
_MEMORY_COUNT=0
_EXTRA_SKIP_LABELS=()  # declared before the EXIT trap can fire: its status write reads it
_EXTRA_PARTIAL_LABELS=()
_EXTRA_PARTIAL_DETAIL=()  # "<label>\t<REFUSED-SUMMARY json>" per partial dir, for the status file
# What this run's off-site alert block actually ANNOUNCED (or carried forward from a
# run that did). A run that dies before the alert block records nothing announced, so
# the next run alerts instead of assuming the earlier one did.
_ALERTED_CORE=false
_ALERTED_GAP=""
# A short fingerprint of WHICH listed directories this run left out (empty when none),
# so the off-site alert re-fires when a different directory goes missing.
_extras_gap_fingerprint() {
    declare -p _EXTRA_SKIP_LABELS _EXTRA_PARTIAL_LABELS >/dev/null 2>&1 || return 0
    [ $((${#_EXTRA_SKIP_LABELS[@]} + ${#_EXTRA_PARTIAL_LABELS[@]})) -gt 0 ] || return 0
    local _l
    {
        for _l in "${_EXTRA_SKIP_LABELS[@]+"${_EXTRA_SKIP_LABELS[@]}"}"; do printf 'skipped %s\n' "$_l"; done
        for _l in "${_EXTRA_PARTIAL_LABELS[@]+"${_EXTRA_PARTIAL_LABELS[@]}"}"; do printf 'partial %s\n' "$_l"; done
    } | LC_ALL=C sort -u | sha1sum | cut -c1-12
}
_SECRETS_OK=false
_PV_STATUS="skipped"   # card vault in §8: ok/failed/absent/missing/skipped (see payment_vault_backup.sh)
_PV_ARCHIVED=""        # §8's ok archive: "<key file> <recipient>" (payment_vault_backup.sh)
_PV_COPIES=null        # pre-migrate vault copies still beside the vault at the end of the run
_SUCCESS=false
_FAILURE_REASON=""
_FAILURE_CLASS="none"
_FAILURE_STAGE=""
_DB_INTEGRITY_STATUS="indeterminate"
_SQLITE_BACKUP_VERIFIED=false
# SF3 freshness tracking: only payloads regenerated THIS run may enter the
# off-site dated snapshot — a leftover .gpg from a prior run must never be
# re-badged under a fresh COMPLETE stamp (it silently misrepresents recency).
_SQL_FRESH=false        # SQL dump regenerated (encrypted) this run
_SQL_RESTORABLE=false   # AND round-trip-verified → eligible for off-site COMPLETE
_SQL_ESCROW_DRIFT=false # env-decryptable but escrow stale → off-site DR degraded
_QDRANT_FRESH=""    # space-separated collections snapshotted+encrypted this run
_QDRANT_FAILED=""   # collections that EXIST (HTTP 200) but failed to snapshot this run
_SQL_COUNT=""       # line count of the dump (a number, no data) — trap-cleaned
_SQL_ARTIFACT_TMP="" # encrypted candidate — promoted only after round-trip verification
_VERIFY_DB=""         # imported verification DB and sidecars — trap-cleaned
# Tier-1 replication: true once the local repo is in sync with the GitHub remote.
_TIER1_PUSHED=false
# Off-site snapshot bookkeeping runs after core publication, even when extras
# are partial. Unset _T2_SNAPSHOT_COUNT / _T2_PRUNED are written as JSON null.

# Reporting alone must not spend the backup's runtime budget as dates accumulate.
# Each backend call has its own short limit, and the scan never starts another
# date past its deadline. An incomplete scan has no authoritative total.
_count_complete_snapshots() {
    local _BACKEND_CTL_TIMEOUT=3 deadline=$((SECONDS + 15))
    local dates stamp entries count=0
    dates=$(backend_list_dirs_strict "$1") || return 1
    while IFS= read -r stamp; do
        [[ "$stamp" =~ ^[0-9]{8}T[0-9]{6}Z$ ]] || continue
        (( SECONDS < deadline )) || return 1
        entries=$(backend_list_strict "$1/$stamp") || return 1
        if grep -Fxq COMPLETE <<<"$entries"; then count=$((count + 1)); fi
    done <<<"$dates"
    printf '%s\n' "$count"
}

_write_status() {
    local _ended_at
    _ended_at=$(date +%s)
    local _duration=$(( _ended_at - _STARTED_AT ))
    # Escape failure reason for JSON safety (quotes, backslashes, newlines)
    local _safe_reason
    _safe_reason=$(printf '%s' "$_FAILURE_REASON" | sed 's/\\/\\\\/g; s/"/\\"/g; s/\n/\\n/g')
    # offsite_confirmed: true only when the off-site copy fully succeeded.
    local _offsite_confirmed=false
    if [ "${_T2_STATUS:-}" = "ok" ]; then _offsite_confirmed=true; fi
    # Separate signals so a chronic opt-in extras gap can never mask (or be masked
    # by) a real off-site failure in the alert dedup below.
    local _offsite_core_complete=false _extras_complete=true _extras_gap
    _extras_gap="$(_extras_gap_fingerprint)"
    if [ "${_T2_STATUS:-}" = "ok" ] || [ "${_T2_EXTRAS_ONLY_PARTIAL:-false}" = true ]; then
        _offsite_core_complete=true
    fi
    if [ $((${_EXTRA_SKIPPED:-0} + ${_EXTRA_UPLOAD_FAILED:-0} + ${_EXTRA_PARTIAL:-0})) -gt 0 ]; then _extras_complete=false; fi
    # Which extra dirs are partial, and why (#4304): built by json.dumps, never by
    # splicing labels into this heredoc, so any label stays valid JSON. Ten at most.
    # Any failure leaves an empty list rather than a broken status file.
    local _partial_detail='[]'
    if [ "${#_EXTRA_PARTIAL_DETAIL[@]}" -gt 0 ]; then
        _partial_detail="$(printf '%s\0' "${_EXTRA_PARTIAL_DETAIL[@]}" | python3 -I -c '
import json, sys
out = []
for entry in sys.stdin.buffer.read().split(b"\0"):
    if not entry or len(out) >= 10:
        continue
    label, _, summary = entry.decode("utf-8", "replace").partition("\t")
    try:
        parsed = json.loads(summary)
    except ValueError:
        parsed = {}
    if not isinstance(parsed, dict):
        parsed = {}
    count = parsed.get("count")
    if not isinstance(count, int) or isinstance(count, bool):
        count = None
    classes = parsed.get("classes")
    classes = {
        str(k)[:60]: v
        for k, v in (classes.items() if isinstance(classes, dict) else [])
        if isinstance(v, int) and not isinstance(v, bool)
    }
    out.append({"dir": label[:200], "refused": count, "classes": dict(list(classes.items())[:10])})
print(json.dumps(out, ensure_ascii=True, separators=(",", ":")))
' 2>/dev/null)" || _partial_detail='[]'
        [ -n "$_partial_detail" ] || _partial_detail='[]'
    fi
    mkdir -p "$(dirname "$_STATUS_FILE")"
    cat > "$_STATUS_FILE" <<STATUSEOF
{"timestamp":"$(date -u +%Y-%m-%dT%H:%M:%SZ)","run_id":"$_RUN_ID","success":$_SUCCESS,"sqlite_lines":$_SQLITE_LINES,"qdrant_collections":$_QDRANT_COUNT,"transcript_files":$_TRANSCRIPT_COUNT,"omitted_named_credentials":${#_T2_OMITTED_CREDS[@]},"memory_files":$_MEMORY_COUNT,"eval_files":${_EVAL_COUNT:-0},"identity_files":${_IDENTITY_COUNT:-0},"user_config_files":${_USER_CONFIG_COUNT:-0},"extra_dirs":${_EXTRA_COUNT:-0},"extra_dirs_skipped":${_EXTRA_SKIPPED:-0},"extra_dirs_partial":${_EXTRA_PARTIAL:-0},"extra_dirs_partial_detail":$_partial_detail,"extra_upload_failed":${_EXTRA_UPLOAD_FAILED:-0},"secrets_encrypted":$_SECRETS_OK,"payment_vault":"${_PV_STATUS:-skipped}","payment_vault_copies":${_PV_COPIES:-null},"duration_s":$_duration,"failure_reason":"$_safe_reason","failure_class":"$_FAILURE_CLASS","failure_stage":"$_FAILURE_STAGE","db_integrity_status":"$_DB_INTEGRITY_STATUS","sqlite_backup_verified":$_SQLITE_BACKUP_VERIFIED,"tier2_status":"${_T2_STATUS:-unknown}","offsite_confirmed":$_offsite_confirmed,"offsite_core_complete":$_offsite_core_complete,"extras_complete":$_extras_complete,"extras_gap":"$_extras_gap","offsite_core_alerted":${_ALERTED_CORE:-false},"extras_alerted_gap":"${_ALERTED_GAP:-}","tier2_backend":"${_T2_BACKEND:-none}","snapshot_id":"${_T2_STAMP:-}","snapshot_count":${_T2_SNAPSHOT_COUNT:-null},"pruned_count":${_T2_PRUNED:-null},"tier1_pushed":$_TIER1_PUSHED}
STATUSEOF
}

# BK-N1: fire the backup-FAILED Telegram alert from the EXIT trap, not inline at
# the end — so an abort OUTSIDE the handled git block (mktemp, git add, clone,
# an unexpected `set -e` death) still alerts instead of only writing
# success:false to the status file. Fires exactly once (the inline 🚨 block was
# removed); the off-site ⚠️ alert stays inline (only reachable on a completed
# run, and its dedup must read the prior status before _write_status rewrites it).
_alert_backup_failed() {
    [ "$_SUCCESS" = "true" ] && return 0
    # `set -e` stays active inside the EXIT trap, and this is the FIRST step of
    # _on_exit — so it must never abort _on_exit (which would skip _write_status
    # + the plaintext cleanup below). Two ways it could: (a) an abort in the
    # narrow window before _send_telegram is defined (a 0-byte secrets.env
    # failing load_secrets_file) → `declare -F` guard skips the call, and
    # _write_status still records success:false for the health-alert path;
    # (b) _send_telegram → queue_alert returning non-zero → `|| true`. Always
    # returns 0.
    if declare -F _send_telegram >/dev/null 2>&1; then
        _send_telegram "🚨 *Backup failed*

Reason: ${_FAILURE_REASON:-unknown (aborted before completion)}
Time: $(date -Is)
SQLite lines: $_SQLITE_LINES
Duration: $(( $(date +%s) - _STARTED_AT ))s" || true
    fi
    return 0
}

_on_exit() {
    # Exit handler: every step best-effort so a failure in one never skips the
    # rest (status write + plaintext cleanup must always run).
    _alert_backup_failed || true
    _write_status || true
    backend_cleanup || true
    if declare -F _backup_pool_cleanup >/dev/null; then _backup_pool_cleanup || true; fi
    # N2: the SQL section's temps (the dump's count file and the encrypted
    # candidate) must not outlive the script if it died mid-section.
    rm -f "${_SQL_COUNT:-}" "${_SQL_ARTIFACT_TMP:-}" 2>/dev/null || true
    rm -f "${_DB_CHECK_ERRF:-}" 2>/dev/null || true  # the integrity check's stderr, if it died mid-check
    rm -f "${_EXTRA_GPG_TMP:-}" "${_EXTRA_TAR_ERR:-}" 2>/dev/null || true  # §6f encrypted archive in flight + its diagnostics
    rm -f "${_ENCRYPT_PARTIAL:-}" "${_ENCRYPT_ERR_TMP:-}" 2>/dev/null || true  # encrypt_file's in-flight partial + gpg stderr
    if [ -n "${_VERIFY_DB:-}" ]; then
        rm -f "$_VERIFY_DB" "$_VERIFY_DB-journal" "$_VERIFY_DB-wal" "$_VERIFY_DB-shm" 2>/dev/null || true
    fi
    return 0
}
trap _on_exit EXIT

# GENESIS_DIR resolved at the top of the script, before the test-fence check.
BACKUP_DIR="$HOME/backups/genesis-backups"
# Derive CC project dir from genesis dir path (CC convention: / → -)
_CC_PROJECT_ID=$(echo "$GENESIS_DIR" | tr '/' '-')
MEMORY_DIR="$HOME/.claude/projects/${_CC_PROJECT_ID}/memory"
TRANSCRIPT_DIR="$HOME/.claude/projects/${_CC_PROJECT_ID}"
# (backup_core_paths.sh is sourced above, before _GENESIS_HOME.)
# shellcheck source=scripts/lib/payment_vault_backup.sh
source "$_SCRIPT_DIR/lib/payment_vault_backup.sh"
# shellcheck source=lib/secrets_path.sh
source "$_SCRIPT_DIR/lib/secrets_path.sh"
SECRETS_FILE="$(genesis_secrets_path "$GENESIS_DIR")"
QDRANT_URL="${QDRANT_URL:-http://localhost:6333}"
LOG_PREFIX="[genesis-backup]"

# Load secrets for the backup passphrase (cron doesn't inherit shell
# env) WITHOUT shell-evaluating the file — `source` would execute any
# command substitution embedded in a value.
# shellcheck source=scripts/lib/load_secrets.sh
source "$_SCRIPT_DIR/lib/load_secrets.sh"
load_secrets_file "$SECRETS_FILE"
_T2_POOL_MODE="${GENESIS_BACKUP_TRANSCRIPT_POOL:-flat}"
_T2_CAPTURE_DIR=""
_T2_SOURCE_INCOMPLETE=false

# Escrow lookup for the SF4 round-trip (shared with restore.sh).
# shellcheck source=scripts/lib/passphrase_escrow.sh
source "$_SCRIPT_DIR/lib/passphrase_escrow.sh"

log() { echo "$LOG_PREFIX $(date -Iseconds) $*"; }

die() { _FAILURE_REASON="$*"; log "FATAL: $*"; exit 1; }

# Send a Telegram message (no-op unless bot token + chat id are configured).
# Shared by the backup-failed and off-site-replication-failed alerts.
_send_telegram() {
    [ -n "${TELEGRAM_BOT_TOKEN:-}" ] || return 0
    [ -n "${TELEGRAM_FORUM_CHAT_ID:-}" ] || return 0
    genesis_telegram_send "$1" Markdown || {
        # Send failed (network/token) — don't lose the alert. Content-derived
        # dedupe key, minus the per-run Time/Duration/SQLite lines, so distinct
        # backup alerts stay separate while a repeated identical failure keeps
        # one key and is delivered once per outreach dedup window.
        local _dkey
        _dkey="$(alert_stable_key backup "$1")"
        log "WARNING: Telegram alert failed to send — queued for retry"
        queue_alert emergency "backup" "Backup alert (Telegram send failed)" "$1" "$_dkey"
    }
}

# Large intermediate files (the multi-hundred-MB SQLite .dump) must NOT land in the
# inherited TMPDIR: for a CC-launched run that is ~/.genesis/cc-tmp (the quota-capped
# "oxygen" volume — filling it breaks every CC session's temp); for the 6h timer unit
# it is /tmp (often tmpfs/RAM).
# Route them to a dedicated on-disk dir, per the tmp_filesystem_limit procedure ("use ~/tmp
# for large temporary files"). We do NOT export TMPDIR — only the big files move; everything
# else (and Claude Code) keeps its normal TMPDIR.
GENESIS_BIG_TMP="${GENESIS_BACKUP_TMPDIR:-$HOME/tmp}"
mkdir -p "$GENESIS_BIG_TMP"
log "big-temp dir: $GENESIS_BIG_TMP"
if [ -n "${GENESIS_BACKUP_TRANSCRIPT_CAPTURE_DIR:-}" ] &&
    ! _backup_capture_location "$GENESIS_BACKUP_TRANSCRIPT_CAPTURE_DIR"; then
    _FAILURE_CLASS="non_db"
    _FAILURE_STAGE="transcript_capture_location"
    die "verified capture directory is unsafe for backup collection"
fi

# The SF4 round-trip below proves the fresh artifact restores: it decrypts the
# dump and rebuilds the whole database from it. The decrypted dump is never
# written to a file: it streams from the decrypt tool straight into sqlite3.
# The rebuilt database goes in memory when there is room, and to a temp file
# in the on-disk big-temp dir otherwise. On a btrfs root the old
# write-a-plaintext-dump-and-a-DB-then-free-them every 6h was MEASURED to
# coincide with 18-58 s filesystem commit stalls.
_VERIFY_MODE=""  # memory | disk, set by _pick_verify_mode
# _num, _cgroup_headroom_kb and the fits-in-memory predicate are shared with
# the backup unit's ExecStartPre (scripts/backup_wait_for_ram.sh), which waits
# for this same predicate before backup.sh starts.
# shellcheck source=scripts/lib/backup_verify_memory.sh
source "$_SCRIPT_DIR/lib/backup_verify_memory.sh"

# _pick_verify_mode — set _VERIFY_MODE: memory when _verify_memory_check
# (scripts/lib/backup_verify_memory.sh) says the rebuilt DB fits with the floor
# to spare, disk otherwise. It is a snapshot taken here, minutes after the unit
# started; a check that then fails in memory is re-run on disk.
# GENESIS_BACKUP_VERIFY_MEMORY=off forces disk.
_pick_verify_mode() {
    local _need_kb _avail_kb _total_kb _floor_kb
    _VERIFY_MODE=disk
    if [ "${GENESIS_BACKUP_VERIFY_MEMORY:-on}" = off ]; then
        log "SQLite: round-trip verify on disk: GENESIS_BACKUP_VERIFY_MEMORY=off"
        return 0
    fi
    if ! _verify_memory_check "$DB_FILE"; then
        log "SQLite: round-trip verify on disk: memory short (need ${_need_kb} KB + floor ${_floor_kb} KB, available ${_avail_kb:-0} KB)"
        return 0
    fi
    _VERIFY_MODE=memory
    log "SQLite: round-trip verify in memory (need ${_need_kb} KB)"
}

# ── Encryption helpers ───────────────────────────────────────────────
# All PII-bearing payloads (SQLite dump, transcripts, memory) use the
# same GPG symmetric passphrase as secrets. If the passphrase is unset,
# encrypted sections are SKIPPED rather than falling back to plaintext
# (the memory system is designed to hold credentials — plaintext leak
# to a private repo is not acceptable).
_BACKUP_PASSPHRASE="${GENESIS_BACKUP_PASSPHRASE:-}"
_ENCRYPT_READY=false
_ENCRYPT_PARTIAL="" _ENCRYPT_ERR_TMP=""  # encrypt_file's in-flight files, for _on_exit
if [ -f "$SECRETS_FILE" ] && ! backup_passphrase_file_valid "$SECRETS_FILE"; then
    die "Backup secrets file is unreadable or contains NUL"
fi
if [ -n "$_BACKUP_PASSPHRASE" ]; then
    backup_passphrase_valid "$_BACKUP_PASSPHRASE" || die "Backup passphrase must be a single line without a terminator"
    _ENCRYPT_READY=true
fi

# encrypt_file <src> <dst> [stamp] — encrypt file contents to <dst> (e.g. *.gpg).
#
# The source is read through a pipe, never by name. Given a file name, gpg
# records the file's size up front and fails ("Input/output error") when the
# file grows while it reads, which a live session transcript does (#4391). A
# pipe has no size, so gpg encrypts what it reads to EOF. The passphrase
# arrives on fd 3, as in encrypt_stream.
#
# gpg writes a partial beside <dst>, renamed over it only on success, so a
# failed run keeps the previous copy: gpg deletes its output on failure, which
# used to be <dst> itself. The partial is `.genesis-partial.<pid>.XXXXXX` from
# mktemp: short whatever <dst> is called (a name built from <dst> can exceed the
# 255-byte limit where <dst> fits), and carrying the pid so the sweep before the
# commit (§7) can tell a dead run's partial from a live one's. The stamp uses
# `touch -c`, so a partial removed meanwhile is never recreated empty and moved
# over the copy. On failure the last line of cat's, gpg's or mv's stderr is logged to stderr;
# the caller still logs its own WARNING.
#
# With `stamp`, which only the callers that skip on `-nt` pass, the copy's
# mtime is set from the source's; without it the copy keeps its encryption
# time, as other readers expect (the host credential mirror re-copies a .gpg
# only when its size or mtime differs, so a re-encrypt under a rotated
# passphrase must move the mtime).
#
# The copy is stamped one second past the source's mtime (whole seconds, read
# with the clock just before the read), so the callers' `[ "$dst" -nt "$src" ]`
# skip holds while the source is unchanged and fails once anything is appended
# after the read began: the source was at least two seconds old then, so an
# append lands past the stamp. A source younger than that, or with an mtime
# ahead of the clock, is stamped one second BEFORE its mtime, so the next run
# re-encrypts it rather than trust a copy an append in the same timestamp tick
# could have outrun. Only whole seconds are used: some coreutils
# implementations round `stat %.9Y` and `touch -d @s.ns` through a float by a
# few hundred nanoseconds, and `%Y` itself up by one just below a second
# boundary, which the one-second margins absorb.
encrypt_file() {
    local src="$1"
    local dst="$2"
    local want_stamp="${3:-}"
    backup_passphrase_valid "$_BACKUP_PASSPHRASE" || return 1
    local tmp secs now stamp
    local -a st
    secs="$(stat -L -c %Y -- "$src")" || return 1
    now="$(date +%s)"
    _ENCRYPT_ERR_TMP="$(mktemp -p "$GENESIS_BIG_TMP" encrypt.XXXXXX.err)" || return 1
    if ! tmp="$(mktemp -p "$(dirname -- "$dst")" ".genesis-partial.$$.XXXXXX")"; then
        log "  cannot create a partial file beside $dst" >&2
        rm -f -- "$_ENCRYPT_ERR_TMP"
        _ENCRYPT_ERR_TMP=""
        return 1
    fi
    _ENCRYPT_PARTIAL="$tmp"
    if cat -- "$src" 2>>"$_ENCRYPT_ERR_TMP" \
        | gpg --batch --yes --no-symkey-cache --passphrase-fd 3 \
            --symmetric --cipher-algo AES256 -o "$tmp" \
            3< <(printf '%s' "$_BACKUP_PASSPHRASE") 2>>"$_ENCRYPT_ERR_TMP"; then
        st=("${PIPESTATUS[@]}")
    else
        st=("${PIPESTATUS[@]}")
    fi
    if [ "${st[0]}" = 0 ] && [ "${st[1]}" = 0 ]; then
        if [ "$want_stamp" = stamp ]; then
            if [ $((now - secs)) -ge 2 ]; then
                stamp="@$((secs + 1))"
            else
                stamp="@$((secs - 1))"
            fi
            # A failed stamp still moves the copy: refusing would keep the
            # previous copy for good on a filesystem that will not set times.
            # The copy then keeps its encryption time, so a write that landed
            # after cat's EOF and before gpg finished waits for the source's
            # next change; the log says when the source did change.
            if ! touch -c -d "$stamp" -- "$tmp" 2>>"$_ENCRYPT_ERR_TMP" && [ -e "$tmp" ]; then
                local why
                why="$(tail -n1 "$_ENCRYPT_ERR_TMP" 2>/dev/null | tr -cd '[:print:]' | cut -c1-200)"
                if [ "$(stat -L -c %Y -- "$src" 2>/dev/null)" != "$secs" ]; then
                    log "  could not stamp $dst ($why); the source changed during the read, and that change may wait for its next write" >&2
                else
                    log "  could not stamp $dst ($why)" >&2
                fi
            fi
        fi
        # -T: a directory at <dst> is a failure, never a place to move into.
        if mv -f -T -- "$tmp" "$dst" 2>>"$_ENCRYPT_ERR_TMP"; then
            rm -f -- "$_ENCRYPT_ERR_TMP"
            _ENCRYPT_ERR_TMP="" _ENCRYPT_PARTIAL=""
            return 0
        fi
    fi
    rm -f -- "$tmp"
    # stderr, not stdout: a caller may capture stdout as its own result
    # (backup_payment_vault's one-line verdict is read from it).
    log "  encrypt failed: $(tail -n1 "$_ENCRYPT_ERR_TMP" 2>/dev/null | tr -cd '[:print:]' | cut -c1-200)" >&2
    rm -f -- "$_ENCRYPT_ERR_TMP"
    _ENCRYPT_ERR_TMP="" _ENCRYPT_PARTIAL=""
    return 1
}

# encrypt_stream <dst> — encrypt stdin to <dst>, same cipher and passphrase as
# encrypt_file. stdin carries the data, so the passphrase arrives on fd 3 from a
# pipe (never argv, never a file).
encrypt_stream() {
    local dst="$1"
    backup_passphrase_valid "$_BACKUP_PASSPHRASE" || return 1
    gpg --batch --yes --no-symkey-cache --passphrase-fd 3 \
        --symmetric --cipher-algo AES256 -o "$dst" 2>/dev/null \
        3< <(printf '%s' "$_BACKUP_PASSPHRASE")
}

# Git network ops run while the backup↔restore lock is held for the whole run,
# so an unbounded stall (half-open TCP to the remote — kernel retransmit can
# hang 10-15min) would block a concurrent DR restore past its wait. Bound them
# (named failure: stalled push/pull/clone holding the DR lock). GENESIS-
# overridable for slow links; -k SIGKILLs a SIGTERM-ignoring git.
_GIT_NET_TIMEOUT="${GENESIS_BACKUP_GIT_TIMEOUT:-300}"
_git_net() { timeout -k 10 "$_GIT_NET_TIMEOUT" git "$@"; }

# _roundtrip_ok <passphrase> <artifact.gpg> [stderr_file] — prove that the exact
# encrypted candidate decrypts, imports into a new database, and passes full
# integrity, foreign-key, and non-empty-schema checks.  Checking only the live
# source before `.dump` leaves a race; checking only the dump's COMMIT trailer
# misses broken UNIQUE indexes and other logical inconsistencies.
# The checks run in the same sqlite3 session that imported the dump. A lone
# ";" line first closes any statement the dump left unterminated (a dump cut
# inside a final CREATE VIEW would otherwise swallow the next word). Then
# BEGIN: a dump that left its transaction open (cut before COMMIT) would
# otherwise be checked as if complete, and BEGIN inside an open transaction is
# an error that -bail turns into a failure. One line, read back as the LAST
# "RT:" line of output.
_RT_CHECKS="BEGIN; SELECT 'RT:' || (SELECT group_concat(integrity_check, ';') FROM pragma_integrity_check) || '|' || (SELECT count(*) FROM pragma_foreign_key_check) || '|' || (SELECT count(*) FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%'); ROLLBACK;"
_RT_DECRYPT_RC=""  # the last round-trip's decrypt status: 0 = authenticated
_RT_SQLITE_RC=""   # the last round-trip's sqlite3 status

# _roundtrip_once <passphrase> <artifact.gpg> <stderr_file> <memory|disk>
_roundtrip_once() {
    local _pass="$1" _art="$2" _errf="$3" _mode="$4" _target _out _st _line _n
    local -a _sq=(sqlite3 -safe -bail)
    _RT_DECRYPT_RC=""
    _RT_SQLITE_RC=""
    # -safe also turns on DEFENSIVE, which refuses the writable_schema inserts
    # .dump emits for virtual tables (FTS5): turn that one flag back off, as
    # the plain shell does when it reads a dump header. -safe still refuses
    # .shell/.output/.open/.read, ATTACH and extensions.
    _sq+=(-cmd ".dbconfig defensive off")
    if [ "$_mode" = memory ]; then
        _target=":memory:"
        _sq+=(-cmd "PRAGMA temp_store=MEMORY")  # index sorts stay off the disk too
    else
        _VERIFY_DB=$(mktemp -p "$GENESIS_BIG_TMP")
        rm -f "$_VERIFY_DB"
        _target="$_VERIFY_DB"
    fi
    # The decrypted bytes are tentative until the decrypt tool exits 0 (GPG has
    # authenticated the whole message), so the result counts only on that exit
    # 0. The brace group exits with the decrypt status. sqlite3's own stderr is
    # discarded: its messages quote the failing SQL line, which is database
    # content, and ROUNDTRIP_DETAIL reaches backup_status.json and alerts. So
    # the cause of a sqlite3 failure (memory, a constraint, a parse error, a
    # full disk) is not recorded; only its exit status is.
    _out=$( {
            printf '%s' "$_pass" | python3 \
                "$_SCRIPT_DIR/../src/genesis/guardian/cred_integrity.py" decrypt-backup-stream "$_art" 2>>"$_errf"
            _st=${PIPESTATUS[1]}
            printf '\n;\n%s\n' "$_RT_CHECKS"
            exit "$_st"
        } | SQLITE_TMPDIR="$GENESIS_BIG_TMP" "${_sq[@]}" "$_target" 2>/dev/null
        _st="${PIPESTATUS[0]} ${PIPESTATUS[1]}"  # before any other command resets it
        echo
        echo "RT_STATUS=$_st" )
    if [ -n "${_VERIFY_DB:-}" ]; then
        rm -f "$_VERIFY_DB" "$_VERIFY_DB-journal" "$_VERIFY_DB-wal" "$_VERIFY_DB-shm"
        _VERIFY_DB=""
    fi
    _st=$(printf '%s\n' "$_out" | sed -n 's/^RT_STATUS=//p' | tail -n 1)
    _RT_DECRYPT_RC=${_st%% *}
    _RT_SQLITE_RC=${_st##* }
    _line=$(printf '%s\n' "$_out" | grep '^RT:' | tail -n 1) || _line=""
    [ "$_RT_DECRYPT_RC" = 0 ] && [ "$_RT_SQLITE_RC" = 0 ] || return 1
    # RT:ok|<foreign-key violations: 0>|<user schema objects: > 0, digits only>
    case "$_line" in RT:ok\|0\|*) _n=${_line#RT:ok|0|} ;; *) return 1 ;; esac
    case "$_n" in ''|*[!0-9]*|0) return 1 ;; esac
    return 0
}

# _roundtrip_ok <passphrase> <artifact.gpg> [stderr_file] — prove the exact
# encrypted candidate decrypts, rebuilds and passes the checks. When the
# in-memory rebuild fails (sqlite3 non-zero: memory exhausted or killed since
# the start-time check, which also breaks the decrypt's pipe), re-run once on
# disk before any verdict. A wrong passphrase leaves sqlite3 at 0 (it imports
# nothing), so it never causes a retry.
_roundtrip_ok() {
    local _pass="$1" _art="$2" _errf="${3:-/dev/null}"
    backup_passphrase_valid "$_pass" || return 1
    if _roundtrip_once "$_pass" "$_art" "$_errf" "${_VERIFY_MODE:-disk}"; then
        return 0
    fi
    if [ "${_VERIFY_MODE:-disk}" = memory ] && [ "$_RT_SQLITE_RC" != 0 ]; then
        log "SQLite: round-trip failed in memory (sqlite3 exit ${_RT_SQLITE_RC:-?}); retrying on disk"
        [ "$_errf" = /dev/null ] || : > "$_errf"
        _VERIFY_MODE=disk  # memory just ran short: later calls (escrow drift) stay on disk
        _roundtrip_once "$_pass" "$_art" "$_errf" disk
        return
    fi
    return 1
}

# _verify_sql_roundtrip <artifact.gpg> — classify the freshly-encrypted SQL
# archive's restorability and echo one verdict word:
#   RESTORABLE — decrypts with the passphrase a DR box would use (escrow if
#                present, else env). Ships off-site, normal success.
#   DRIFT      — decrypts with the ENV passphrase but NOT the escrowed one
#                (secrets.env rotated, escrow stale). The LOCAL backup is fine
#                (env-decryptable, and secrets.env is itself backed up), so this
#                is NOT a backup failure — but a real DR box (env gone) decrypts
#                with escrow and would fail, so the artifact is withheld from the
#                off-site COMPLETE snapshot and the caller surfaces "re-escrow".
#   CORRUPT    — does not decrypt with the ENV passphrase it was encrypted with
#                → the archive is damaged (bad GPG MDC / truncation). Hard fail.
# Happy path is ONE decrypt (escrow present & matches, or env-only & good); the
# second decrypt runs only to classify a first-decrypt failure.
_verify_sql_roundtrip() {
    local _art="$1" _errf
    _errf=$(mktemp -p "$GENESIS_BIG_TMP")
    _pick_verify_mode
    passphrase_escrow_lookup
    local _primary="$_BACKUP_PASSPHRASE" _have_escrow=false
    if [ -n "$ESCROW_PASSPHRASE" ]; then _primary="$ESCROW_PASSPHRASE"; _have_escrow=true; fi
    if _roundtrip_ok "$_primary" "$_art" "$_errf"; then
        rm -f "$_errf"
        ROUNDTRIP_VERDICT=RESTORABLE
        return 0
    fi
    # Primary failed. If the primary WAS escrow, an env-passphrase success means
    # drift (artifact good, escrow stale); env failure means genuine corruption.
    if $_have_escrow && _roundtrip_ok "$_BACKUP_PASSPHRASE" "$_art" /dev/null; then
        rm -f "$_errf"
        ROUNDTRIP_VERDICT=DRIFT
        return 0
    fi
    # Surface the gpg error, sanitized to printable ASCII: _write_status only
    # escapes quotes/backslashes, so a raw tab/CR/UTF-8 gpg message would make
    # backup_status.json invalid — and the health consumer's read_text()+
    # json.loads would then throw UnicodeDecodeError (uncaught → crashes health)
    # or JSONDecodeError (swallowed → suppresses the very CRITICAL this raises).
    ROUNDTRIP_DETAIL=$(LC_ALL=C tr -cd '[:print:]' < "$_errf" | cut -c1-200)
    # When sqlite3 failed, the decrypt usually fails too only because sqlite3
    # stopped reading (a broken pipe), so name the rebuild, never "authentication".
    if [ -n "$_RT_SQLITE_RC" ] && [ "$_RT_SQLITE_RC" != 0 ]; then
        ROUNDTRIP_DETAIL="database rebuild or checks failed (sqlite3 exit $_RT_SQLITE_RC, decrypt exit ${_RT_DECRYPT_RC:-?})"
    elif [ "$_RT_DECRYPT_RC" = 0 ]; then
        ROUNDTRIP_DETAIL="decrypt authenticated; database checks failed"
    fi
    rm -f "$_errf"
    ROUNDTRIP_VERDICT=CORRUPT
    return 0
}

# Collect expiring transcripts locally even if a later database check or
# off-site attempt fails. Only a complete capture can proceed to publication.
if [ "$_T2_POOL_MODE" = verified ] && ! _backup_pool_capture; then
    _T2_SOURCE_INCOMPLETE=true
    _FAILURE_CLASS="non_db"
    _FAILURE_STAGE="transcript_capture"
    _FAILURE_REASON="Local transcript capture incomplete"
    log "WARNING: local transcript capture incomplete, withholding verified snapshot"
fi

# Refuse before touching the backup clone or any database artifact.  A dump
# can sometimes finish despite index corruption, but promoting it would erase
# the provenance boundary between a known-good backup and a damaged source.
DB_FILE="$GENESIS_DIR/data/genesis.db"
if [ ! -f "$DB_FILE" ]; then
    die "SQLite source database not found at $DB_FILE"
fi
_DB_CHECK_OUTPUT=""
_DB_CHECK_ERR=""
_DB_CHECK_RC=0
if [ -x "$GENESIS_DIR/.venv/bin/python" ] \
    && [ -f "$GENESIS_DIR/src/genesis/db/integrity.py" ]; then
    # The verdict is the CLI's stdout alone. Its stderr (a warning such as a
    # last-pass record it could not write) is logged and joins the failure
    # detail, never the verdict: merged, a warning failed a healthy check.
    _DB_CHECK_ERRF=$(mktemp -p "$GENESIS_BIG_TMP") \
        || die "cannot create a temp file in $GENESIS_BIG_TMP for the integrity check"
    _DB_CHECK_OUTPUT=$(PYTHONPATH="$GENESIS_DIR/src" \
        "$GENESIS_DIR/.venv/bin/python" -m genesis.db.integrity check \
        "$DB_FILE" --source backup --quarantine-on-failure 2>"$_DB_CHECK_ERRF") \
        || _DB_CHECK_RC=$?
    _DB_CHECK_ERR=$(cat "$_DB_CHECK_ERRF" 2>/dev/null || true)
    rm -f "$_DB_CHECK_ERRF"
    _DB_CHECK_ERRF=""
    if [ -n "$_DB_CHECK_ERR" ]; then
        while IFS= read -r _line; do
            log "  integrity check stderr: $_line"
        done <<< "$_DB_CHECK_ERR"
    fi
else
    _DB_INTEGRITY_STATUS="indeterminate"
    _FAILURE_CLASS="db_integrity"
    _FAILURE_STAGE="integrity_checker_unavailable"
    die "SQLite integrity checker unavailable — refusing to create an unverified backup"
fi
if [ "$_DB_CHECK_RC" -ne 0 ] || [ "$_DB_CHECK_OUTPUT" != "OK" ]; then
    _DB_CHECK_DETAIL="$_DB_CHECK_OUTPUT"
    [ -z "$_DB_CHECK_ERR" ] || _DB_CHECK_DETAIL="${_DB_CHECK_DETAIL:+$_DB_CHECK_DETAIL
}$_DB_CHECK_ERR"
    _DB_CHECK_SAFE=$(printf '%s' "${_DB_CHECK_DETAIL:-no output}" \
        | LC_ALL=C tr -cd '[:print:]\n' | tr '\n' ';' | cut -c1-500)
    _DB_INTEGRITY_STATUS="indeterminate"
    _FAILURE_CLASS="db_integrity"
    _FAILURE_STAGE="source_integrity"
    # A stable failure creates the durable marker. Contain every long-lived
    # writer only when that marker exists; an identity-race result is
    # indeterminate evidence and must not claim that a replacement was corrupt.
    # (scripts/lib/db_contain.sh, shared with scripts/db_integrity_check.sh.)
    if genesis_db_quarantined "$GENESIS_DIR/.venv/bin/python" "$GENESIS_DIR/src" "$DB_FILE"; then
        _DB_INTEGRITY_STATUS="corrupt"
        genesis_db_stop_writers
    elif [ "$_DB_CHECK_RC" -eq 3 ]; then
        # Corruption proven, but the marker could not be written: contain it
        # anyway, and make the next boot run its blocking check.
        _DB_INTEGRITY_STATUS="corrupt"
        genesis_db_contain_unmarked "$GENESIS_DIR/.venv/bin/python" "$GENESIS_DIR/src"
    fi
    die "SQLite source integrity check failed — last-known-good SQL artifact and NAS snapshots preserved ($_DB_CHECK_SAFE)"
fi
_DB_INTEGRITY_STATUS="healthy"
log "SQLite source integrity check: ok"

# --- Clone or pull backup repo ---
if [ ! -d "$BACKUP_DIR/.git" ]; then
    # Determine backup repo URL: env var → auto-detect from existing clone → fail
    BACKUP_REPO="${GENESIS_BACKUP_REPO:-}"
    if [ -z "$BACKUP_REPO" ]; then
        log "GENESIS_BACKUP_REPO not set. Set it in secrets.env or environment."
        log "  Example: GENESIS_BACKUP_REPO=https://github.com/YOUR_USER/genesis-backups.git"
        die "Cannot clone backup repo without GENESIS_BACKUP_REPO"
    fi
    log "Cloning backup repo..."
    mkdir -p "$(dirname "$BACKUP_DIR")"
    _git_net clone "$BACKUP_REPO" "$BACKUP_DIR"
fi

cd "$BACKUP_DIR"

# Ensure git identity is configured (per-repo, not global)
git config user.name "Genesis Backup" 2>/dev/null || true
git config user.email "backup@genesis.local" 2>/dev/null || true
# Keep gc in-process: a detached auto-gc (gc.autoDetach default) inherits the
# held backup-restore lock fd and would hold the DR lock past script exit.
git config gc.autoDetach false 2>/dev/null || true

_git_net pull --rebase --quiet 2>/dev/null || log "WARNING: git pull failed, continuing with local state"

# --- 1. SQLite dump (encrypted — may hold memory-stored credentials/PII) ---
log "Backing up SQLite database..."
mkdir -p data
# Purge any pre-encryption plaintext dumps so they don't persist in the
# backup repo alongside the new encrypted form.
rm -f data/genesis.sql data/genesis.db
if [ -f "$DB_FILE" ]; then
    if ! $_ENCRYPT_READY; then
        log "WARNING: GENESIS_BACKUP_PASSPHRASE not set — skipping SQLite backup (refusing plaintext)"
    else
        # The dump streams straight into encryption, so the plaintext dump is
        # never written to a file before it is encrypted. awk passes the bytes
        # through unchanged and records the line count and whether the last line
        # is COMMIT; (a flag, never the line: on a killed dump that line can be an
        # INSERT holding a credential). A failing stage leaves a truncated artifact
        # behind, so the stage is read from PIPESTATUS and the artifact discarded:
        # a partial dump is never encrypted and promoted as if complete.
        _SQL_COUNT=$(mktemp -p "$GENESIS_BIG_TMP")
        _SQL_ARTIFACT_TMP="data/.genesis.sql.gpg.partial.$$"
        _sql_dump_rc=0
        _sql_enc_rc=0
        _sql_dump_why=""
        if sqlite3 "$DB_FILE" .dump 2>/dev/null \
            | awk -v out="$_SQL_COUNT" '{ print; done = ($0 == "COMMIT;") } END { print NR > out; print done + 0 > out }' \
            | encrypt_stream "$_SQL_ARTIFACT_TMP"; then
            :
        else
            _sql_ps=("${PIPESTATUS[@]}")
            _sql_dump_rc=$(( ${_sql_ps[0]:-1} | ${_sql_ps[1]:-1} ))
            _sql_enc_rc=${_sql_ps[2]:-1}
            # A failed gpg makes the stages before it fail too (SIGPIPE, or a
            # write error where SIGPIPE is ignored, as under systemd): report the
            # encryption failure, not a dump failure.
            [ "$_sql_enc_rc" -eq 0 ] || _sql_dump_rc=0
        fi
        _SQLITE_LINES=$(sed -n 1p "$_SQL_COUNT" 2>/dev/null) || _SQLITE_LINES=0
        case "$_SQLITE_LINES" in ''|*[!0-9]*) _SQLITE_LINES=0 ;; esac
        # sqlite3 exits 0 on a corrupt or locked DB and ends the dump with
        # "ROLLBACK; -- due to errors"; a complete dump ends with COMMIT;.
        if [ "$_sql_dump_rc" -eq 0 ] && [ "$_sql_enc_rc" -eq 0 ] \
            && [ "$(sed -n 2p "$_SQL_COUNT" 2>/dev/null)" != "1" ]; then
            _sql_dump_rc=1
            _sql_dump_why=" (dump did not end in COMMIT)"
        fi
        if [ "$_sql_dump_rc" -eq 0 ]; then
            if [ "$_sql_enc_rc" -eq 0 ]; then
                log "SQLite: $_SQLITE_LINES lines (encrypted)"
                # SF4 round-trip: classify the fresh artifact's restorability
                # (see _verify_sql_roundtrip). ROUNDTRIP_DETAIL is set (sanitized)
                # only on CORRUPT. _SQL_RESTORABLE gates the OFF-SITE upload so a
                # DR box never auto-selects a COMPLETE snapshot it can't decrypt.
                ROUNDTRIP_DETAIL=""
                ROUNDTRIP_VERDICT=""
                _verify_sql_roundtrip "$_SQL_ARTIFACT_TMP"
                case "$ROUNDTRIP_VERDICT" in
                    RESTORABLE)
                        mv "$_SQL_ARTIFACT_TMP" data/genesis.sql.gpg
                        _SQL_ARTIFACT_TMP=""
                        _SQL_FRESH=true
                        _SQL_RESTORABLE=true
                        _SQLITE_BACKUP_VERIFIED=true
                        log "SQLite: round-trip decrypt verified"
                        ;;
                    DRIFT)
                        # Local backup is fine (env-decryptable + secrets.env is
                        # itself backed up), so NOT a backup failure — but a real
                        # DR box decrypts with the stale escrow and would fail, so
                        # withhold this dump from the off-site COMPLETE snapshot
                        # (the last-good off-site copy, encrypted under the
                        # pre-rotation passphrase == the escrow, stays restorable)
                        # and surface a distinct re-escrow alert via the off-site
                        # path (never CRITICAL "backup failed").
                        mv "$_SQL_ARTIFACT_TMP" data/genesis.sql.gpg
                        _SQL_ARTIFACT_TMP=""
                        _SQL_FRESH=true
                        _SQL_RESTORABLE=false
                        _SQLITE_BACKUP_VERIFIED=true
                        _SQL_ESCROW_DRIFT=true
                        log "WARNING: SQL round-trip failed with the ESCROWED passphrase but SUCCEEDED with the env one — escrow is stale (secrets.env rotated?). Local backup OK; off-site DR degraded until re-escrow."
                        ;;
                    *)  # CORRUPT
                        _SQL_RESTORABLE=false
                        _FAILURE_CLASS="db_backup"
                        _FAILURE_STAGE="sqlite_roundtrip"
                        _FAILURE_REASON="${_FAILURE_REASON:+$_FAILURE_REASON; }SQL archive failed its round-trip with its own env passphrase (${ROUNDTRIP_DETAIL:-no gpg output}) — corrupt/unrestorable, withheld from off-site"
                        log "WARNING: $_FAILURE_REASON"
                        _SQLITE_LINES=0
                        rm -f "$_SQL_ARTIFACT_TMP"
                        _SQL_ARTIFACT_TMP=""
                        ;;
                esac
            else
                _FAILURE_CLASS="db_backup"
                _FAILURE_STAGE="sqlite_encrypt"
                log "WARNING: SQLite encryption failed"
                _SQLITE_LINES=0
                rm -f "$_SQL_ARTIFACT_TMP"
                _SQL_ARTIFACT_TMP=""
            fi
        else
            _FAILURE_CLASS="db_backup"
            _FAILURE_STAGE="sqlite_dump"
            _SQLITE_LINES=0
            log "WARNING: sqlite3 dump failed$_sql_dump_why"
            rm -f "$_SQL_ARTIFACT_TMP"
            _SQL_ARTIFACT_TMP=""
        fi
        rm -f "$_SQL_COUNT"
        _SQL_COUNT=""
    fi
else
    log "WARNING: genesis.db not found at $DB_FILE"
fi

# --- 2. Qdrant snapshots (encrypted — snapshots contain embedding vectors
#       and payloads derived from memory/DB content) ---
log "Backing up Qdrant collections..."
mkdir -p data/qdrant
# Purge any pre-encryption plaintext snapshots so they don't persist
# alongside the new encrypted form.
find data/qdrant -maxdepth 1 -name '*.snapshot' -type f -delete 2>/dev/null || true
for collection in episodic_memory knowledge_base; do
    # SF3 existence probe, branched on the HTTP code: only a real 404 is the
    # benign "collection absent" skip. Connection-refused/timeout/5xx mean the
    # SERVER is unreachable — with the old `curl -sf || continue` those read
    # as "may not exist" and every backup reported success with zero fresh
    # Qdrant payloads, forever (the audit's exact hole). --max-time 10: a
    # localhost liveness GET, not a transfer.
    # curl -w already prints "000" on a connection failure AND exits non-zero,
    # so `|| echo 000` would double-append → "000000"; swallow the exit with
    # `|| true` and default only a genuinely-empty capture (curl absent).
    _probe_code=$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 \
        "$QDRANT_URL/collections/$collection" 2>/dev/null || true)
    _probe_code=${_probe_code:-000}
    if [ "$_probe_code" = "404" ]; then
        log "Qdrant: collection $collection does not exist — skipping"
        continue
    elif [ "$_probe_code" != "200" ]; then
        # Server unreachable/erroring (000/timeout/5xx) — we CANNOT confirm the
        # collection exists. Qdrant is rebuildable from the verified SQL dump,
        # so this does not invalidate the SQLite artifact and an update may
        # continue. It is nevertheless an incomplete backup: persist and alert
        # it as a non-DB failure instead of reporting a false success.
        log "WARNING: Qdrant unreachable probing $collection (HTTP $_probe_code) — skipping (rebuildable from SQL)"
        _T2_SOURCE_INCOMPLETE=true
        _FAILURE_REASON="${_FAILURE_REASON:+$_FAILURE_REASON; }Qdrant unreachable probing $collection (HTTP $_probe_code)"
        if [ "$_FAILURE_CLASS" = "none" ]; then
            _FAILURE_CLASS="non_db"
            _FAILURE_STAGE="qdrant_probe"
        fi
        continue
    fi
    # Create snapshot via Qdrant API. --max-time 600: snapshot creation is a
    # server-side write of the full collection (~282MB and growing); bounded
    # so a wedged Qdrant can't hold the DR lock forever, sized ~10x a healthy
    # local snapshot write.
    snapshot_resp=$(curl -sf --max-time 600 -X POST "$QDRANT_URL/collections/$collection/snapshots" 2>/dev/null) || {
        log "WARNING: Qdrant snapshot creation failed for $collection"
        _QDRANT_FAILED="$_QDRANT_FAILED $collection(create)"
        continue
    }
    snapshot_name=$(echo "$snapshot_resp" | python3 -c "import sys,json; print(json.load(sys.stdin)['result']['name'])" 2>/dev/null) || {
        log "WARNING: Could not parse snapshot response for $collection"
        _QDRANT_FAILED="$_QDRANT_FAILED $collection(parse)"
        continue
    }
    # Download snapshot. --max-time 900: a localhost transfer of the full
    # collection; bounded against a hung server, generous for a healthy one.
    curl -sf --max-time 900 "$QDRANT_URL/collections/$collection/snapshots/$snapshot_name" \
        -o "data/qdrant/${collection}.snapshot" 2>/dev/null || {
        log "WARNING: Could not download snapshot for $collection"
        _QDRANT_FAILED="$_QDRANT_FAILED $collection(download)"
        continue
    }

    # Encrypt. Refuse plaintext if no passphrase — Qdrant snapshots are
    # not opaque enough to ship plaintext to the backup repo.
    if ! $_ENCRYPT_READY; then
        log "WARNING: GENESIS_BACKUP_PASSPHRASE not set — skipping Qdrant snapshot for $collection (refusing plaintext)"
        rm -f "data/qdrant/${collection}.snapshot"
    elif encrypt_file "data/qdrant/${collection}.snapshot" "data/qdrant/${collection}.snapshot.gpg"; then
        rm -f "data/qdrant/${collection}.snapshot"
        _QDRANT_COUNT=$(( _QDRANT_COUNT + 1 ))
        _QDRANT_FRESH="$_QDRANT_FRESH $collection"
        log "Qdrant: $collection ($(du -sh "data/qdrant/${collection}.snapshot.gpg" | cut -f1), encrypted)"
    else
        log "WARNING: Qdrant encryption failed for $collection"
        _QDRANT_FAILED="$_QDRANT_FAILED $collection(encrypt)"
        rm -f "data/qdrant/${collection}.snapshot"
    fi

    # Clean up snapshot from Qdrant server. --max-time 60: a local best-effort
    # DELETE (failure mode: a wedged Qdrant leaves the server-side snapshot to
    # its own retention — non-fatal, `|| true`); bounded only so a hung server
    # can't stall the backup here.
    curl -sf --max-time 60 -X DELETE "$QDRANT_URL/collections/$collection/snapshots/$snapshot_name" >/dev/null 2>&1 || true
done
# A collection that EXISTS but produced no fresh payload is a backup failure
# (success:false → CRITICAL + Telegram), not a quiet gap: restore auto-selects
# the newest COMPLETE snapshot, so silence here would let stale-or-missing
# vectors masquerade as current until a disaster surfaces it.
if [ -n "$_QDRANT_FAILED" ]; then
    if [ "$_FAILURE_CLASS" = "none" ]; then
        _FAILURE_CLASS="non_db"
        _FAILURE_STAGE="qdrant_snapshot"
    fi
    _FAILURE_REASON="${_FAILURE_REASON:+$_FAILURE_REASON; }Qdrant backup failed for:${_QDRANT_FAILED}"
fi

# --- 3. CC session transcripts (encrypted — contain conversation PII) ---
#
# RETENTION POLICY — KEEP FOREVER BY DEFAULT. Backed-up transcripts are Genesis's
# durable long-term conversational memory. The LOCAL store (~/.claude/projects)
# expires on Claude Code's cleanupPeriodDays, but the BACKUP is the permanent
# archive: transcripts/*.gpg accumulate here and are NEVER auto-pruned (the only
# delete below is the pre-encryption plaintext staging, not the .gpg archive).
# Any future retention work (GFS snapshot pruning, local-staging prune) MUST
# EXEMPT transcripts/ — a user may opt into expiry, but the system must never
# auto-expire transcripts the way the local store does.
log "Backing up CC transcripts..."
mkdir -p transcripts
# Purge any pre-encryption plaintext transcripts (staging only — NOT the .gpg).
find transcripts -maxdepth 1 -name '*.jsonl' -type f -delete 2>/dev/null || true
if [ "$_T2_POOL_MODE" = verified ]; then
    log "Verified transcript staging: $_TRANSCRIPT_COUNT local captures"
elif [ -d "$TRANSCRIPT_DIR" ]; then
    if ! $_ENCRYPT_READY; then
        log "WARNING: GENESIS_BACKUP_PASSPHRASE not set — skipping transcripts (refusing plaintext)"
    else
        # Encrypt each jsonl to transcripts/<name>.jsonl.gpg. Skip re-encryption
        # when the encrypted copy is newer than the source (mirrors cp -u).
        while IFS= read -r -d '' src; do
            name=$(basename "$src")
            dst="transcripts/${name}.gpg"
            if [ -f "$dst" ] && [ "$dst" -nt "$src" ]; then
                continue
            fi
            encrypt_file "$src" "$dst" stamp || log "WARNING: failed to encrypt $name"
        done < <(find "$TRANSCRIPT_DIR" -maxdepth 1 -name '*.jsonl' -type f -print0)
        _TRANSCRIPT_COUNT=$(find transcripts -maxdepth 1 -name '*.jsonl.gpg' 2>/dev/null | wc -l)
        log "Transcripts: $_TRANSCRIPT_COUNT files (encrypted)"
    fi
else
    log "WARNING: transcript directory not found"
fi

# --- 4. Auto-memory files (encrypted — auto-memory can hold credentials/PII) ---
log "Backing up auto-memory..."
mkdir -p memory
# Purge any pre-encryption plaintext memory files.
find memory -type f ! -name '*.gpg' -delete 2>/dev/null || true
if _backup_source_directory "$MEMORY_DIR"; then
    if ! $_ENCRYPT_READY; then
        log "WARNING: GENESIS_BACKUP_PASSPHRASE not set — skipping memory (refusing plaintext)"
    else
        # Walk the memory directory, preserve relative structure, encrypt each file.
        # Skip re-encryption when the encrypted copy is newer than the source.
        while IFS= read -r -d '' src; do
            if [ "$src" = "//find-failed" ]; then _T2_SOURCE_INCOMPLETE=true; break; fi
            rel="${src#$MEMORY_DIR/}"
            dst="memory/${rel}.gpg"
            mkdir -p "$(dirname "$dst")"
            if [ "$_T2_POOL_MODE" != verified ] && [ -f "$dst" ] && [ "$dst" -nt "$src" ]; then
                continue
            fi
            encrypt_file "$src" "$dst" stamp || { _T2_SOURCE_INCOMPLETE=true; log "WARNING: failed to encrypt $rel"; }
        done < <(_backup_find_checked "$MEMORY_DIR" -type f)
        _MEMORY_COUNT=$(find memory -type f -name '*.gpg' 2>/dev/null | wc -l)
        log "Memory: $_MEMORY_COUNT files (encrypted)"
    fi
else
    log "WARNING: memory directory not found"
fi

# --- 5. CC memory local backup (in-repo, for portability) ---
log "Backing up CC memory to genesis repo..."
if [ -x "$GENESIS_DIR/scripts/backup_cc_memory.sh" ]; then
    bash "$GENESIS_DIR/scripts/backup_cc_memory.sh" "$GENESIS_DIR" || \
        log "WARNING: CC memory backup failed"
else
    log "WARNING: backup_cc_memory.sh not found"
fi

# --- 6. Local config overlays (user customizations, gitignored) ---
log "Backing up local config overlays..."
mkdir -p config_overrides
_LOCAL_OVERLAY_COUNT=0
if _backup_source_directory "$GENESIS_DIR/config"; then
    if [ "$_T2_POOL_MODE" = verified ]; then
        while IFS= read -r -d '' f; do
            if [ "$f" = "//find-failed" ] || ! cp -- "$f" config_overrides/; then
                _T2_SOURCE_INCOMPLETE=true
                break
            fi
        done < <(_backup_find_checked "$GENESIS_DIR/config" -maxdepth 1 -name '*.local.yaml')
    else
        find "$GENESIS_DIR/config" -maxdepth 1 -name "*.local.yaml" | while IFS= read -r f; do
            cp "$f" config_overrides/ && _LOCAL_OVERLAY_COUNT=$(( _LOCAL_OVERLAY_COUNT + 1 ))
        done
    fi
    _LOCAL_OVERLAY_COUNT=$(find config_overrides -name "*.local.yaml" 2>/dev/null | wc -l)
    log "Local overlays: $_LOCAL_OVERLAY_COUNT files"
fi

# --- 6b. Infrastructure body schema (Tier 1) ---
# profile.json is regenerable, but annotations.json is LLM-spent judgment and
# the rendered doc keeps restores self-describing. Small (<100KB), plain copy —
# the backups repo is private.
if [ -d "$HOME/.genesis/infrastructure" ]; then
    log "Backing up infrastructure profile..."
    mkdir -p infrastructure
    for _f in profile.json annotations.json INFRASTRUCTURE.md; do
        [ -f "$HOME/.genesis/infrastructure/$_f" ] && cp "$HOME/.genesis/infrastructure/$_f" infrastructure/
    done
fi

# --- 6c. Eval golden sets (encrypted — hand-graded rubric calibration data
# holding recalled memory content: PII-bearing like section 4, and expensive
# to recreate. Install-local (~/.genesis/eval), absent on a fresh install. ---
_EVAL_DIR="$HOME/.genesis/eval"
if _backup_source_directory "$_EVAL_DIR"; then
    log "Backing up eval golden sets..."
    mkdir -p eval
    # Purge any pre-encryption plaintext.
    find eval -type f ! -name '*.gpg' -delete 2>/dev/null || true
    if ! $_ENCRYPT_READY; then
        log "WARNING: GENESIS_BACKUP_PASSPHRASE not set — skipping eval (refusing plaintext)"
    else
        while IFS= read -r -d '' src; do
            if [ "$src" = "//find-failed" ]; then _T2_SOURCE_INCOMPLETE=true; break; fi
            rel="${src#"$_EVAL_DIR"/}"
            dst="eval/${rel}.gpg"
            mkdir -p "$(dirname "$dst")"
            if [ "$_T2_POOL_MODE" != verified ] && [ -f "$dst" ] && [ "$dst" -nt "$src" ]; then
                continue
            fi
            encrypt_file "$src" "$dst" stamp || { _T2_SOURCE_INCOMPLETE=true; log "WARNING: failed to encrypt eval/$rel"; }
        done < <(_backup_find_checked "$_EVAL_DIR" -type f)
        _EVAL_COUNT=$(find eval -type f -name '*.gpg' 2>/dev/null | wc -l)
        log "Eval golden sets: $_EVAL_COUNT files (encrypted)"
    fi
fi

# --- 6e. Per-install identity files (encrypted — USER.md is the owner's profile) ---
# The files in src/genesis/identity/ that each install writes for itself: USER.md,
# the SOUL.md/VOICE.md copies seeded from their .example, and the <stem>.local.md
# layers. A name counts only when it is a .local.md or its .example sibling ships
# beside it, so a file the repo still ships as tracked (no .example yet) is left to
# the repo, and the runtime-regenerated files are outside the pattern.
_IDENTITY_SRC="$GENESIS_DIR/src/genesis/identity"
_IDENTITY_COUNT=0
# A file this run could not capture is reported like an extra directory left out:
# in the snapshot's COMPLETE marker, the status file and the incomplete-extras alert.
# (Collected here, folded into the extras counters once §6f has set them up.)
_IDENTITY_GAPS=()
_identity_gap() {
    # "*" (the whole directory) and "(listing)" are labels; anything else is a file
    # name, quoted so a control byte cannot break the alert or the manifest line.
    local _n="$1"
    case "$_n" in
        '*'|'(listing)') ;;
        *) _n="$(LC_ALL=C printf '%q' "$_n" | cut -c1-120)" ;;
    esac
    _IDENTITY_GAPS+=("identity/$_n ($2)")
}
# Whether the kept copy $1 opens with the current passphrase (decrypted to nowhere):
# 0 it opens; 1 gpg says the passphrase is wrong ("Bad session key"); 2 anything
# else (damaged data, a gpg or agent failure), whose reason is left in
# _COPY_OPENS_ERR. MEASURED (gpg 2.4): "Bad session key" comes from a wrong
# passphrase and also from a copy cut off inside its key packet; either way this
# passphrase cannot open it, so restore cannot use it and setting it aside loses
# nothing restorable. Damage further in ("Invalid packet", zlib errors) and every
# transient failure return 2 and leave the copy in place.
_copy_opens() {
    _COPY_OPENS_ERR="$(LC_ALL=C gpg --batch --quiet --no-symkey-cache --passphrase-fd 3 --decrypt -- "$1" \
        3< <(printf '%s' "$_BACKUP_PASSPHRASE") 2>&1 >/dev/null)" && return 0
    case "$_COPY_OPENS_ERR" in
        *"Bad session key"*) return 1 ;;
        *) return 2 ;;
    esac
}
# Set the unopenable copy $1 aside in <its dir>/unopenable/<name>.<UTC stamp>.gpg
# (still ending in .gpg, so each section's plaintext purge leaves it alone): kept
# in the private repo (git history included), but out of the top level, which is
# all the off-site upload and restore read. So the gap it reports is raised once,
# by the run that moves it, and later runs are clean (owner ruling 2026-11-25).
_set_aside_unopenable() {
    local _dir="${1%/*}/unopenable"
    local _base="${1##*/}"
    mkdir -p -- "$_dir" && mv -f -- "$1" "$_dir/${_base%.gpg}.$(date -u +%Y%m%dT%H%M%SZ).gpg"
}
# After a complete listing, every top-level copy in $1 that this run did not prove
# (a source gone, a fresh seed, a symlink, a failed encrypt) is test-decrypted. A
# copy gpg says was made under another passphrase is set aside once (owner ruling
# 2026-11-25), unless the escrowed passphrase has drifted from this one, in which
# case this run cannot judge it. Any other failure leaves the copy in place. Every
# such copy is a gap through $2 (the section's gap function). $3... are the names
# proven this run.
_sweep_kept_copies() {
    local _dir="$1" _gap="$2" _c _cn _p _seen _rc
    shift 2
    while IFS= read -r -d '' _c; do
        _cn="${_c##*/}"
        _seen=false
        for _p in "$@"; do [ "$_p" = "$_cn" ] && _seen=true; done
        $_seen && continue
        _rc=0
        _copy_opens "$_c" || _rc=$?
        [ "$_rc" -eq 0 ] && continue
        if [ "$_rc" -eq 1 ] && ! $_SQL_ESCROW_DRIFT && _set_aside_unopenable "$_c"; then
            log "WARNING: $_dir/${_cn%.gpg}: kept copy was made under another passphrase and no source re-made it this run; set aside in $_dir/unopenable/, which restore does not use"
            "$_gap" "${_cn%.gpg}" "kept copy did not open with the current passphrase; set aside"
        else
            log "WARNING: $_dir/${_cn%.gpg}: kept copy could not be verified with the current passphrase; left in place (${_COPY_OPENS_ERR:0:160})"
            "$_gap" "${_cn%.gpg}" "kept copy could not be verified with the current passphrase"
        fi
    done < <(find "$_dir" -maxdepth 1 -type f -name '*.gpg' -print0 2>/dev/null)
}
_identity_copy_matches() {
    # Whether the kept copy $1 decrypts to exactly the file $2. Unreadable reads as
    # "differs", so the copy is re-encrypted rather than trusted.
    gpg --batch --quiet --no-symkey-cache --passphrase-fd 3 --decrypt -- "$1" \
        3< <(printf '%s' "$_BACKUP_PASSPHRASE") 2>/dev/null | cmp -s - "$2"
}
mkdir -p identity
find identity -type f ! -name '*.gpg' -delete 2>/dev/null || true
if [ -L "$_IDENTITY_SRC" ]; then
    # find does not descend a symlinked start point, so nothing would be captured:
    # the kept copies stay as they are and the run reports the gap.
    _T2_SOURCE_INCOMPLETE=true
    log "WARNING: $_IDENTITY_SRC is a symlink — identity copies left as they are"
    _identity_gap "*" "identity directory is a symlink"
elif [ -d "$_IDENTITY_SRC" ]; then
    log "Backing up per-install identity files..."
    if ! $_ENCRYPT_READY; then
        log "WARNING: GENESIS_BACKUP_PASSPHRASE not set — skipping identity files (refusing plaintext)"
        _identity_gap "*" "no backup passphrase; identity files not captured"
    else
        # The listing goes through a file so a failed find is SEEN and reported. No
        # copy is ever deleted: as for memory, eval and the repo config overlays, a
        # file deleted here comes back on a disaster-recovery restore, which is
        # recoverable by deleting it again, where a wrong prune would lose data.
        _identity_list_ok=true
        _identity_proven=()  # copies shown this run to open with the current passphrase
        _identity_list="$(mktemp -p "$GENESIS_BIG_TMP" identity-list.XXXXXX)" || _identity_list_ok=false
        if $_identity_list_ok; then
            # Regular files and symlinks both: a symlink is never followed (like every
            # other section), but its kept copy stays, with a warning, below.
            find "$_IDENTITY_SRC" -maxdepth 1 \( -type f -o -type l \) -name '*.md' -print0 >"$_identity_list" \
                || _identity_list_ok=false
        fi
        if ! $_identity_list_ok; then
            _T2_SOURCE_INCOMPLETE=true
            log "WARNING: could not list $_IDENTITY_SRC — identity copies left as they are"
            _identity_gap "*" "listing failed"
        else
            _identity_listed=$(tr -cd '\0' <"$_identity_list" | wc -c)
            _identity_read=0
            while IFS= read -r -d '' src; do
                _identity_read=$((_identity_read + 1))
                name="${src##*/}"
                case "$name" in
                    *.local.md) ;;
                    USER.md|SOUL.md|VOICE.md) [ -f "$src.example" ] || continue ;;
                    *) continue ;;
                esac
                # The off-site restore reads back only names matching restore.sh's
                # payload rule; a name outside it would be uploaded and never come back.
                if [[ ! "$name" =~ ^[A-Za-z0-9_][A-Za-z0-9._-]*$ ]]; then
                    _T2_SOURCE_INCOMPLETE=true
                    log "WARNING: identity/$name has characters restore cannot read back; not backed up (rename it)"
                    _identity_gap "$name" "name restore cannot read"
                    continue
                fi
                dst="identity/$name.gpg"
                if [ -L "$src" ]; then
                    _T2_SOURCE_INCOMPLETE=true
                    log "WARNING: identity/$name is a symlink — not followed; its last copy is kept"
                    _identity_gap "$name" "symlink, last copy kept"
                    continue
                fi
                # A file byte-identical to its .example is a fresh seed (a rebuilt box
                # before its restore): it never replaces a copy already kept.
                if [ -f "$dst" ] && [ -f "$src.example" ] && cmp -s -- "$src" "$src.example"; then
                    continue
                fi
                # Compared by content, never by mtime: a freshly cloned backups repo
                # gives every copy its checkout time, which says nothing about the file.
                if [ -f "$dst" ] && _identity_copy_matches "$dst" "$src"; then
                    _identity_proven+=("$name.gpg")
                    continue
                fi
                if encrypt_file "$src" "$dst" stamp; then
                    _identity_proven+=("$name.gpg")
                else
                    _T2_SOURCE_INCOMPLETE=true
                    log "WARNING: failed to encrypt identity/$name — this snapshot lacks its current copy"
                    _identity_gap "$name" "not captured"
                fi
            done <"$_identity_list"
            if [ "$_identity_read" -ne "$_identity_listed" ]; then
                _T2_SOURCE_INCOMPLETE=true
                log "WARNING: read $_identity_read of $_identity_listed identity names — the rest keep their last copies"
                _identity_gap "(listing)" "read stopped early"
            fi
            # Every kept copy must open with the passphrase restore will use; after
            # a short read the unread names were never proven, so no sweep.
            if [ "$_identity_read" -eq "$_identity_listed" ]; then
                _sweep_kept_copies identity _identity_gap "${_identity_proven[@]+"${_identity_proven[@]}"}"
            fi
        fi
        [ -n "${_identity_list:-}" ] && rm -f -- "$_identity_list"
        _IDENTITY_COUNT=$(find identity -maxdepth 1 -type f -name '*.gpg' 2>/dev/null | wc -l)
        log "Identity files: $_IDENTITY_COUNT files (encrypted)"
    fi
fi

# --- 6g. User config directory (encrypted — overlays can hold addresses and IDs) ---
# ~/.genesis/config holds what this install set for itself: the settings overlays
# (<stem>.local.yaml, written by the settings API and the dashboard), whole-file
# replacements and helper files. genesis.yaml is left to §8, which already
# encrypts it; per-box, in-flight and backup copies are left out (the case list
# below). Same rules as §6e: a symlink is never followed, a copy is never deleted
# (a deleted file comes back on restore), and every capture failure is a gap.
# The copies are FLAT (the off-site pull reads one level, and its payload names
# allow no `/`): a nested path's `/` is written `__`, so modules/x.yaml is
# user_config/modules__x.yaml.gpg. A real name containing `__` would be ambiguous,
# so it is skipped with a warning.
_USER_CONFIG_SRC="$HOME/.genesis/config"
_T2_CONFIG_TARGET=""
_T2_CONFIG_ARCHIVE=""
_USER_CONFIG_COUNT=0
mkdir -p user_config
find user_config -type f ! -name '*.gpg' -delete 2>/dev/null || true
_ucfg_gap() {
    local _n="$1"
    case "$_n" in
        '*'|'(listing)') ;;
        *) _n="$(LC_ALL=C printf '%q' "$_n" | cut -c1-120)" ;;
    esac
    _IDENTITY_GAPS+=("user_config/$_n ($2)")
}
# A listing is only intent. Verified coverage depends on the actual §6f result.
_ucfg_real_is_extra() {
    local _real _e
    local -a _es=()
    _real="$(realpath -m -- "$_USER_CONFIG_SRC" 2>/dev/null)" || return 1
    IFS=':' read -r -a _es <<< "${GENESIS_BACKUP_EXTRA_DIRS:-}"
    for _e in "${_es[@]+"${_es[@]}"}"; do
        # shellcheck disable=SC2088
        case "$_e" in "~/"*) _e="$HOME/${_e#\~/}" ;; esac
        [ -n "$_e" ] && [ "$(realpath -m -- "$_e" 2>/dev/null)" = "$_real" ] && return 0
    done
    return 1
}
if [ -L "$_USER_CONFIG_SRC" ]; then
    if [ "$_T2_POOL_MODE" = verified ]; then
        backup_capture_path _T2_CONFIG_TARGET realpath -e -- "$_USER_CONFIG_SRC" || _T2_SOURCE_INCOMPLETE=true
    fi
    log "WARNING: $_USER_CONFIG_SRC is a symlink — user config copies left as they are"
    if ! _ucfg_real_is_extra; then
        _ucfg_gap "*" "config directory is a symlink; list its real directory in GENESIS_BACKUP_EXTRA_DIRS"
    fi
elif [ -d "$_USER_CONFIG_SRC" ]; then
    log "Backing up the user config directory..."
    if ! $_ENCRYPT_READY; then
        log "WARNING: GENESIS_BACKUP_PASSPHRASE not set — skipping user config (refusing plaintext)"
        _ucfg_gap "*" "no backup passphrase; config files not captured"
    else
        # No copy is ever deleted (as §6e, memory and eval): a settings file deleted
        # here comes back on a disaster-recovery restore, which deleting it again
        # undoes, where a wrong prune would lose the setting.
        _ucfg_list_ok=true
        _ucfg_proven=()  # copies shown this run to open with the current passphrase
        _ucfg_list="$(mktemp -p "$GENESIS_BIG_TMP" user-config-list.XXXXXX)" || _ucfg_list_ok=false
        if $_ucfg_list_ok; then
            find "$_USER_CONFIG_SRC" \( -type f -o -type l \) -print0 >"$_ucfg_list" || _ucfg_list_ok=false
        fi
        if ! $_ucfg_list_ok; then
            # A partial listing is never used: the readable files keep their last copies
            # and the run reports the gap, so the snapshot is not marked complete.
            _T2_SOURCE_INCOMPLETE=true
            log "WARNING: could not list $_USER_CONFIG_SRC — user config copies left as they are"
            _ucfg_gap "*" "listing failed"
        else
            _ucfg_listed=$(tr -cd '\0' <"$_ucfg_list" | wc -c)
            _ucfg_read=0
            while IFS= read -r -d '' src; do
                _ucfg_read=$((_ucfg_read + 1))
                rel="${src#"$_USER_CONFIG_SRC"/}"
                case "$rel" in
                    # genesis.yaml: §8 owns it. watchgod.conf and serena-shared.json are
                    # regenerated per box (bootstrap writes this box's paths into them).
                    # codebase-managed.json holds this box's paths and is never rewritten
                    # once present, so an old box's copy would block its configure step.
                    # genesis.malformed-*.yaml are copies of genesis.yaml (§8's). *.tmp
                    # and codebase-managed.json.<hex> are writers' files in flight.
                    genesis.yaml|watchgod.conf|serena-shared.json|codebase-managed.json|codebase-managed.json.*|genesis.malformed-*|*.bak-*|*.tmp) continue ;;
                    # `__` stands for `/`, so a name that already holds `__`, or puts a
                    # `_` next to a `/`, would decode to another path.
                    *__*|*_/*|*/_*)
                        _T2_SOURCE_INCOMPLETE=true
                        log "WARNING: user config $rel has '__' or a '_' beside a '/' in its path, which the flat copy cannot keep apart — not backed up"
                        _ucfg_gap "$rel" "name the flat copy cannot keep apart"
                        continue ;;
                esac
                _ucfg_flat="${rel//\//__}.gpg"
                # The off-site restore reads back only names matching its payload rule.
                if [[ ! "$_ucfg_flat" =~ ^[A-Za-z0-9_][A-Za-z0-9._-]*$ ]]; then
                    _T2_SOURCE_INCOMPLETE=true
                    log "WARNING: user config $rel has characters restore cannot read back; not backed up (rename it)"
                    _ucfg_gap "$rel" "name restore cannot read"
                    continue
                fi
                dst="user_config/$_ucfg_flat"
                if [ -L "$src" ]; then
                    _T2_SOURCE_INCOMPLETE=true
                    log "WARNING: user config $rel is a symlink — not followed; its last copy is kept"
                    _ucfg_gap "$rel" "symlink, last copy kept"
                    continue
                fi
                # By content, never by mtime (see §6e). A copy the current passphrase
                # cannot open (one made before a rotation) reads as "differs" and is
                # re-encrypted; copies with no source left are checked by the sweep below.
                if [ -f "$dst" ] && _identity_copy_matches "$dst" "$src"; then
                    _ucfg_proven+=("$_ucfg_flat")
                    continue
                fi
                if encrypt_file "$src" "$dst" stamp; then
                    _ucfg_proven+=("$_ucfg_flat")
                else
                    # Vanished only when its directory can still be searched: a
                    # permission error also fails -e, and that is a gap.
                    if [ ! -e "$src" ] && [ ! -L "$src" ] && [ -x "$(dirname -- "$src")" ]; then
                        log "User config: $rel was removed during the run; its last copy stays"
                    else
                        _T2_SOURCE_INCOMPLETE=true
                        log "WARNING: failed to encrypt user config $rel — this snapshot lacks its current copy"
                        _ucfg_gap "$rel" "not captured"
                    fi
                fi
            done <"$_ucfg_list"
            if [ "$_ucfg_read" -ne "$_ucfg_listed" ]; then
                _T2_SOURCE_INCOMPLETE=true
                log "WARNING: read $_ucfg_read of $_ucfg_listed user config names — the rest keep their last copies"
                _ucfg_gap "(listing)" "read stopped early"
            fi
            # As §6e: a kept copy not re-made above must still open, or it is a gap.
            if [ "$_ucfg_read" -eq "$_ucfg_listed" ]; then
                _sweep_kept_copies user_config _ucfg_gap "${_ucfg_proven[@]+"${_ucfg_proven[@]}"}"
            fi
        fi
        [ -n "${_ucfg_list:-}" ] && rm -f -- "$_ucfg_list"
        _USER_CONFIG_COUNT=$(find user_config -maxdepth 1 -type f -name '*.gpg' 2>/dev/null | wc -l)
        log "User config: $_USER_CONFIG_COUNT files (encrypted)"
    fi
fi

# --- 6h. User-level Claude Code config (encrypted — install-local instructions,
#       skills, hookify rules, hooks and personas; overlaid on repo-tracked files) ---
# This section backs up user-level state that cannot be rebuilt from the repo:
#   .claude/CLAUDE.md — global instructions for the install
#   .claude/skills/ — skills authored on this install (not symlinks into repo
#     or git checkouts). Non-repo skills are those outside $GENESIS_DIR/.claude/skills
#     that are not git checkouts; the section skips repo-tracked skills.
#   .claude/hookify/*.local.md — per-hook local rules
#   .claude/hooks/ — hook dispatcher and helper scripts
#   .claude/personas/ — persona configurations
# All payloads are GPG-encrypted using the same passphrase as the rest of the backup.
_CLAUDE_SRC="$HOME/.claude"
_CLAUDE_COUNT=0
mkdir -p claude_backup
# Purge any pre-encryption plaintext files so they don't persist alongside .gpg.
find claude_backup -type f ! -name '*.gpg' -delete 2>/dev/null || true
# Collect all candidate files (excluding those inside the repo's .claude directory).
# Repo-tracked skills under $GENESIS_DIR/.claude/skills are excluded; only install-local
# skills (neither symlinks into repo nor git checkouts) are captured.
_candidate_files=()
# CLAUDE.md
[ -f "$_CLAUDE_SRC/CLAUDE.md" ] && _candidate_files+=("$_CLAUDE_SRC/CLAUDE.md")
# skills/ — only non-repo, non-symlink directories
if [ -d "$_CLAUDE_SRC/skills" ]; then
    while IFS= read -r -d '' sdir; do
        if [ "$sdir" = "//find-failed" ]; then
            _T2_SOURCE_INCOMPLETE=true
            log "WARNING: could not list $_CLAUDE_SRC/skills"
            break
        fi
        # Skip if it's a symlink into the repo
        [ -L "$sdir" ] && continue
        # Skip if it's a git checkout (any work tree or .git entry)
        if [ -e "$sdir/.git" ] || [ "$(git -C "$sdir" rev-parse --is-inside-work-tree 2>/dev/null || true)" = "true" ]; then
            continue
        fi
        # It's an install-local skill directory. Recurse the whole skill tree:
        # assets such as skills/<name>/references/exemplars/*.md sit levels
        # below the skill directory and are not reconstructable from the repo.
        while IFS= read -r -d '' sf; do
            if [ "$sf" = "//find-failed" ]; then
                _T2_SOURCE_INCOMPLETE=true
                log "WARNING: could not list Claude skill files under $sdir"
                break
            fi
            [ -f "$sf" ] || continue
            _candidate_files+=("$sf")
        done < <(find "$sdir" -type f ! -path '*/.git/*' ! -name '.git' -print0 2>/dev/null || printf '%s\0' //find-failed)
    # Top-level entries only: each is one skill root (a nested skills/x/y tree
    # is captured whole by that root's recursive find above), so descending
    # every subdirectory as its own root would only collect duplicates.
    done < <(find "$_CLAUDE_SRC/skills" -mindepth 1 -maxdepth 1 -type d -print0 2>/dev/null || printf '%s\0' //find-failed)
fi
# hookify/*.local.md
if [ -d "$_CLAUDE_SRC/hookify" ]; then
    while IFS= read -r -d '' hfile; do
        if [ "$hfile" = "//find-failed" ]; then
            _T2_SOURCE_INCOMPLETE=true
            log "WARNING: could not list $_CLAUDE_SRC/hookify"
            break
        fi
        [ -f "$hfile" ] || continue
        # Only .local.md files
        case "$hfile" in
            *.local.md) _candidate_files+=("$hfile") ;;
        esac
    done < <(find "$_CLAUDE_SRC/hookify" -maxdepth 1 -type f -name '*.local.md' -print0 2>/dev/null || printf '%s\0' //find-failed)
fi
# hooks/
if [ -d "$_CLAUDE_SRC/hooks" ]; then
    while IFS= read -r -d '' hfile; do
        if [ "$hfile" = "//find-failed" ]; then
            _T2_SOURCE_INCOMPLETE=true
            log "WARNING: could not list $_CLAUDE_SRC/hooks"
            break
        fi
        [ -f "$hfile" ] || continue
        _candidate_files+=("$hfile")
    done < <(find "$_CLAUDE_SRC/hooks" -type f -print0 2>/dev/null || printf '%s\0' //find-failed)
fi
# personas/
if [ -d "$_CLAUDE_SRC/personas" ]; then
    while IFS= read -r -d '' pdir; do
        if [ "$pdir" = "//find-failed" ]; then
            _T2_SOURCE_INCOMPLETE=true
            log "WARNING: could not list $_CLAUDE_SRC/personas"
            break
        fi
        [ -d "$pdir" ] || continue
        while IFS= read -r -d '' pfile; do
            if [ "$pfile" = "//find-failed" ]; then
                _T2_SOURCE_INCOMPLETE=true
                log "WARNING: could not list Claude persona files under $pdir"
                break
            fi
            [ -f "$pfile" ] || continue
            _candidate_files+=("$pfile")
        done < <(find "$pdir" -type f -print0 2>/dev/null || printf '%s\0' //find-failed)
    done < <(find "$_CLAUDE_SRC/personas" -mindepth 1 -maxdepth 1 -type d -print0 2>/dev/null || printf '%s\0' //find-failed)
fi
if [ ${#_candidate_files[@]} -gt 0 ]; then
    if ! $_ENCRYPT_READY; then
        log "WARNING: GENESIS_BACKUP_PASSPHRASE not set — skipping Claude Code config (refusing plaintext)"
    else
        _claude_list_ok=true
        _claude_proven=()  # copies shown this run to open with the current passphrase
        _claude_list="$(mktemp -p "$GENESIS_BIG_TMP" claude-list.XXXXXX)" || _claude_list_ok=false
        if $_claude_list_ok; then
            printf '%s\0' "${_candidate_files[@]}" >"$_claude_list" || _claude_list_ok=false
        fi
        if ! $_claude_list_ok; then
            _T2_SOURCE_INCOMPLETE=true
            log "WARNING: could not list Claude Code config files — copies left as they are"
        else
            _claude_listed=$(tr -cd '\0' <"$_claude_list" | wc -c)
            _claude_read=0
            _claude_modes_tmp="$(mktemp -p "$GENESIS_BIG_TMP" claude-modes.XXXXXX 2>/dev/null || true)"
            while IFS= read -r -d '' src; do
                _claude_read=$((_claude_read + 1))
                rel="${src#"$_CLAUDE_SRC"/}"
                dst="claude_backup/${rel}.gpg"
                if [ -n "$_claude_modes_tmp" ]; then
                    _fmode="$(stat -L -c '%a' -- "$src" 2>/dev/null || true)"
                    if [[ "$_fmode" =~ ^[0-7]{3,4}$ ]]; then
                        printf '%s\t%s\n' "$_fmode" "$rel" >>"$_claude_modes_tmp"
                    fi
                fi
                # Keep the path relative to ~/.claude, never the basename alone:
                # skills/a/SKILL.md and skills/b/SKILL.md must not collide on
                # one claude_backup/SKILL.md.gpg.
                # Verified by content, never by mtime (as §6e/§6g): a kept copy
                # made under a previous passphrase cannot match, so it falls
                # through and is re-encrypted from the source this run.
                if [ -f "$dst" ] && _identity_copy_matches "$dst" "$src"; then
                    _claude_proven+=("${rel}.gpg")
                    continue
                fi
                mkdir -p -- "$(dirname -- "$dst")"
                if encrypt_file "$src" "$dst" stamp; then
                    _claude_proven+=("${rel}.gpg")
                else
                    _T2_SOURCE_INCOMPLETE=true
                    log "WARNING: failed to encrypt Claude config $rel — this snapshot lacks its current copy"
                fi
            done <"$_claude_list"
            if [ -n "$_claude_modes_tmp" ] && [ -s "$_claude_modes_tmp" ]; then
                _modes_dst="claude_backup/modes.manifest.gpg"
                if [ -f "$_modes_dst" ] && _identity_copy_matches "$_modes_dst" "$_claude_modes_tmp"; then
                    _claude_proven+=("modes.manifest.gpg")
                elif encrypt_file "$_claude_modes_tmp" "$_modes_dst" stamp; then
                    _claude_proven+=("modes.manifest.gpg")
                else
                    _T2_SOURCE_INCOMPLETE=true
                    log "WARNING: failed to encrypt Claude config mode manifest"
                fi
            fi
            [ -n "${_claude_modes_tmp:-}" ] && rm -f -- "$_claude_modes_tmp"
            if [ "$_claude_read" -ne "$_claude_listed" ]; then
                _T2_SOURCE_INCOMPLETE=true
                log "WARNING: read $_claude_read of $_claude_listed Claude Code config names — the rest keep their last copies"
            fi
            # As other sections: a kept copy not re-made above must still open, or it is a gap.
            if [ "$_claude_read" -eq "$_claude_listed" ]; then
                # Sweep kept copies that cannot be verified with the current passphrase
                _claude_sweep_ok=true
                _claude_sweep_list="$(mktemp -p "$GENESIS_BIG_TMP" claude-sweep.XXXXXX)" || _claude_sweep_ok=false
                if $_claude_sweep_ok; then
                    while IFS= read -r -d '' c; do
                        _cn="${c#claude_backup/}"
                        _seen=false
                        for _p in "${_claude_proven[@]+"${_claude_proven[@]}"}"; do [ "$_p" = "$_cn" ] && _seen=true; done
                        $_seen && continue
                        _rc=0
                        _copy_opens "$c" || _rc=$?
                        [ "$_rc" -eq 0 ] && continue
                        if [ "$_rc" -eq 1 ] && ! $_SQL_ESCROW_DRIFT && _set_aside_unopenable "$c"; then
                            log "WARNING: claude_backup/${_cn%.gpg}: kept copy was made under another passphrase and no source re-made it this run; set aside in claude_backup/unopenable/"
                        else
                            _T2_SOURCE_INCOMPLETE=true
                            log "WARNING: claude_backup/${_cn%.gpg}: kept copy could not be verified; left in place"
                        fi
                    done < <(find claude_backup -type f -name '*.gpg' ! -path '*/unopenable/*' -print0 2>/dev/null)
                fi
                [ -n "${_claude_sweep_list:-}" ] && rm -f -- "$_claude_sweep_list"
            fi
        fi
        [ -n "${_claude_list:-}" ] && rm -f -- "$_claude_list"
        _CLAUDE_COUNT=$(find claude_backup -type f -name '*.gpg' ! -path '*/unopenable/*' 2>/dev/null | wc -l)
        log "Claude Code config: $_CLAUDE_COUNT files (encrypted)"
    fi
else
    log "WARNING: no Claude Code config candidate files found at $_CLAUDE_SRC"
fi
# No §6i/§6j here: the browser-automation profiles (~/.genesis/browser-profile,
# ~/.genesis/camoufox-profile) and the Codex home (~/.codex) are deliberately
# NOT backed up by this script. Both are large and change constantly (a Codex
# home can hold single files past GitHub's 100 MB limit, which would fail
# every git-tier push); they need their own design (off-site-only, size-
# aware), not a per-file loop in the git backup. Left out per maintainer
# scope on #5564; §6h covers the user-level Claude Code config and §8 the
# per-install credential files only.
# --- 6k. Claude Code prompt history (encrypted — history.jsonl can contain
#       pasted secret values, so it is encrypted like the other secrets) ---
# ~/.claude/history.jsonl stores the prompt/response history for the install.
# This can contain pasted secret values and is therefore encrypted alongside
# the rest of the Claude Code config.
_HISTORY_SRC="$HOME/.claude/history.jsonl"
_HISTORY_COUNT=0
if [ -f "$_HISTORY_SRC" ]; then
    if ! $_ENCRYPT_READY; then
        log "WARNING: GENESIS_BACKUP_PASSPHRASE not set — skipping prompt history (refusing plaintext)"
    else
        mkdir -p claude_history
        find claude_history -type f ! -name '*.gpg' -delete 2>/dev/null || true
        history_dst="claude_history/history.jsonl.gpg"
        # Content-verified skip (never mtime alone): a copy made under a previous
        # passphrase must be re-encrypted from the source, not kept indefinitely.
        if [ -f "$history_dst" ] && _identity_copy_matches "$history_dst" "$_HISTORY_SRC"; then
            _HISTORY_COUNT=1
            log "Prompt history: 1 file (encrypted)"
        else
            if encrypt_file "$_HISTORY_SRC" "$history_dst" stamp; then
                _HISTORY_COUNT=1
                log "Prompt history: 1 file (encrypted)"
            else
                _T2_SOURCE_INCOMPLETE=true
                log "WARNING: failed to encrypt prompt history"
            fi
        fi
    fi
else
    log "WARNING: prompt history not found at $_HISTORY_SRC"
fi
# --- 6f. Opt-in extra directories (encrypted, Tier 2 / off-site only) ---
# GENESIS_BACKUP_EXTRA_DIRS lists ':'-separated directories UNDER $HOME (a leading
# `~/` is expanded) that this install wants kept — install-local data no other
# section knows about. Each becomes ONE encrypted tar, extra/<name>.tar.gpg, so a
# nested tree survives the single-level off-site listing restore.sh reads back.
# Members are stored relative to $HOME and restore writes them back there.
# extra/ is gitignored like transcripts/: off-site only, never the git tier.
# Rebuildable caches are excluded at any depth (MEASURED, GNU tar 1.35:
# `--exclude=.venv` drops a/.venv and a/sub/.venv but keeps a/keep.venvx), plus
# GENESIS_BACKUP_EXTRA_EXCLUDES (tar patterns, wildcards allowed).
# `--exclude-vcs-ignores` is NOT used: measured on the same tar, it kept a `.venv/`
# the directory's .gitignore excluded.
# FRESH ONLY: extra/ is emptied at the start of every run and holds only what this
# run archived, so the snapshot never carries an old archive under a new date and
# nothing ever needs pruning. A listed directory that is not archived this run
# (refused, missing, unreadable, emptied by an exclude) is simply absent from this
# snapshot, counted in extra_dirs_skipped, and marks the off-site copy partial;
# older snapshots keep it until retention drops them. It never fails the backup.
_EXTRA_COUNT=0
_EXTRA_SKIPPED=0       # listed directories NOT archived this run, for any reason
_EXTRA_GPG_TMP=""     # the encrypted archive being written (absolute), for the exit handler
_EXTRA_TAR_ERR=""
_EXTRA_UPLOAD_FAILED=0
_EXTRA_UPLOADED=()     # names that reached the off-site snapshot (recorded in COMPLETE)
_EXTRA_BUILT=()        # names archived THIS run: the only ones uploaded
_EXTRA_SKIP_LABELS=()  # listed entries not archived this run (recorded in COMPLETE)
_EXTRA_PARTIAL=0       # archived, but a restore will refuse some of their members
_EXTRA_PARTIAL_LABELS=()
_EXTRA_PARTIAL_DETAIL=()
# Identity files §6e could not capture count as entries left out of this snapshot.
_EXTRA_SKIP_LABELS+=("${_IDENTITY_GAPS[@]+"${_IDENTITY_GAPS[@]}"}")
_EXTRA_SKIPPED=${#_IDENTITY_GAPS[@]}
_extra_prev=0
if mkdir -p extra 2>/dev/null; then
    _extra_prev="$(find extra -maxdepth 1 -type f -name '*.tar.gpg' 2>/dev/null | wc -l || true)"
    find extra -maxdepth 1 -type f -delete 2>/dev/null || true
    # A file cleanup could not remove is never restored: restore takes only the
    # names .extra-manifest lists, which is rewritten below on every run. It sits
    # outside extra/, so an extra/ that cannot be written cannot pin an old one.
    if find extra -maxdepth 1 -type f -print -quit 2>/dev/null | grep -q .; then
        log "WARNING: extra/ still holds files from an earlier run that could not be removed; restore ignores them (only .extra-manifest's names are restored)"
    fi
else
    log "WARNING: cannot create $BACKUP_DIR/extra; extra directories have no local copy this run"
fi
_extra_skip() {  # <reason> <entry>
    log "WARNING: extra dir skipped ($1): $2"
    _EXTRA_SKIPPED=$((_EXTRA_SKIPPED + 1))
    # Shown $HOME-relative in the COMPLETE marker, so restore can say which listed
    # directory a snapshot does not hold. Shell-quoted under the C locale, so every
    # byte becomes printable ASCII and no name ever shrinks to an empty label.
    _EXTRA_SKIP_LABELS+=("$(LC_ALL=C printf '%q' "${2#"$HOME"/}" | cut -c1-200)")
}
if [ -z "${GENESIS_BACKUP_EXTRA_DIRS:-}" ]; then
    [ "$_extra_prev" -gt 0 ] && log "NOTE: GENESIS_BACKUP_EXTRA_DIRS is unset; the previous run's $_extra_prev extra archive(s) are not carried forward (older off-site snapshots keep them until retention)"
elif [[ "$GENESIS_BACKUP_EXTRA_DIRS" == *$'\n'* ]] || [[ "${GENESIS_BACKUP_EXTRA_EXCLUDES:-}" == *$'\n'* ]]; then
    _extra_skip "the list contains a newline; entries are ':'-separated" "GENESIS_BACKUP_EXTRA_DIRS / GENESIS_BACKUP_EXTRA_EXCLUDES"
else
    # Compare RESOLVED paths: a symlinked or slash-terminated $HOME must not reject every entry.
    _home_real="$(realpath -- "$HOME")"
    _home_lex="$(realpath -s -m -- "$HOME")"
    _bdir_real="$(realpath -m -- "$BACKUP_DIR")"
    _btmp_real="$(realpath -m -- "$GENESIS_BIG_TMP")"
    _lroot_real=""
    _extra_local_root_known=true
    if [ "$(_backend_resolve)" = local ] && [ -n "${GENESIS_BACKUP_LOCAL_PATH:-}" ]; then
        if ! IFS= read -r -d '' _lroot_real < <(_t_ctl realpath -m -z -- "$GENESIS_BACKUP_LOCAL_PATH"); then
            _extra_local_root_known=false
        fi
    fi
    # Class 3 — an archive is only worth keeping if a restore can extract it. The
    # restore helper refuses a Python whose tarfile lacks the 2025 extraction-filter
    # fixes, so find that out NOW (loudly, as a partial backup), not during a disaster
    # recovery. (The restore box needs a fixed Python too; SETUP.md says so.)
    _extra_py_why=""
    if ! _extra_py_why="$(python3 "$_SCRIPT_DIR/lib/extra_restore.py" check 2>&1)"; then
        _extra_py_why="${_extra_py_why:-the restore helper could not run}"
    else
        _extra_py_why=""
    fi
    _EXTRA_DEFAULT_EXCLUDES=(.venv venv node_modules __pycache__ .pytest_cache .ruff_cache .mypy_cache .tox)
    _extra_ex_args=()
    for _x in "${_EXTRA_DEFAULT_EXCLUDES[@]}"; do _extra_ex_args+=("--exclude=$_x"); done
    IFS=':' read -r -a _extra_user_ex <<< "${GENESIS_BACKUP_EXTRA_EXCLUDES:-}"
    for _x in "${_extra_user_ex[@]+"${_extra_user_ex[@]}"}"; do
        [ -n "$_x" ] && _extra_ex_args+=("--exclude=$_x")
    done
    _extra_abs_seen=()
    _extra_listed=0
    IFS=':' read -r -a _extra_dirs <<< "$GENESIS_BACKUP_EXTRA_DIRS"
    for _d in "${_extra_dirs[@]+"${_extra_dirs[@]}"}"; do
        [ -n "$_d" ] || continue
        _extra_listed=$((_extra_listed + 1))
        if [ "$_extra_local_root_known" != true ]; then
            _extra_skip "off-site root separation could not be established" "$_d"
            continue
        fi
        # The quoted "~" patterns match the literal `~` TEXT a config value carries,
        # which is then expanded here by hand — not a tilde the shell should expand.
        # shellcheck disable=SC2088
        case "$_d" in
            "~") _d="$HOME" ;;
            "~/"*) _d="$HOME/${_d#\~/}" ;;
        esac
        case "$_d" in
            /*) ;;
            *)
                # A relative entry would resolve against this script's cwd (the backups repo).
                _extra_skip "must be an absolute path or start with ~/" "$_d"
                continue
                ;;
        esac
        _abs="$(realpath -m -- "$_d")"
        case "$_abs" in
            "$_home_real"/?*) ;;
            *)
                _extra_skip "must be a directory under \$HOME, not \$HOME itself" "$_d"
                continue
                ;;
        esac
        _rel="${_abs#"$_home_real"/}"
        # A symlinked entry (or one under a symlinked dir) would be archived under its
        # target's path, and restore would never recreate the path that was listed.
        _lex="$(realpath -s -m -- "$_d")"
        _rel_lex="${_lex#"$_home_lex"/}"
        [ "$_rel_lex" = "$_lex" ] && _rel_lex="${_lex#"$_home_real"/}"
        if [ "$_rel_lex" != "$_rel" ]; then
            _extra_skip "it is, or runs through, a symlink; list the real directory ~/$_rel" "$_d"
            continue
        fi
        _overlap=""
        for _guard in "$_bdir_real" "$_btmp_real" "$_lroot_real" "$_T2_CAPTURE_DIR"; do
            [ -n "$_guard" ] || continue
            case "$_abs/" in "$_guard"/*) _overlap="$_guard" ;; esac
            case "$_guard/" in "$_abs"/*) _overlap="$_guard" ;; esac
        done
        if [ -n "$_overlap" ]; then
            # Archiving the backups repo, the backup temp dir or a local off-site root
            # (or anything containing one) would archive the backup's own output.
            _extra_skip "same as, inside, or containing the backup's own output $_overlap" "$_d"
            continue
        fi
        if _core_hit="$(backup_core_overlap "$_abs")"; then
            # The user config directory itself is covered whole by §6g (an install may
            # still list it from before §6g existed): covered, so not a skip or a gap.
            _cfg_real="$(realpath -m -- "$HOME/.genesis/config")"
            if [[ "$_abs/" == "$_cfg_real"/* ]] \
                && [ ! -L "$HOME/.genesis/config" ] && [ -d "$HOME/.genesis/config" ]; then
                if [ ! -d "$_abs" ]; then
                    _extra_skip "does not exist (inside the user config directory)" "$_d"
                elif ! $_ENCRYPT_READY; then
                    _extra_skip "the user config directory is backed up by §6g, which needs the backup passphrase" "$_d"
                else
                    log "NOTE: extra dir $_d is the user config directory or inside it, which §6g backs up — not archived again"
                fi
                continue
            fi
            # restore.sh puts an extra directory back as a unit, which would swap this
            # core path out of the way; the core backup already covers it.
            _extra_skip "overlaps $_core_hit, which the core backup restores" "$_d"
            continue
        else
            _core_rc=$?
            if [ "$_core_rc" -ne 1 ]; then
                _extra_skip "core path separation could not be established" "$_d"
                continue
            fi
        fi
        _dup=""
        for _prev in "${_extra_abs_seen[@]+"${_extra_abs_seen[@]}"}"; do
            case "$_abs/" in "$_prev"/*) _dup="$_prev" ;; esac
            case "$_prev/" in "$_abs"/*) _dup="$_prev" ;; esac
        done
        if [ -n "$_dup" ]; then
            _extra_skip "same as, inside, or containing another listed entry ~/${_dup#"$_home_real"/}" "$_d"
            continue
        fi
        if [ ! -d "$_abs" ]; then
            _extra_skip "missing; not in this snapshot" "$_d"
            continue
        fi
        # Recorded only for directories that exist, so a missing nested entry can
        # never get its existing parent refused.
        _extra_abs_seen+=("$_abs")
        _ex_hit=""
        IFS='/' read -r -a _rel_parts <<< "$_rel"
        for _part in "${_rel_parts[@]}"; do
            for _x in "${_extra_ex_args[@]}"; do [ "--exclude=$_part" = "$_x" ] && _ex_hit="$_part"; done
        done
        if [ -n "$_ex_hit" ]; then
            _extra_skip "its path contains the excluded name '$_ex_hit'; the archive would be empty" "$_d"
            continue
        fi
        if ! $_ENCRYPT_READY; then
            _extra_skip "GENESIS_BACKUP_PASSPHRASE not set — refusing plaintext" "$_d"
            continue
        fi
        if [ -n "$_extra_py_why" ]; then
            _extra_skip "a restore could not extract it: $_extra_py_why" "$_d"
            continue
        fi
        _name="$(printf '%s' "$_rel" | tr -c 'A-Za-z0-9._-' '_' | cut -c1-80)-$(printf '%s' "$_rel" | sha1sum | cut -c1-8).tar.gpg"
        # Temp creation can fail (a full or inode-exhausted temp filesystem): skip this
        # directory, never abort the whole backup over an optional payload.
        if ! _tar_err="$(mktemp -p "$GENESIS_BIG_TMP" extra.XXXXXX.err 2>/dev/null)"; then
            _extra_skip "cannot create a temp file in $GENESIS_BIG_TMP" "$_d"
            continue
        fi
        _EXTRA_TAR_ERR="$_tar_err"
        _gpg_tmp="extra/.${_name}.partial.$$"
        _EXTRA_GPG_TMP="$PWD/$_gpg_tmp"
        # A Python virtualenv under the directory, whatever it is named (the default
        # excludes catch only `.venv` and `venv`): any directory holding pyvenv.cfg.
        # Its interpreter links in bin/ are absolute, so a restore refuses them and the
        # whole directory is reported partial (#4304). Exactly those links are
        # excluded, each by its own path: every regular file and relative link in
        # bin/, the rest of the venv, and any project files beside it in an in-place
        # venv are archived as before. Found below the root only, so a root that is
        # itself a venv keeps its links, and not inside a directory the default
        # excludes already drop. Each exclude is anchored and has tar's wildcard
        # characters escaped, so it matches that one member and nothing else.
        _venv_ex=()
        _venv_prune=()
        for _x in "${_EXTRA_DEFAULT_EXCLUDES[@]}"; do _venv_prune+=(-name "$_x" -o); done
        # One -mindepth only: find applies the last one globally, which would stop the
        # prune at depth 1 (measured). The root's own pyvenv.cfg is skipped below.
        while IFS= read -r -d '' _venv; do
            [ "$_venv" = "$_abs" ] && continue
            while IFS= read -r -d '' _link; do
                # $(...) below would drop a trailing newline and exclude a sibling
                # instead: leave such a link in, where restore reports it partial.
                case "$_link" in *$'\n') continue ;; esac
                _link_rel="${_link#"$_home_real"/}"
                _venv_ex+=("--exclude=$(printf '%s' "$_link_rel" | sed 's/[][\\*?]/\\&/g')")
                log "Excluded a Python virtualenv's absolute link from ~/$_rel: ~/$_link_rel"
            done < <(find "$_venv/bin" -maxdepth 1 -type l -lname '/*' -print0 2>/dev/null)
        done < <(find "$_abs" -mindepth 1 -type d \( "${_venv_prune[@]}" -false \) -prune \
            -o -type f -name pyvenv.cfg -printf '%h\0' 2>/dev/null)
        # The archive streams straight into encryption, and the check below reads it
        # back by decrypting what was encrypted: no plaintext copy of the directory
        # is ever written. The plaintext tar this replaced doubled the stage's disk
        # writes (several GB per run for a large directory), and on a busy disk
        # that burst stalled the whole filesystem.
        # --hard-dereference: a hard link is stored as file content, so restore never
        # meets a hard-link member. Symlinks are kept as links; restore accepts the
        # ones that stay inside the restored directory.
        if tar -C "$_home_real" --hard-dereference "${_extra_ex_args[@]}" \
            --anchored "${_venv_ex[@]+"${_venv_ex[@]}"}" --no-anchored \
            -cf - -- "$_rel" 2>"$_tar_err" | encrypt_stream "$_gpg_tmp"; then
            _xst=("${PIPESTATUS[@]}")
        else
            _xst=("${PIPESTATUS[@]}")
        fi
        _tar_rc="${_xst[0]}" _enc_rc="${_xst[1]}"
        # GNU tar exit 1 = some files changed while being read: the archive is written,
        # but a file that was changing may be torn. 2+ = fatal; 128+ is a signal,
        # usually SIGPIPE after encryption stopped reading.
        _tar_head="$(head -3 "$_tar_err" | tr '\n' ' ')"
        rm -f "$_tar_err"
        _EXTRA_TAR_ERR=""
        if [ "$_tar_rc" -ge 2 ] && [ "$_tar_rc" -lt 128 ]; then
            rm -f "$_gpg_tmp"
            _EXTRA_GPG_TMP=""
            _extra_skip "tar failed rc=$_tar_rc: $_tar_head" "$_d"
            continue
        fi
        if [ "$_enc_rc" -eq 0 ] && [ "$_tar_rc" -ge 2 ]; then
            rm -f "$_gpg_tmp"
            _EXTRA_GPG_TMP=""
            _extra_skip "tar was stopped by signal $((_tar_rc - 128))" "$_d"
            continue
        fi
        if [ "$_enc_rc" -ne 0 ]; then
            rm -f "$_gpg_tmp"
            _EXTRA_GPG_TMP=""
            _extra_skip "encryption failed (encrypt exit $_enc_rc, tar exit $_tar_rc)" "$_d"
            continue
        fi
        [ "$_tar_rc" -eq 1 ] && log "NOTE: ~/$_rel changed while archiving; a file that was changing may be torn: $_tar_head"
        # tar treats excludes as wildcards, so a pattern can match the directory itself
        # and yield an archive without it, with rc 0. Check with the reader and the
        # member filter restore uses (never by parsing `tar -t`, which escapes
        # backslashes and, under a C locale, non-ASCII names), so backup keeps exactly
        # what restore will accept. The archive checked is the encrypted one that
        # ships, decrypted into the checker as the SQL round-trip does it; the
        # decrypted bytes count only once the decrypt tool exits 0 (GPG has then
        # authenticated the whole message). Its stderr is fixed text naming the
        # cause (authentication failed, or the checker closed the pipe), so it is
        # kept with the checker's.
        _tar_root="" _tar_root_why="" _tar_summary="" _tar_verify_rc=0 _dec_rc=""
        if _tar_root_err="$(mktemp -p "$GENESIS_BIG_TMP" extra.XXXXXX.err 2>/dev/null)"; then
            _EXTRA_TAR_ERR="$_tar_root_err"
            _tar_root="$( {
                {
                    printf '%s' "$_BACKUP_PASSPHRASE" | python3 \
                        "$_SCRIPT_DIR/../src/genesis/guardian/cred_integrity.py" decrypt-backup-stream "$_gpg_tmp"
                    exit "${PIPESTATUS[1]}"
                } | python3 "$_SCRIPT_DIR/lib/extra_restore.py" verify-stream "$GENESIS_BIG_TMP"
                _vst="${PIPESTATUS[0]} ${PIPESTATUS[1]}"  # before any other command resets it
                echo "VERIFY-STATUS $_vst" >&2
            } 2>"$_tar_root_err" )" || true
            _vst="$(sed -n 's/^VERIFY-STATUS //p' "$_tar_root_err" | tail -n 1)" || _vst=""
            _dec_rc="${_vst%% *}"
            _tar_verify_rc="${_vst##* }"
            case "$_dec_rc$_tar_verify_rc" in '' | *[!0-9]*) _dec_rc="?" _tar_verify_rc=5 ;; esac
            # verify's last line counts the refusals by class (exit 4 only): kept for
            # the status file, and left out of the WARNING, which stays prose.
            _tar_summary="$(grep -m1 '^REFUSED-SUMMARY ' "$_tar_root_err" | cut -d' ' -f2-)" || _tar_summary=""
            _tar_root_why="$(grep -v -e '^REFUSED-SUMMARY ' -e '^VERIFY-STATUS ' "$_tar_root_err")" || true
            rm -f "$_tar_root_err"
            _EXTRA_TAR_ERR=""
        else
            _tar_verify_rc=5
            _tar_root_why="cannot create a temp file in $GENESIS_BIG_TMP"
        fi
        # A check that failed by itself (exit 5) closes the pipe, which makes the
        # decrypt fail too: the check's branch below reports that case. Only a check
        # that read the whole archive (0 or 4) pins a failure on the archive itself.
        if [ -n "$_dec_rc" ] && [ "$_dec_rc" != 0 ] \
            && { [ "$_tar_verify_rc" = 0 ] || [ "$_tar_verify_rc" = 4 ]; }; then
            rm -f "$_gpg_tmp"
            _EXTRA_GPG_TMP=""
            _extra_skip "the encrypted archive did not read back (decrypt exit $_dec_rc, check exit $_tar_verify_rc)" "$_d"
            continue
        fi
        _tar_partial=false
        if [ "$_tar_verify_rc" -eq 4 ] && [ "$_tar_root" = "$_rel" ]; then
            # Kept: everything else in the directory still restores. Recorded as
            # partial, so the off-site copy is not reported complete and the alert fires.
            _tar_partial=true
        elif [ "$_tar_verify_rc" -eq 0 ] && [ -n "$_tar_root" ] && [ "$_tar_root" != "$_rel" ]; then
            rm -f "$_gpg_tmp"
            _EXTRA_GPG_TMP=""
            _extra_skip "the archive holds ${_tar_root} instead; does an exclude pattern match the directory itself?" "$_d"
            continue
        elif [ "$_tar_verify_rc" -ne 0 ] || [ "$_tar_root" != "$_rel" ]; then
            rm -f "$_gpg_tmp"
            _EXTRA_GPG_TMP=""
            _extra_skip "restore could not use the archive (rc=$_tar_verify_rc: ${_tar_root_why:-no directory member}); does an exclude pattern match the directory itself?" "$_d"
            continue
        fi
        if mv -f -T "$_gpg_tmp" "extra/$_name"; then
            _EXTRA_COUNT=$((_EXTRA_COUNT + 1))
            _EXTRA_BUILT+=("$_name")
            if $_tar_partial; then
                log "WARNING: extra dir archived without members a restore would refuse (exclude them with GENESIS_BACKUP_EXTRA_EXCLUDES): $_d: $_tar_root_why"
                _EXTRA_PARTIAL=$((_EXTRA_PARTIAL + 1))
                _EXTRA_PARTIAL_LABELS+=("$(LC_ALL=C printf '%q' "$_rel" | cut -c1-200)")
                _EXTRA_PARTIAL_DETAIL+=("${_EXTRA_PARTIAL_LABELS[-1]}"$'\t'"$_tar_summary")
            elif [ "$_abs" = "$_T2_CONFIG_TARGET" ] && [ "$_tar_rc" -eq 0 ]; then
                # Only this run's authenticated, restorable archive covers §6g.
                _T2_CONFIG_ARCHIVE="$_name"
            fi
        else
            rm -f "$_gpg_tmp"
            _extra_skip "could not move the encrypted archive into place" "$_d"
        fi
        _EXTRA_GPG_TMP=""
    done
    if [ "$_extra_listed" -eq 0 ]; then
        _extra_skip "the list has no entries" "GENESIS_BACKUP_EXTRA_DIRS=$GENESIS_BACKUP_EXTRA_DIRS"
    fi
    log "Extra dirs: $_EXTRA_COUNT archived ($_EXTRA_PARTIAL partial), $_EXTRA_SKIPPED skipped"
fi
if [ -n "$_T2_CONFIG_TARGET" ] && [ -z "$_T2_CONFIG_ARCHIVE" ]; then
    log "WARNING: verified snapshot needs a complete archive of the linked config directory"
    _T2_SOURCE_INCOMPLETE=true
fi
# Local manifest (same format as the off-site COMPLETE marker), written on EVERY run,
# the setting unset included: a restore without an off-site pull restores only the
# names it lists and reports what it says was skipped. Outside extra/ (gitignored
# below), written to a temp name and renamed, so a reader never sees half of it; on
# failure none is left behind, and a restore then restores no local extra archive
# rather than a stale one.
if {
    printf 'genesis-snapshot 1\n'
    for _n in "${_EXTRA_BUILT[@]+"${_EXTRA_BUILT[@]}"}"; do printf 'extra %s\n' "$_n"; done
    for _n in "${_EXTRA_SKIP_LABELS[@]+"${_EXTRA_SKIP_LABELS[@]}"}"; do printf 'skipped %s\n' "$_n"; done
    for _n in "${_EXTRA_PARTIAL_LABELS[@]+"${_EXTRA_PARTIAL_LABELS[@]}"}"; do printf 'partial %s\n' "$_n"; done
} 2>/dev/null > .extra-manifest.tmp && mv -f .extra-manifest.tmp .extra-manifest 2>/dev/null; then
    :
else
    rm -f .extra-manifest.tmp .extra-manifest 2>/dev/null || true
    log "WARNING: could not write .extra-manifest; a restore from this checkout will not restore its extra archives (the off-site snapshot is unaffected)"
fi

# --- 6d. Hook audit stores (Tier 1) ---
# The merge gate's override records: which merges bypassed which gate, and on what
# stated grounds. One small file per flush, own-user-only, and SELF-CONTAINED —
# every field (sigil, waived gate, PR, repo, head sha) means the same thing on a
# restored install, so the trail survives a rebuild intact. Plain copy, like the
# infrastructure profile above: the backups repo is private, and the writer
# refuses to persist command text, so these rows carry no credential material.
#
# The git-discard store is DELIBERATELY not here, and that is the whole reason this
# block names one store instead of globbing ~/.genesis. Its recovery payload is a
# `git stash create` sha that exists ONLY in the local repo's object store: such
# objects are never pushed, git prunes unreachable ones (default two weeks), and
# this script captures no object store at all. Restoring it onto a rebuilt
# container yields a list of pointers to nothing — a trail that LOOKS recoverable
# while every recovery attempt fails, which is worse than an absent one. At a live
# install, of 76 recorded shas one was already unresolvable in the repo that wrote
# it. Making it genuinely restorable means backing up the objects, not the records.
# ASK the writer where the store is; do not assume the default. An install that
# sets GENESIS_MERGE_OVERRIDE_DIR to a supported absolute path had its audit trail
# silently excluded here and restored to the wrong place — the trail lost on
# exactly the rebuild it exists for (Codex P2, PR #1609). One resolver, five
# consumers: see audit_jsonl.resolve_store_dir.
_OVERRIDE_STORE="$(python3 "$_SCRIPT_DIR/hooks/audit_jsonl.py" --store-dir GENESIS_MERGE_OVERRIDE_DIR 2>/dev/null \
    || printf '%s' "$HOME/.genesis/merge_overrides")"
if [ -d "$_OVERRIDE_STORE" ]; then
    log "Backing up hook audit stores..."
    mkdir -p audit/merge_overrides
    _AUDIT_COUNT=0
    _AUDIT_LIVE=""
    # LIST FIRST, and keep the listing's exit status. `find … 2>/dev/null` inside a
    # process substitution throws both away, so a store that cannot be listed — a
    # mode change on the directory, an I/O error — yielded an EMPTY `_AUDIT_LIVE`,
    # indistinguishable from a store with no records. The mirror loop below then
    # read every mirrored record as "gone from the live store" and deleted the lot:
    # the last known-good copies, destroyed by the very loop whose comment says that
    # must not happen (CodeRabbit Major, PR #1609).
    #
    # This is the SAME generator as the per-file bug above — deriving state from
    # whether work succeeded — one level up, at the listing instead of the copy.
    # Enumerated the other four `find`s in this store's paths while fixing it; each
    # of them fails toward doing LESS (no delete, no sweep, no restore, and
    # `_backup_has_payload` returning 1 aborts), so this was the only destructive one.
    _AUDIT_LIST="$(mktemp -p "$GENESIS_BIG_TMP")"
    _AUDIT_LISTED=true
    find "$_OVERRIDE_STORE" -maxdepth 1 -type f -name '*.jsonl' -print0 \
        > "$_AUDIT_LIST" 2>/dev/null || _AUDIT_LISTED=false
    while IFS= read -r -d '' _f; do
        _base="$(basename "$_f")"
        # The deletion set below is derived from THIS list — every name the live
        # store holds — never from which copies happened to succeed. Deriving it
        # from copy success meant a failed copy (a full backup filesystem is the
        # realistic one) marked the record absent, so the mirror loop then deleted
        # the last known-good copy of a record the local pruner may drop next
        # (Codex P2, PR #1609). Copy failure must cost at most a stale mirror
        # entry, never the entry.
        _AUDIT_LIVE="$_AUDIT_LIVE$_base"$'\n'
        # Stage and rename. A bare `cp` onto an existing destination TRUNCATES it
        # before it can fail, so a mid-copy failure destroys the previous good
        # mirror in place. rename(2) is atomic within the directory, so the
        # destination is either the old copy or the new one — never a partial.
        _tmp="audit/merge_overrides/.$_base.partial.$$"
        # cp's own stderr is CAPTURED, not discarded: it carries the only statement
        # of WHY (ENOSPC vs EACCES look identical without it), and the warning below
        # otherwise names the mitigation and never the cause.
        _AUDIT_ERR=""
        if _AUDIT_ERR="$(cp "$_f" "$_tmp" 2>&1)" \
            && _AUDIT_ERR="$(mv -f "$_tmp" "audit/merge_overrides/$_base" 2>&1)"; then
            _AUDIT_COUNT=$(( _AUDIT_COUNT + 1 ))
        else
            rm -f "$_tmp" 2>/dev/null || true
            log "WARNING: failed to copy $_base (${_AUDIT_ERR:-no error text}) — previous mirror copy, if any, left intact"
        fi
    done < "$_AUDIT_LIST"
    rm -f "$_AUDIT_LIST" 2>/dev/null || true
    # MIRROR the store, do not merely add to it. A copy-only loop left every
    # record the daily pruner had deleted in the backup forever: the mirror grows
    # past the 5 MB bound the store advertises, and a disaster restore
    # REINTRODUCES every record retention removed (Codex P2, PR #1609). Deleting
    # only names the live store no longer has keeps the backup a snapshot of the
    # store rather than its union over time.
    # ONLY when the live store was actually listed. Without that guard this loop
    # cannot tell "no records" from "could not look", and the two call for opposite
    # actions: delete everything, or touch nothing.
    _AUDIT_DROPPED=0
    if ! $_AUDIT_LISTED; then
        log "WARNING: could not list $_OVERRIDE_STORE — mirror prune SKIPPED (existing backup copies kept)"
    else
        # Reconcile the two name sets in ONE pass. This used to run a fresh `grep`
        # for every mirrored file, each rescanning the whole live-name string —
        # quadratic in a store that is one file per flush, and the advertised 5 MB
        # bound still holds tens of thousands of these small records. The cost
        # arrived precisely at the boundary the store is supposed to support, and
        # it delays the scheduled backup there (Codex P2, PR #1609).
        declare -A _AUDIT_LIVE_SET=()
        while IFS= read -r _ln; do
            [ -n "$_ln" ] && _AUDIT_LIVE_SET["$_ln"]=1
        done <<< "$_AUDIT_LIVE"
        while IFS= read -r -d '' _b; do
            _bbase="$(basename "$_b")"
            if [ -z "${_AUDIT_LIVE_SET[$_bbase]:-}" ]; then
                rm -f "$_b" && _AUDIT_DROPPED=$(( _AUDIT_DROPPED + 1 ))
            fi
        done < <(find audit/merge_overrides -maxdepth 1 -type f -name '*.jsonl' -print0 2>/dev/null)
        unset _AUDIT_LIVE_SET
    fi
    # Sweep any staging scrap a KILLED EARLIER run left behind, so the mirror cannot
    # grow a second, invisible store beside itself. Dot-prefixed, so the `*.jsonl`
    # loop above never sees one and never mistakes one for a record.
    #
    # Scoped the way the write is scoped, plus an age floor. A manual run overlapping
    # the 6h timer would otherwise delete the OTHER run's staged copy between its
    # `cp` and its `mv`, turning a good copy into a spurious warning. Ours are
    # already removed on the failure path above, so excluding `$$` costs nothing.
    find audit/merge_overrides -maxdepth 1 -type f -name '.*.partial.*' \
        ! -name "*.partial.$$" -mmin +60 -delete 2>/dev/null || true
    log "Hook audit stores: $_AUDIT_COUNT file(s), $_AUDIT_DROPPED pruned from mirror"
fi

# --- 7. Secrets (encrypted with GPG symmetric) ---
log "Backing up secrets (encrypted)..."
mkdir -p secrets
if [ -f "$SECRETS_FILE" ]; then
    if $_ENCRYPT_READY; then
        if encrypt_file "$SECRETS_FILE" secrets/secrets.env.gpg; then
            _SECRETS_OK=true
            log "Secrets: encrypted with GPG"
        else
            _T2_SOURCE_INCOMPLETE=true
            log "WARNING: secrets encryption failed"
        fi
    else
        log "WARNING: GENESIS_BACKUP_PASSPHRASE not set, skipping secrets backup"
    fi
else
    log "WARNING: secrets file not found at $SECRETS_FILE"
fi

# --- 8. Critical credential & wiring files (encrypted, Tier 1) ---
# Small, high-value files whose loss means "reprovision from scratch" instead of
# "restore": SSH keys (incl. the guardian control-plane key), the gh + Claude
# Code credentials, and the host/network wiring config. Each is GPG-encrypted;
# missing files are skipped (non-fatal). Refuses plaintext without a passphrase.
log "Backing up critical credential & wiring files (encrypted)..."
mkdir -p creds
_CREDS_COUNT=0
declare -A _T2_CURRENT_CREDS=()
if $_ENCRYPT_READY; then
    # Whole ~/.ssh (keys, config, known_hosts) — regular files only.
    if _backup_source_directory "$HOME/.ssh"; then
        mkdir -p creds/ssh
        while IFS= read -r -d '' _f; do
            if [ "$_f" = "//find-failed" ]; then _T2_SOURCE_INCOMPLETE=true; break; fi
            _base="${_f##*/}"
            if encrypt_file "$_f" "creds/ssh/${_base}.gpg"; then
                _T2_CURRENT_CREDS["ssh/${_base}.gpg"]=1
                _CREDS_COUNT=$(( _CREDS_COUNT + 1 ))
            else
                _T2_SOURCE_INCOMPLETE=true
                log "WARNING: failed to encrypt ssh/${_base}"
            fi
        done < <(_backup_find_checked "$HOME/.ssh" -maxdepth 1 -type f)
    fi
    # Named single files → creds/<flatname>.gpg. Sources are the writers' own
    # paths: store_cc_token.sh, dashboard/auth.py and setup-vnc.sh all use
    # ~/.genesis/…; internal_api_token is genesis_home()/internal_api_token
    # (env.py), resolved as $_GENESIS_HOME by _backup_core_home — never the
    # raw $GENESIS_HOME, which is unset on a default install (set -u abort).
    # Resolve the current Genesis state root after secrets.env has loaded so
    # GENESIS_HOME overrides from secrets.env are honored for both keys.
    _CREDS_GENESIS_HOME="$(realpath -s -m -- "$(_backup_core_home)")"
    for _spec in \
        "$HOME/.config/gh/hosts.yml:gh_hosts.yml" \
        "$HOME/.claude/.credentials.json:claude_credentials.json" \
        "$HOME/.claude.json:claude.json" \
        "$HOME/.claude/settings.json:claude_settings.json" \
        "$HOME/.genesis/guardian_remote.yaml:guardian_remote.yaml" \
        "$HOME/.genesis/config/genesis.yaml:genesis.yaml" \
        "$HOME/.genesis/release-fingerprints.txt:release-fingerprints.txt" \
        "$_CREDS_GENESIS_HOME/boundary_key:boundary_key" \
        "$HOME/.genesis/cc_oauth_token.env:cc_oauth_token.env" \
        "$HOME/.genesis/flask_secret_key:flask_secret_key" \
        "$_CREDS_GENESIS_HOME/internal_api_token:internal_api_token" \
        "$HOME/.genesis/vnc_passwd:vnc_passwd"; do
        _srcf="${_spec%%:*}"; _dstn="${_spec##*:}"
        _source_status=0
        _backup_source_available "$_srcf" named || _source_status=$?
        if [ "$_source_status" -ne 0 ]; then
            if [ "$_source_status" -eq 3 ] && [ -f "creds/${_dstn}.gpg" ]; then
                _T2_OMITTED_CREDS+=("${_dstn}.gpg")
                log "WARNING: omitting retained ${_dstn} from verified date, source missing or nonregular"
            fi
            continue
        fi
        if encrypt_file "$_srcf" "creds/${_dstn}.gpg"; then
            _T2_CURRENT_CREDS["${_dstn}.gpg"]=1
            _CREDS_COUNT=$(( _CREDS_COUNT + 1 ))
        else
            _T2_SOURCE_INCOMPLETE=true
            log "WARNING: failed to encrypt ${_dstn}"
        fi
    done
    log "Creds: $_CREDS_COUNT files (encrypted)"
    # The card vault → creds/payment_vault.tar.gpg (scripts/lib/payment_vault_backup.sh).
    # A failure or a vanished vault fails the run like a Qdrant gap: the rest of
    # the backup still lands, and update.sh continues degraded on non_db.
    # What the archive holds is recorded by the step itself: the copies
    # `vault migrate` kept are deleted after the push only for THAT set.
    _PV_RECORD="$GENESIS_BIG_TMP/.payment_vault_record.$$"
    rm -f -- "$_PV_RECORD" 2>/dev/null || true
    _PV_OUT="$(PAYMENT_VAULT_RECORD="$_PV_RECORD" backup_payment_vault \
        "$_GENESIS_HOME/payment_vault" creds "$GENESIS_BIG_TMP")" \
        || _PV_OUT="failed the vault step aborted"
    if [ -f "$_PV_RECORD" ] && [ ! -L "$_PV_RECORD" ]; then
        _PV_ARCHIVED="$(head -n 1 "$_PV_RECORD" 2>/dev/null)" || _PV_ARCHIVED=""
    fi
    rm -f -- "$_PV_RECORD" 2>/dev/null || true
    read -r _PV_STATUS _PV_WHY <<< "$_PV_OUT"
    case "$_PV_STATUS" in
        ok | absent | missing | failed) ;;
        *) _PV_STATUS="failed"; _PV_WHY="the vault step returned no known state" ;;
    esac
    if [ "$_PV_STATUS" = ok ]; then
        log "Payment vault: 1 archive (encrypted)"
    elif [ "$_PV_STATUS" = absent ]; then
        log "Payment vault: none"
    else
        _FAILURE_REASON="${_FAILURE_REASON:+$_FAILURE_REASON; }payment vault backup $_PV_STATUS: ${_PV_WHY:-no reason given} (any earlier backed-up set is kept)"
        if [ "$_FAILURE_CLASS" = "none" ]; then
            _FAILURE_CLASS="non_db"
            _FAILURE_STAGE="payment_vault"
        fi
        log "WARNING: payment vault backup $_PV_STATUS: ${_PV_WHY:-no reason given}"
    fi
else
    log "WARNING: GENESIS_BACKUP_PASSPHRASE not set — skipping creds backup (refusing plaintext)"
fi

_backup_publish_tier1() {
    # --- Ensure .gitignore excludes Tier 2 files ---
    # Tier 1 (git): memory/, identity/, user_config/, config_overrides/, secrets/, infrastructure/, audit/
    # Tier 2 (off-site): data/, transcripts/, extra/
    if ! grep -q '^data/$' .gitignore 2>/dev/null; then
        cat >> .gitignore << 'GITIGNORE'
# Tier 2 files — backed up off-site, not GitHub
data/
transcripts/
GITIGNORE
        log "Added Tier 2 exclusions to .gitignore"
    fi
    # extra/ (§6f) joined Tier 2 after the block above shipped: an existing install
    # already has that block, so it would never receive this line from it.
    if ! grep -qx 'extra/' .gitignore 2>/dev/null; then
        # Keep the appended line on its own even if the file lacks a final newline.
        if [ -s .gitignore ] && [ -n "$(tail -c1 .gitignore)" ]; then printf '\n' >> .gitignore; fi
        printf 'extra/\n' >> .gitignore
        log "Added extra/ to the Tier 2 .gitignore exclusions"
    fi
    if ! grep -qx 'claude_history/' .gitignore 2>/dev/null; then
        if [ -s .gitignore ] && [ -n "$(tail -c1 .gitignore)" ]; then printf '\n' >> .gitignore; fi
        printf 'claude_history/\n' >> .gitignore
        log "Added claude_history/ to the Tier 2 .gitignore exclusions"
    fi
    if ! grep -qx '.extra-manifest' .gitignore 2>/dev/null; then
        if [ -s .gitignore ] && [ -n "$(tail -c1 .gitignore)" ]; then printf '\n' >> .gitignore; fi
        printf '.extra-manifest\n.extra-manifest.tmp\n' >> .gitignore
        log "Added .extra-manifest to the .gitignore exclusions"
    fi
    # The card vault's staging names (§8): a run killed between copy and rename must
    # never commit a half-written set.
    if ! grep -qx 'creds/\*\*/\.\*\.tmp' .gitignore 2>/dev/null; then
        if [ -s .gitignore ] && [ -n "$(tail -c1 .gitignore)" ]; then printf '\n' >> .gitignore; fi
        printf 'creds/**/.*.tmp\n' >> .gitignore
        log "Added the credential staging names to the .gitignore exclusions"
    fi
    # encrypt_file's partials (.genesis-partial.<pid>.XXXXXX) and the SQL dump's
    # staged artifact (data/.genesis.sql.gpg.partial.<pid>): a run killed
    # mid-encrypt leaves one. Never commit one, and sweep those whose writer is
    # gone (#4391). The backup-restore lock admits one run per GENESIS_HOME; the
    # sweep also leaves a partial whose pid is alive, but the plaintext purges in
    # §4, §5 and §6f do not. Two runs sharing this repo under different GENESIS_HOME
    # values are not supported: one can remove the other's partial, which costs the
    # victim a WARNING and keeps its previous copy (`touch -c` and `mv -T` then fail).
    # The .gitignore lines ignore such FILES only: the second re-includes a directory
    # of that name, whose contents git could otherwise never commit, and the third an
    # encrypted copy (a partial's name never ends in .gpg).
    if ! grep -qxF '.genesis-partial.*' .gitignore 2>/dev/null; then
        if [ -s .gitignore ] && [ -n "$(tail -c1 .gitignore)" ]; then printf '\n' >> .gitignore; fi
        printf '.genesis-partial.*\n!.genesis-partial.*/\n!.genesis-partial.*.gpg\n' >> .gitignore
        log "Added the encryption partials to the .gitignore exclusions"
    fi
    while IFS= read -r -d '' _partial; do
        _pbase="${_partial##*/}"
        case "$_pbase" in
            .genesis-partial.*) _ppid="${_pbase#.genesis-partial.}"; _ppid="${_ppid%%.*}" ;;
            *) _ppid="${_pbase##*.partial.}" ;;
        esac
        case "$_ppid" in ''|*[!0-9]*) continue ;; esac
        [ "$_ppid" = "$$" ] && continue
        kill -0 "$_ppid" 2>/dev/null && continue
        rm -f -- "$_partial" && log "Removed an encryption partial left by an interrupted run: $_partial"
    done < <(find transcripts memory eval identity user_config claude_backup claude_history data secrets creds -type f \( -name '.genesis-partial.*' \
        ! -name '*.gpg' -o -path 'data/.genesis.sql.gpg.partial.*' \) -print0 2>/dev/null)

    # --- Commit and push (Tier 1 only) ---
    log "Committing backup..."
    if [ "$_T2_POOL_MODE" = verified ] || [ -n "$_T2_CAPTURE_DIR" ]; then
        if ! _backup_tier1_index_safe || ! _backup_tier1_stage || ! _backup_tier1_index_safe; then
            _FAILURE_REASON="${_FAILURE_REASON:+$_FAILURE_REASON; }Tier 1 index or history cannot be verified"
            if [ "$_FAILURE_CLASS" = none ]; then
                _FAILURE_CLASS=non_db
                _FAILURE_STAGE=git_index
            fi
            log "ERROR: withheld Tier 1 publication to protect off-site-only data"
            return 0
        fi
    else
        git add -A
    fi
    if git diff --cached --quiet; then
        log "No changes since last backup"
        # Remote is in sync only if HEAD is not ahead of upstream — a PRIOR run's push
        # may have failed, leaving unpushed commits despite a clean worktree today.
        # Push them now rather than waiting for a run that has changes of its own.
        _PENDING_PUSH="$(backup_unpushed_count)"
        if [ "$_PENDING_PUSH" = 0 ]; then
            _TIER1_PUSHED=true
        elif [ -n "$_PENDING_PUSH" ]; then
            log "Pushing ${_PENDING_PUSH} backup commit(s) an earlier run could not push"
            if backup_push_with_retry log; then
                _TIER1_PUSHED=true
                log "Earlier backup commit(s) pushed"
            else
                _FAILURE_REASON="${_FAILURE_REASON:+$_FAILURE_REASON; }git push failed — earlier backup commit(s) exist locally only (not replicated to remote)"
                if [ "$_FAILURE_CLASS" = "none" ]; then
                    _FAILURE_CLASS="non_db"
                    _FAILURE_STAGE="git_push"
                fi
                log "ERROR: git push failed — earlier backup commit(s) exist locally only (not replicated to remote)"
            fi
        fi
    else
        # Explicit error handling — set -e is suppressed by ||.
        # Without this, a corrupt git repo silently kills the script
        # (as happened 2026-05-08 through 2026-05-25: 17 days unnoticed).
        if git commit -m "backup: $(date -Iseconds)" --quiet 2>&1; then
            if ! backup_push_with_retry log; then
                # Append, never overwrite — an earlier SF3/SF4 failure reason must
                # survive into the status file alongside the push failure.
                _FAILURE_REASON="${_FAILURE_REASON:+$_FAILURE_REASON; }git push failed — backup exists locally only (not replicated to remote)"
                if [ "$_FAILURE_CLASS" = "none" ]; then
                    _FAILURE_CLASS="non_db"
                    _FAILURE_STAGE="git_push"
                fi
                log "ERROR: git push failed — backup exists locally only (not replicated to remote)"
            else
                _TIER1_PUSHED=true
                log "Backup committed and pushed"
            fi
        else
            _FAILURE_REASON="${_FAILURE_REASON:+$_FAILURE_REASON; }git commit failed (corrupt repo or index error)"
            if [ "$_FAILURE_CLASS" = "none" ]; then
                _FAILURE_CLASS="non_db"
                _FAILURE_STAGE="git_commit"
            fi
            log "ERROR: git commit failed — repository may need re-clone from remote"
        fi
    fi
}

if [ "$_T2_POOL_MODE" = verified ]; then _backup_publish_tier1; fi

# --- Tier 2: upload large files to the off-site backend (pluggable) ---
# Destination is selectable (none/local/smb) via GENESIS_BACKUP_TIER2_BACKEND —
# the public repo prescribes no provider. The dated snapshot tree
# (Genesis/<host>/<UTC-stamp>/{data,qdrant,transcripts}/ + COMPLETE marker) is
# written through the backend interface, not a backend binary directly. The
# _T2_STATUS value strings (ok/partial/not_configured/no_smbclient) are unchanged
# — they're read by the dashboard + health alerts.
_T2_STATUS="skipped"
_T2_BACKEND="$(_backend_resolve)"
if [ "$_T2_BACKEND" = "none" ]; then
    log "Tier 2 backup target not configured — large files are local-only"
    _T2_STATUS="not_configured"
elif ! _backup_host_configured; then
    log "WARNING: invalid backup host label for this transcript mode, skipping off-site publication"
    _T2_STATUS="not_configured"
elif ! backend_init; then
    log "WARNING: could not initialize snapshot backend"
    _T2_STATUS="partial"
elif ! backend_available; then
    if [ "$_T2_BACKEND" = "smb" ]; then
        log "WARNING: smbclient not installed — Tier 2 backup skipped"
        _T2_STATUS="no_smbclient"
    else
        log "WARNING: Tier 2 backend '$_T2_BACKEND' is not available — Tier 2 backup skipped"
        _T2_STATUS="not_configured"
    fi
elif ! _backup_pool_admit; then
    _T2_STATUS="partial"
    log "WARNING: off-site snapshot admission failed"
else
    # Create the snapshot directory tree (_backup_tier2_mkdir creates ancestors;
    # pre-existing levels are idempotent).
    _T2_OK=true
    _T2_VERIFIED_PATHS=()
    _backup_tier2_mkdir "${_T2_DIR}/data"
    _backup_tier2_mkdir "${_T2_DIR}/qdrant"
    _backup_tier2_mkdir "${_T2_DIR}/transcripts"


    # Upload Qdrant snapshots — FRESH ones only (SF3). A .gpg left on disk by
    # a prior run (this run's snapshot failed) must not be stamped into a new
    # dated snapshot: it would misrepresent recency. The stale local
    # file is kept (last-good copy); the failure already pages via
    # _QDRANT_FAILED above.
    if [ "$_T2_POOL_MODE" = verified ]; then
        _qdrant_payloads=()
        for _coll in $_QDRANT_FRESH; do
            _qdrant_payloads+=("data/qdrant/$_coll.snapshot.gpg")
        done
    else
        _qdrant_payloads=(data/qdrant/*.gpg)
    fi
    for f in "${_qdrant_payloads[@]}"; do
        if [ ! -f "$f" ]; then
            if [ "$_T2_POOL_MODE" = verified ]; then _T2_OK=false; fi
            continue
        fi
        fname=$(basename "$f")
        _coll="${fname%.snapshot.gpg}"
        case " $_QDRANT_FRESH " in
            *" $_coll "*) ;;
            *)
                log "WARNING: $fname is stale (not regenerated this run) — excluded from off-site snapshot"
                continue
                ;;
        esac
        if _backup_tier2_put "$f" "${_T2_DIR}/qdrant/$fname"; then
            log "  off-site: uploaded $fname"
        else
            log "WARNING: off-site upload failed for $fname"
            _T2_OK=false
        fi
    done

    # Upload SQL dump — freshness AND restorability gated (SF3 + SF4). The
    # off-site snapshot is what a fresh DR box auto-selects, so it must only
    # ever carry a dump that box can actually decrypt: _SQL_RESTORABLE is true
    # only when the round-trip verified with the DR passphrase (escrow if
    # present). A stale (not-regenerated) OR round-trip-failed (corrupt, or
    # escrow-drift → DR box can't decrypt) dump is withheld, forcing NO COMPLETE
    # this run so restore keeps falling back to the last verified-good snapshot.
    if [ -f data/genesis.sql.gpg ] && $_SQL_FRESH && $_SQL_RESTORABLE; then
        if _backup_tier2_put "data/genesis.sql.gpg" "${_T2_DIR}/data/genesis.sql.gpg"; then
            log "  off-site: uploaded genesis.sql.gpg"
        else
            log "WARNING: off-site upload failed for genesis.sql.gpg"
            _T2_OK=false
        fi
    elif [ -f data/genesis.sql.gpg ] && $_SQL_FRESH; then
        # Regenerated but not restorable with the DR passphrase — do NOT stamp a
        # COMPLETE snapshot around an undecryptable/corrupt dump.
        log "WARNING: genesis.sql.gpg failed round-trip verify — withheld from off-site (no COMPLETE this run; last-good retained)"
        _T2_OK=false
    elif [ -f data/genesis.sql.gpg ]; then
        log "WARNING: genesis.sql.gpg is stale (not regenerated this run) — excluded from off-site snapshot"
        _T2_OK=false
    elif [ "$_T2_POOL_MODE" = verified ]; then
        log "WARNING: verified snapshot lost its required SQLite payload"
        _T2_OK=false
    fi

    if [ "$_T2_POOL_MODE" = verified ]; then
        if ! _backup_pool_objects; then
            log "WARNING: verified transcript object or inventory publication failed"
            _T2_OK=false
        fi
    else
        # Upload transcripts (part of the off-site snapshot)
        for f in transcripts/*.gpg; do
            [ -f "$f" ] || continue
            fname=$(basename "$f")
            if _backup_tier2_put "$f" "${_T2_DIR}/transcripts/$fname"; then
                log "  off-site: uploaded transcripts/$fname"
            else
                log "WARNING: off-site upload failed for transcripts/$fname"
                _T2_OK=false
            fi
        done
    fi

    # Upload memory / config overlays / secrets — previously git-Tier-1 only. Including
    # them here makes the off-site snapshot a COMPLETE copy, so a no-git fresh-box DR can
    # rehydrate everything (restore.sh §4/§6/§7 read them from the pulled snapshot). Memory
    # is flat (MEMORY_DIR has no subdirs); config overlays ship as-is (plaintext, mirroring
    # the existing Tier-1 + private-repo posture); secrets is the encrypted blob. A failed
    # upload of a present file flips _T2_OK so COMPLETE is gated on these landing too.
    #
    # Enumerate with `find` (not a `*.gpg` shell glob): §4/§6 stage these via `find`, which
    # includes DOTFILES (e.g. a transient .consolidate-lock), so a glob would silently drop
    # leading-dot names and leave the off-site copy short of Tier-1. Process substitution
    # (not `find | while`) keeps the loop in THIS shell so the _T2_OK flip survives.
    _backup_tier2_mkdir "${_T2_DIR}/memory"
    _memory_depth=()
    if [ "$_T2_POOL_MODE" = flat ]; then _memory_depth=(-maxdepth 1); fi
    while IFS= read -r -d '' f; do
        if [ "$f" = "//find-failed" ]; then
            if [ "$_T2_POOL_MODE" = verified ]; then _T2_OK=false; fi
            break
        fi
        fname="${f#memory/}"
        if _backup_tier2_put "$f" "${_T2_DIR}/memory/$fname"; then
            log "  off-site: uploaded memory/$fname"
        else
            log "WARNING: off-site upload failed for memory/$fname"
            _T2_OK=false
        fi
    done < <(_backup_find_checked memory "${_memory_depth[@]}" -type f -name '*.gpg')

    # Upload eval golden sets (§6c) into the COMPLETE off-site snapshot so a
    # no-git fresh-box DR rehydrates them (restore §4b) — without this they were
    # Tier-1-git-only. Encrypted; nests under eval/golden/, so mirror the
    # relative path (_backup_tier2_mkdir is idempotent). A failed upload of a present
    # file flips _T2_OK, same contract as the payloads above.
    if [ -d eval ]; then
        _backup_tier2_mkdir "${_T2_DIR}/eval"
        while IFS= read -r -d '' f; do
            if [ "$f" = "//find-failed" ]; then
                if [ "$_T2_POOL_MODE" = verified ]; then _T2_OK=false; fi
                break
            fi
            rel="${f#eval/}"
            _sub="$(dirname "$rel")"
            [ "$_sub" != "." ] && _backup_tier2_mkdir "${_T2_DIR}/eval/${_sub}"
            if _backup_tier2_put "$f" "${_T2_DIR}/eval/${rel}"; then
                log "  off-site: uploaded eval/${rel}"
            else
                log "WARNING: off-site upload failed for eval/${rel}"
                _T2_OK=false
            fi
        done < <(_backup_find_checked eval -type f -name '*.gpg')
    fi

    # Upload the per-install identity files (§6e) into the COMPLETE snapshot so a
    # no-git fresh-box DR rehydrates them. Flat by construction (maxdepth 1).
    if [ -d identity ]; then
        _backup_tier2_mkdir "${_T2_DIR}/identity"
        while IFS= read -r -d '' f; do
            if [ "$f" = "//find-failed" ]; then
                log "WARNING: could not list identity/ for the off-site upload"
                _T2_OK=false
                continue
            fi
            fname=$(basename "$f")
            if _backup_tier2_put "$f" "${_T2_DIR}/identity/$fname"; then
                log "  off-site: uploaded identity/$fname"
            else
                log "WARNING: off-site upload failed for identity/$fname"
                _T2_OK=false
            fi
        done < <(find identity -maxdepth 1 -type f -name '*.gpg' -print0 2>/dev/null \
            || printf '%s\0' //find-failed)
    fi

    # With a verified fallback, older flat copies would restore stale settings
    # at the default path alongside the current real directory. Keep them in Git.
    if [ -d user_config ] && [ -z "$_T2_CONFIG_ARCHIVE" ]; then
        _backup_tier2_mkdir "${_T2_DIR}/user_config"
        while IFS= read -r -d '' f; do
            if [ "$f" = "//find-failed" ]; then
                log "WARNING: could not list user_config/ for the off-site upload"
                _T2_OK=false
                continue
            fi
            fname=$(basename "$f")
            if _backup_tier2_put "$f" "${_T2_DIR}/user_config/$fname"; then
                log "  off-site: uploaded user_config/$fname"
            else
                log "WARNING: off-site upload failed for user_config/$fname"
                _T2_OK=false
            fi
        done < <(find user_config -maxdepth 1 -type f -name '*.gpg' -print0 2>/dev/null \
            || printf '%s\0' //find-failed)
    fi

    # Upload user-level Claude Code config (§6h) as one flat tar of already-encrypted
    # .gpg payloads so nested relative paths survive restore.sh's single-level off-site pull.
    if [ -d claude_backup ] && find claude_backup -type f -name '*.gpg' ! -path '*/unopenable/*' -print -quit 2>/dev/null | grep -q .; then
        _backup_tier2_mkdir "${_T2_DIR}/claude_backup"
        _claude_t2_tar="$(mktemp -p "$GENESIS_BIG_TMP" claude-backup-t2.XXXXXX.tar 2>/dev/null || true)"
        if [ -n "$_claude_t2_tar" ] && tar -cf "$_claude_t2_tar" --exclude='unopenable' --exclude='*/unopenable' -C claude_backup .; then
            if _backup_tier2_put "$_claude_t2_tar" "${_T2_DIR}/claude_backup/claude_backup.tar"; then
                log "  off-site: uploaded claude_backup/claude_backup.tar"
            else
                log "WARNING: off-site upload failed for claude_backup/claude_backup.tar"
                _T2_OK=false
            fi
        else
            log "WARNING: could not package claude_backup/ for off-site upload"
            _T2_OK=false
        fi
        [ -n "${_claude_t2_tar:-}" ] && rm -f -- "$_claude_t2_tar"
    fi

    # Upload Claude prompt history (§6k — Tier-2-only, gitignored).
    if [ -f claude_history/history.jsonl.gpg ]; then
        _backup_tier2_mkdir "${_T2_DIR}/claude_history"
        if _backup_tier2_put "claude_history/history.jsonl.gpg" "${_T2_DIR}/claude_history/history.jsonl.gpg"; then
            log "  off-site: uploaded claude_history/history.jsonl.gpg"
        else
            log "WARNING: off-site upload failed for claude_history/history.jsonl.gpg"
            _T2_OK=false
        fi
    fi

    # Upload opt-in extra-dir archives (§6f). Flat by construction — one file
    # per directory — so restore's single-level off-site pull reads them back.
    # Only the archives THIS run built (never whatever else sits in extra/), so a
    # stale file can never reach a new snapshot under a new date.
    if [ "${#_EXTRA_BUILT[@]}" -gt 0 ]; then
        backend_mkdir "${_T2_DIR}/extra" || true  # a failed put below is counted per archive
        for fname in "${_EXTRA_BUILT[@]}"; do
            f="extra/$fname"
            if _backup_tier2_put "$f" "${_T2_DIR}/extra/${fname}"; then
                _EXTRA_UPLOADED+=("$fname")
                log "  off-site: uploaded extra/${fname}"
            else
                if [ "$fname" = "$_T2_CONFIG_ARCHIVE" ]; then
                    log "WARNING: linked config archive upload failed, withholding verified date"
                    _T2_OK=false
                else
                    log "WARNING: off-site upload failed for extra/${fname} (core snapshot still COMPLETE)"
                fi
                # Named in COMPLETE (written after this loop) so restore reports the gap.
                _EXTRA_SKIP_LABELS+=("${fname} (upload failed)")
                _EXTRA_UPLOAD_FAILED=$((_EXTRA_UPLOAD_FAILED + 1))
            fi
        done
    fi

    _backup_tier2_mkdir "${_T2_DIR}/config_overrides"
    while IFS= read -r -d '' f; do
        if [ "$f" = "//find-failed" ]; then
            if [ "$_T2_POOL_MODE" = verified ]; then _T2_OK=false; fi
            break
        fi
        fname=$(basename "$f")
        if _backup_tier2_put "$f" "${_T2_DIR}/config_overrides/$fname"; then
            log "  off-site: uploaded config_overrides/$fname"
        else
            log "WARNING: off-site upload failed for config_overrides/$fname"
            _T2_OK=false
        fi
    done < <(_backup_find_checked config_overrides -maxdepth 1 -type f -name '*.local.yaml')

    # Secrets is best-effort: a MISSING payload (no passphrase → no .gpg) is not an
    # off-site failure (that path already fails the backup via _SQLITE_LINES=0); only a
    # failed upload of a PRESENT payload flips _T2_OK.
    if [ -f secrets/secrets.env.gpg ]; then
        _backup_tier2_mkdir "${_T2_DIR}/secrets"
        if _backup_tier2_put "secrets/secrets.env.gpg" "${_T2_DIR}/secrets/secrets.env.gpg"; then
            log "  off-site: uploaded secrets/secrets.env.gpg"
        else
            log "WARNING: off-site upload failed for secrets/secrets.env.gpg"
            _T2_OK=false
        fi
    fi

    # Upload creds (encrypted credential + wiring files) so the COMPLETE snapshot
    # genuinely includes them — a no-git fresh box pulls them from here (restore
    # §8). One level of nesting: creds/*.gpg + creds/ssh/*.gpg (the card vault is
    # the flat creds/payment_vault.tar.gpg); a failed upload of a present file
    # flips _T2_OK, same contract as the payloads above.
    _T2_CREDENTIALS_SEEN=0
    if [ -d creds ]; then
        _backup_tier2_mkdir "${_T2_DIR}/creds"
        [ -d creds/ssh ] && _backup_tier2_mkdir "${_T2_DIR}/creds/ssh"
        while IFS= read -r -d '' f; do
            if [ "$f" = "//find-failed" ]; then
                if [ "$_T2_POOL_MODE" = verified ]; then _T2_OK=false; fi
                break
            fi
            rel="${f#creds/}"
            # The Git clone intentionally retains old copies. A verified date
            # may present only files collected this run as current credentials.
            if [ "$_T2_POOL_MODE" = verified ] && [ "$rel" != "$PAYMENT_VAULT_ARCHIVE" ]; then
                if [ -z "${_T2_CURRENT_CREDS["$rel"]:-}" ]; then
                    if [[ "$rel" = ssh/* ]]; then
                        _T2_OMITTED_SSH=$((_T2_OMITTED_SSH + 1))
                        continue
                    fi
                    for omitted in "${_T2_OMITTED_CREDS[@]}"; do
                        if [ "$rel" = "$omitted" ]; then continue 2; fi
                    done
                    log "WARNING: credential outside the current inventory, withholding verified date"
                    _T2_OK=false
                    continue
                fi
                _T2_CREDENTIALS_SEEN=$((_T2_CREDENTIALS_SEEN + 1))
            fi
            # The clone keeps the last good vault archive when this run's vault step
            # did not succeed. The snapshot carries it under another name, so it is
            # never presented as this run's vault. COMPLETE records the gap.
            if [ "$rel" = "$PAYMENT_VAULT_ARCHIVE" ] && [ "$_PV_STATUS" != ok ]; then
                rel="$PAYMENT_VAULT_LAST_GOOD"
            fi
            if _backup_tier2_put "$f" "${_T2_DIR}/creds/${rel}"; then
                log "  off-site: uploaded creds/${rel}"
            else
                log "WARNING: off-site upload failed for creds/${rel}"
                _T2_OK=false
            fi
        done < <(_backup_find_checked creds -type f -name '*.gpg')
    fi
    if [ "$_T2_POOL_MODE" = verified ] && [ "$_T2_CREDENTIALS_SEEN" -ne "$_CREDS_COUNT" ]; then
        log "WARNING: missing current credential, withholding verified date"
        _T2_OK=false
    fi
    if [ "$_T2_OMITTED_SSH" -gt 0 ]; then
        log "WARNING: omitting $_T2_OMITTED_SSH retained SSH file(s) absent from current collection"
    fi

    # Mark the snapshot COMPLETE only when every upload succeeded, so restore never
    # picks a half-uploaded snapshot (it selects the latest COMPLETE one). If the
    # marker itself fails to upload, the snapshot is unusable for restore — treat
    # that as an off-site failure (partial + alert), not ok.
    if [ "$_T2_OK" = true ] && [ "$_T2_POOL_MODE" = verified ]; then
        if ! _backup_verify_core_inventory; then
            log "WARNING: verified snapshot core inventory check failed"
            _T2_OK=false
        elif ! _backup_pool_final_pass; then
            log "WARNING: verified transcript final object check failed"
            _T2_OK=false
        fi
    fi
    if [ "$_T2_OK" = true ]; then
        if [ "$_T2_POOL_MODE" = verified ]; then
            _T2_MARKER="$_T2_VERIFY_DIR/complete-marker"
        elif ! _T2_MARKER=$(mktemp); then
            log "WARNING: could not allocate temporary COMPLETE receipt"
            _T2_OK=false
        fi
    fi
    if [ "$_T2_OK" = true ]; then
        # The marker lists the extra archives this snapshot holds. restore.sh reads it
        # back to know what to expect, because a failed off-site LISTING looks the same
        # as an empty one, while a failed download of this file is detectable.
        if ! _backup_complete_receipt > "$_T2_MARKER"; then
            log "WARNING: could not construct COMPLETE receipt"
            _T2_OK=false
        elif ! _backup_tier2_put "$_T2_MARKER" "${_T2_DIR}/COMPLETE"; then
            log "WARNING: off-site COMPLETE marker could not be confirmed"
            _T2_OK=false
        fi
        rm -f "$_T2_MARKER" || log "WARNING: could not remove temporary COMPLETE receipt"
    fi

    if [ "$_T2_OK" = true ] && [ $((_EXTRA_UPLOAD_FAILED + _EXTRA_SKIPPED + _EXTRA_PARTIAL)) -gt 0 ]; then
        # Core snapshot is COMPLETE and restorable, but the off-site copy is not the
        # full set the operator asked for (an extra dir was not archived this run, or
        # its archive did not upload), so it is not reported as confirmed.
        _T2_STATUS="partial"
        _T2_EXTRAS_ONLY_PARTIAL=true  # core is complete: report snapshot inventory
        log "WARNING: Tier 2 snapshot ${_T2_STAMP} is COMPLETE but extra dirs are incomplete (${_EXTRA_SKIPPED} not archived, ${_EXTRA_PARTIAL} partial, ${_EXTRA_UPLOAD_FAILED} not uploaded)"
    elif [ "$_T2_OK" = true ]; then
        _T2_STATUS="ok"
        log "Tier 2 backup copied to off-site snapshot ${_T2_STAMP} (backend: ${_T2_BACKEND})"
    else
        _T2_STATUS="partial"
        log "WARNING: Tier 2 backup partially failed"
    fi

    # Flat and v1 dates can hold transcripts that no newer snapshot covers.
    # Keep them until the migration can establish coverage. Report inventory
    # after a successful core publication, including when extras are partial.
    if [ "${_T2_STATUS:-}" = "ok" ] || [ "${_T2_EXTRAS_ONLY_PARTIAL:-false}" = true ]; then
        _T2_PRUNED=0
        if [[ "$_T2_HOST_DIR" =~ ^Genesis/[A-Za-z0-9._-]+$ && "$_T2_HOST_DIR" != Genesis/. && "$_T2_HOST_DIR" != Genesis/.. ]] \
            && ! _T2_SNAPSHOT_COUNT=$(_count_complete_snapshots "$_T2_HOST_DIR" 2>/dev/null); then
            unset _T2_SNAPSHOT_COUNT
            log "Off-site snapshot count unavailable; continuing backup"
        fi
    fi
fi
backend_cleanup || log "WARNING: could not remove temporary backend credentials"

if [ "$_T2_POOL_MODE" != verified ]; then _backup_publish_tier1; fi

# The copies `vault migrate` kept beside the vault hold every card it had, and
# its unsealed key opens them: deleted once this run's archive of the migrated
# vault (identity.key, that recipient) is on the backups remote
# (scripts/lib/payment_vault_backup.sh). Never fails the run.
read -r _PV_ARCH_KEY _PV_ARCH_RECIPIENT <<< "${_PV_ARCHIVED:-}" || true
if [ "$_PV_STATUS" = ok ] && [ "$_TIER1_PUSHED" = true ] \
    && [ "${_PV_ARCH_KEY:-}" = identity.key ] && [ -n "${_PV_ARCH_RECIPIENT:-}" ]; then
    _PV_DROP="$(payment_vault_drop_copies "$_GENESIS_HOME/payment_vault" "$_PV_ARCH_RECIPIENT")" \
        || _PV_DROP=""
    read -r _PV_DELETED _PV_LEFT <<< "${_PV_DROP:-0 0}" || true
    if [ "${_PV_DELETED:-0}" != 0 ] || [ "${_PV_LEFT:-0}" != 0 ]; then
        log "Payment vault: pre-migrate copies: ${_PV_DELETED:-0} deleted, ${_PV_LEFT:-0} left (not a plain copy of this vault)"
    fi
fi
_PV_COPIES="$(payment_vault_count_copies "$_GENESIS_HOME/payment_vault")" || _PV_COPIES=null
case "$_PV_COPIES" in '' | *[!0-9]*) _PV_COPIES=null ;; esac

if [ "$_SQLITE_LINES" -gt 0 ] && [ "$_SQLITE_BACKUP_VERIFIED" = "true" ] \
    && [ -z "$_FAILURE_REASON" ]; then
    _SUCCESS=true
else
    if [ -z "$_FAILURE_REASON" ]; then
        _FAILURE_REASON="No SQLite data backed up"
    fi
    if [ "$_SQLITE_BACKUP_VERIFIED" != "true" ] && [ "$_FAILURE_CLASS" = "none" ]; then
        _FAILURE_CLASS="db_backup"
        _FAILURE_STAGE="sqlite_not_verified"
    fi
    log "WARNING: Backup incomplete — marking as failure (reason: $_FAILURE_REASON)"
fi

# The backup-FAILED alert now fires from the EXIT trap (_alert_backup_failed),
# so it covers early aborts too (BK-N1) and fires exactly once here.

# --- Alert on off-site replication failure (local backup still OK) ---
# Distinct from a backup failure: the local + Tier-1 backup succeeded, but the
# off-site copy did not fully land. Local-only installs (no off-site backend) are
# a valid choice and do NOT alert.
if [ "${_T2_BACKEND:-none}" != "none" ] && [ "$_T2_STATUS" != "ok" ]; then
    # Dedup: alert only on the transition INTO a failure. The status file still
    # holds the PREVIOUS run's state at this point (the EXIT trap rewrites it after).
    # This avoids a 6-hourly alert while the off-site target stays down; it re-alerts
    # once that signal recovers and then fails again. The core copy and the opt-in
    # extras are deduplicated SEPARATELY: one shared flag let a chronic extras gap
    # (a listed directory that stays missing) silence a later real off-site failure.
    # Older status files have no offsite_core_complete; offsite_confirmed stands in.
    # Each signal is suppressed only when the previous run ANNOUNCED the same thing
    # (offsite_core_alerted / extras_alerted_gap). Status files from before those
    # fields fall back to the older inference.
    _prev_flags=$(python3 -c "
import json
s = json.load(open('$_STATUS_FILE'))
core_was_down = s.get('offsite_core_complete', s.get('offsite_confirmed', True)) is False
core = s.get('offsite_core_alerted', core_was_down)
gap = s.get('extras_alerted_gap')
if gap is None:
    gap = s.get('extras_gap') if s.get('extras_complete', True) is False and not core_was_down else ''
print(core, gap or '-')
" 2>/dev/null || echo "False -")
    read -r _prev_core_alerted _prev_alerted_gap <<<"$_prev_flags"
    if [ "${_T2_EXTRAS_ONLY_PARTIAL:-false}" = true ]; then
        _alert_kind=extras
        _cur_gap="$(_extras_gap_fingerprint)"
        _ALERTED_GAP="$_cur_gap"  # announced now, or already announced by the last run
        [ "${_prev_alerted_gap:-}" = "${_cur_gap:--}" ] && _alert_kind=""
    else
        _alert_kind=core
        _ALERTED_CORE=true
        [ "$_prev_core_alerted" = "True" ] && _alert_kind=""
    fi
    if [ -n "$_alert_kind" ]; then
        # Escrow drift withheld the SQL dump from the off-site snapshot (the
        # target is fine — the escrowed passphrase is stale), so name the real
        # cause + fix instead of pointing at the off-site target.
        if [ "$_alert_kind" = extras ]; then
            _send_telegram "⚠️ *Off-site copy incomplete — extra directories, identity or config files*

The core backup reached the off-site snapshot and is restorable, but the
extra directories, identity or config files are incomplete (an identity/ or
user_config/ entry keeps its last good copy): ${_EXTRA_SKIPPED:-0} not captured this run,
${_EXTRA_UPLOAD_FAILED:-0} not uploaded, ${_EXTRA_PARTIAL:-0} archived without members a
restore would refuse. Missing or partial in this snapshot:
$(printf '%s\n' "${_EXTRA_SKIP_LABELS[@]+"${_EXTRA_SKIP_LABELS[@]}"}" "${_EXTRA_PARTIAL_LABELS[@]+"${_EXTRA_PARTIAL_LABELS[@]/%/ (partial)}"}" | head -5)
Time: $(date -Is)"
        elif [ "$_FAILURE_STAGE" = transcript_capture ]; then
            _send_telegram "⚠️ *Off-site replication failed*

Local transcript capture was incomplete. Check the backup log.
Tier-2 status: ${_T2_STATUS}
Time: $(date -Is)"
        elif [ "$_SQL_ESCROW_DRIFT" = true ]; then
            _send_telegram "⚠️ *Off-site DR degraded — backup passphrase escrow drift*

The local backup is OK (decrypts with the env passphrase), but the ESCROWED
passphrase a disaster-recovery box would use no longer matches — so the fresh
SQL dump was withheld from the off-site snapshot (last-good retained).
Re-escrow the current GENESIS_BACKUP_PASSPHRASE to restore off-site DR.
Time: $(date -Is)"
        else
            _send_telegram "⚠️ *Off-site replication failed*

The local backup is OK, but it was NOT replicated off-site.
Tier-2 status: ${_T2_STATUS}
Time: $(date -Is)
Off-site copies are missing — check the off-site target."
        fi
    fi
fi
log "Backup complete (success=$_SUCCESS)"
