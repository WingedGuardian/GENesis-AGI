#!/usr/bin/env bash
# Genesis restore — counterpart to scripts/backup.sh.
# Reads your genesis-backups repo and rehydrates Genesis state:
# SQLite, Qdrant collections, CC transcripts, auto-memory, CC memory,
# local config overlays, and secrets.
#
# Usage:
#   scripts/restore.sh [--from <backup-repo-url>] [--dry-run] [--force] [--database-only]
#                     [--snapshot YYYYMMDDTHHMMSSZ] [--refresh-snapshot]
#                     [--transcript-preference PATH=legacy|legacy-plain|legacy-encrypted|v2] (repeatable)
#
# Environment variables (match backup.sh):
#   GENESIS_BACKUP_REPO        — Git URL (used when a fresh clone is needed)
#   GENESIS_BACKUP_PASSPHRASE  — GPG passphrase (REQUIRED to decrypt payloads)
#   GENESIS_DIR                — target Genesis root (default: ~/genesis)
#   QDRANT_URL                 — target Qdrant server (default: http://localhost:6333)
#   SECRETS_PATH               — target secrets file (default: $GENESIS_DIR/secrets.env)
#   GENESIS_BACKUP_TIER2_BACKEND — off-site backend: none|local|smb (default: smb if
#                                GENESIS_BACKUP_NAS is set, else none). The DB/Qdrant/
#                                transcripts live ONLY off-site (not git).
#   GENESIS_BACKUP_LOCAL_PATH  — local/mounted off-site dir (when backend=local)
#   GENESIS_BACKUP_NAS         — SMB share for the off-site pull (e.g. //nas/share),
#                                when backend=smb
#   GENESIS_BACKUP_NAS_USER    — SMB username for the off-site pull
#   GENESIS_BACKUP_NAS_PASS    — SMB password for the off-site pull
#   GENESIS_BACKUP_NAS_HOST    — SOURCE host name the snapshot was backed up under
#                                (default: this host; set it on a fresh DR box
#                                whose hostname differs — or rely on auto-detect
#                                when only one host exists on the NAS)
#
# Behavior:
#   - Keeps existing SQLite, memory, eval and config overlay destinations.
#     Use --force to replace them. Database-only recovery may replace a
#     quarantined database after verifying the staged replacement.
#   - Reads both encrypted (*.gpg) and legacy plaintext forms for backward
#     compatibility with backups predating the encryption hardening.
#   - Writes ~/.genesis/restore_status.json on every run (success or failure).
set -euo pipefail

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
# and the refusal must precede the validation run and status writes below — so
# GENESIS_DIR resolves here, not at its old later site. No-op unless the
# suite-wide fence arms GENESIS_TEST_FENCE_LIVE_ROOTS.
GENESIS_DIR="${GENESIS_DIR:-$HOME/genesis}"
# shellcheck source=scripts/lib/live_system_guard.sh
source "$_SCRIPT_DIR/lib/live_system_guard.sh"
refuse_if_test_fenced_live "$GENESIS_DIR" || exit 97
# shellcheck source=scripts/lib/backup_backends.sh
source "$_SCRIPT_DIR/lib/backup_backends.sh"
# Load definitions before the off-site credential lease and its RETURN cleanup.
# shellcheck source=scripts/lib/transcript_pool.sh
source "$_SCRIPT_DIR/lib/transcript_pool.sh"

# ── Args ─────────────────────────────────────────────────────────────
BACKUP_REPO_OVERRIDE=""
DRY_RUN=false
FORCE=false
REFRESH_SNAPSHOT=false
REQUESTED_SNAPSHOT=""
_RESTORE_MANAGED=false
_PV_GAP=""  # set from the selected snapshot's COMPLETE marker (payment_vault <status>)
DATABASE_ONLY=false
_TRANSCRIPT_PREFERENCES=()
while [ $# -gt 0 ]; do
    case "$1" in
        --from) BACKUP_REPO_OVERRIDE="$2"; shift 2 ;;
        --dry-run) DRY_RUN=true; shift ;;
        --force) FORCE=true; shift ;;
        --refresh-snapshot) REFRESH_SNAPSHOT=true; shift ;;
        --snapshot)
            if [ $# -lt 2 ] || ! python3 "$_SCRIPT_DIR/lib/restore_selection.py" validate-stamp "${2:-}" >/dev/null 2>&1; then
                echo "Invalid snapshot stamp; expected a UTC date in YYYYMMDDTHHMMSSZ form" >&2
                exit 2
            fi
            REQUESTED_SNAPSHOT="$2"; shift 2 ;;
        --transcript-preference)
            [ $# -ge 2 ] || { echo "Missing transcript preference" >&2; exit 2; }
            _TRANSCRIPT_PREFERENCES+=("--preference=$2"); shift 2 ;;
        --database-only) DATABASE_ONLY=true; shift ;;
        -h|--help)
            grep -E '^#( |$)' "$0" | sed 's/^# //; s/^#//'
            exit 0 ;;
        *)
            echo "Unknown arg: $1" >&2; exit 2 ;;
    esac
done

# Input-only validation must precede locks, epoch changes and all recovery writes.
if ! python3 "$_SCRIPT_DIR/lib/transcript_archive.py" validate-preferences . --root "$HOME/.claude/projects" "${_TRANSCRIPT_PREFERENCES[@]}"; then
    echo "Invalid transcript preferences; recovery has not started" >&2
    exit 2
fi

# ── Status tracking ──────────────────────────────────────────────────
_STATUS_FILE="$HOME/.genesis/restore_status.json"
_STARTED_AT=$(date +%s)
_SQLITE_RESTORED=false
_QDRANT_RESTORED=0
_TRANSCRIPT_RESTORED=0
_TRANSCRIPTS_FROM_SNAPSHOT=false
_TRANSCRIPTS_PULLED=""
_MEMORY_RESTORED=0
_EVAL_RESTORED=0
_IDENTITY_RESTORED=0
_IDENTITY_KEPT=0
_USER_CONFIG_RESTORED=0
_USER_CONFIG_KEPT=0
_CLAUDE_RESTORED=0
_CLAUDE_KEPT=0
_EXTRA_RESTORED=0
# Set by _pull_from_offsite once a snapshot is selected: §4c then restores only
# the extra archives that snapshot supplied (newline-separated names), never a
# stale one left in a reused checkout by an earlier run.
_EXTRA_FROM_SNAPSHOT=false
_EXTRA_PULLED=""
_CCMEM_RESTORED=false
_OVERLAYS_RESTORED=0
_SECRETS_RESTORED=false
_SUCCESS=false
_FAILURES=()

_write_status() {
    local _ended_at
    _ended_at=$(date +%s)
    local _duration=$(( _ended_at - _STARTED_AT ))
    local _failures_json
    _failures_json=$(printf '%s\n' "${_FAILURES[@]:-}" | python3 -c "import json,sys; print(json.dumps([l for l in sys.stdin.read().splitlines() if l]))")
    mkdir -p "$(dirname "$_STATUS_FILE")"
    cat > "$_STATUS_FILE" <<STATUSEOF
{"timestamp":"$(date -u +%Y-%m-%dT%H:%M:%SZ)","success":$_SUCCESS,"dry_run":$DRY_RUN,"sqlite_restored":$_SQLITE_RESTORED,"qdrant_restored":$_QDRANT_RESTORED,"transcripts_restored":$_TRANSCRIPT_RESTORED,"memory_restored":$_MEMORY_RESTORED,"eval_restored":$_EVAL_RESTORED,"identity_restored":$_IDENTITY_RESTORED,"identity_kept":$_IDENTITY_KEPT,"user_config_restored":$_USER_CONFIG_RESTORED,"user_config_kept":$_USER_CONFIG_KEPT,"extra_restored":$_EXTRA_RESTORED,"cc_memory_restored":$_CCMEM_RESTORED,"overlays_restored":$_OVERLAYS_RESTORED,"secrets_restored":$_SECRETS_RESTORED,"duration_s":$_duration,"failures":$_failures_json}
STATUSEOF
}
# ── Deploy-in-progress marker ────────────────────────────────────────
# While restore.sh holds the server stopped to rebuild the DB (a multi-minute
# `.read` of a ~269MB dump), the autonomy watchdog (genesis-watchdog.timer,
# ~every 300s) would otherwise see the inactive unit and restart genesis-server
# into a HALF-BUILT database — which the 6h backup timer can then snapshot as the
# newest COMPLETE backup. We hold the same marker `env.update_in_progress()`
# already honors (~/.genesis/update_in_progress.pid, a bare live PID) so the
# watchdog DEFERS its restart until the restore's EXIT trap clears it. We refuse
# to clobber a marker a real update.sh/dashboard deploy already owns, and remove
# it only if it is still OUR pid — never another deploy's. The acquire/release
# helpers live in a shared lib; this script logs at the call site.
# shellcheck source=lib/deploy_marker.sh
source "$_SCRIPT_DIR/lib/deploy_marker.sh"
# N2: the credential-bearing plaintext SQL dump and decrypted Qdrant snapshot
# temps are `rm`'d inline, but a mid-section death would leave them in ~/tmp —
# trap-protect them. (Empty-string default → no-op before they're assigned.)
_SQL_TMP=""
_QDRANT_TMP=""
_DB_STAGE=""
_SELECTED_MARKER_TMP=""
_rm_stage() {  # remove a §4c staging tree, which may hold read-only dirs; never fatal
    [ -n "${1:-}" ] && [ -e "$1" ] || return 0
    chmod -R u+rwx -- "$1" 2>/dev/null || true
    rm -rf -- "$1" 2>/dev/null || true
    [ ! -e "$1" ]
}
_cleanup_plaintext() {
    rm -f "${_SQL_TMP:-}" "${_QDRANT_TMP:-}" "${_XT_TAR:-}" "${_XT_ERR:-}" "$_SELECTED_MARKER_TMP" 2>/dev/null || true
    _rm_stage "${_XT_STAGE:-}" || true  # §4c plaintext staging
    if [ -n "${_DB_STAGE:-}" ]; then
        rm -f "$_DB_STAGE" "$_DB_STAGE-journal" "$_DB_STAGE-wal" "$_DB_STAGE-shm" 2>/dev/null || true
    fi
    # §8 card vault: once staging began, every .payment_vault.* temp under
    # CREDS_STAGE (the decrypted tar, the unpacked set) is this run's or an
    # earlier killed run's, never a placed set (payment_vault) or an aside
    # (payment_vault.pre-restore-*); the run holds the restore lock. A glob, not
    # recorded names: the unpack creates its directory inside a subshell.
    if [ -n "${_PV_STAGING:-}" ] && [ -n "${CREDS_STAGE:-}" ]; then
        for _pv_tmp in "${CREDS_STAGE%/}"/.payment_vault.*; do
            [ -e "$_pv_tmp" ] || [ -L "$_pv_tmp" ] || continue
            rm -rf -- "$_pv_tmp" 2>/dev/null || true
        done
    fi
}
trap '_cleanup_plaintext; _write_status; _release_deploy_marker; backend_cleanup' EXIT

# ── Setup ────────────────────────────────────────────────────────────
# GENESIS_DIR resolved at the top of the script, before the test-fence check.
BACKUP_DIR="$HOME/backups/genesis-backups"
_CC_PROJECT_ID=$(echo "$GENESIS_DIR" | tr '/' '-')
MEMORY_DIR="$HOME/.claude/projects/${_CC_PROJECT_ID}/memory"
TRANSCRIPT_DIR="$HOME/.claude/projects/${_CC_PROJECT_ID}"
# shellcheck source=scripts/lib/backup_core_paths.sh
source "$_SCRIPT_DIR/lib/backup_core_paths.sh"
# shellcheck source=scripts/lib/payment_vault_backup.sh
source "$_SCRIPT_DIR/lib/payment_vault_backup.sh"
# shellcheck source=lib/secrets_path.sh
source "$_SCRIPT_DIR/lib/secrets_path.sh"
SECRETS_FILE="$(genesis_secrets_path "$GENESIS_DIR")"
QDRANT_URL="${QDRANT_URL:-http://localhost:6333}"
LOG_PREFIX="[genesis-restore]"

log()  { echo "$LOG_PREFIX $(date -Iseconds) $*"; }
warn() { log "WARNING: $*"; _FAILURES+=("$*"); }
die()  { log "FATAL: $*"; _FAILURES+=("$*"); exit 1; }

# Serialize with scripts/update.sh as well as backup.sh. Both restore and update
# stop services and own the same deploy marker. Acquire locks in the universal
# order update → backup/restore: update.sh holds update while invoking backup,
# so the reverse order here could deadlock an update against a restore.
_UPDATE_LOCK_FILE="${GENESIS_HOME:-$HOME/.genesis}/locks/update.lock"
mkdir -p "$(dirname "$_UPDATE_LOCK_FILE")"
exec {_RESTORE_UPDATE_LOCK_FD}>"$_UPDATE_LOCK_FILE"
if ! flock -n "$_RESTORE_UPDATE_LOCK_FD"; then
    die "Genesis update lock is held — refusing concurrent update+restore"
fi

# ── Mutual exclusion (SF5): backup↔restore share one whole-run lock ──
# Counterpart of backup.sh's non-blocking skip. A restore is operator-driven,
# so it WAITS (bounded) rather than skipping. Acquired only after update.lock
# to preserve the global lock order above.
# shellcheck source=scripts/lib/dr_lock.sh
source "$_SCRIPT_DIR/lib/dr_lock.sh"
_LOCK_WAIT="${GENESIS_RESTORE_LOCK_WAIT:-300}"
dr_lock_open
if ! flock -w "$_LOCK_WAIT" "$DR_LOCK_FD"; then
    _holder="$(cat "$DR_LOCK_FILE" 2>/dev/null || true)"
    die "backup-restore lock still held by ${_holder:-unknown} after ${_LOCK_WAIT}s — a backup is likely running; wait for it to finish and re-run (or set GENESIS_RESTORE_LOCK_WAIT higher)"
fi
dr_lock_stamp restore




# Private-by-default for every plaintext this restore writes (SF7): gpg -d and
# cp otherwise honor the inherited umask (typically 0022 → world-readable), so a
# decrypted secrets.env / transcript / memory file (all PII-bearing) would be
# briefly readable by other users on a multi-user host between write and any
# chmod. Set once here — before the first write — so no section carries that
# window. (§8 creds still sets its own umask 077 for defence in depth.) The
# restored DB and config overlays become 0600 too, which is strictly correct;
# genesis-server reads them as the same user.
umask 077

# Large intermediate files (the ~269MB decrypted SQLite .dump, decrypted Qdrant snapshots)
# must NOT land in the inherited TMPDIR (cc-tmp = the watchgod "oxygen" folder for a CC run;
# /tmp tmpfs/RAM otherwise). Route them to a dedicated on-disk dir per the tmp_filesystem_limit
# procedure. NOT an `export TMPDIR` — only the big files move.
GENESIS_BIG_TMP="${GENESIS_BACKUP_TMPDIR:-$HOME/tmp}"
mkdir -p "$GENESIS_BIG_TMP"
log "big-temp dir: $GENESIS_BIG_TMP"

# Quiesce the live writer before swapping the SQLite DB — a live WAL connection
# would corrupt the restore. Guarded for fresh-box DR (no systemctl / no unit /
# no user session → no-op). Intentionally does NOT restart: the operator
# verifies the restored DB first, then starts the server.
_SERVER_WAS_STOPPED=false
_quiesce_genesis_server() {
    command -v systemctl >/dev/null 2>&1 || return 0
    # Acquire the deploy marker UNCONDITIONALLY (systemctl exists → a watchdog
    # could run). The watchdog revives an INACTIVE unit, so the marker matters
    # MOST when the server is already stopped at restore start — a cautious
    # operator may `systemctl --user stop genesis-server` before restoring, or it
    # may have crashed. Gating the marker on is-active (as an earlier draft did)
    # would leave that highest-risk case — the multi-minute .read — unprotected.
    # Only the stop ACTION below is gated on liveness.
    local _marker_rc=0
    _acquire_deploy_marker || _marker_rc=$?
    if [ "$_marker_rc" -eq 2 ]; then
        log "ERROR: cannot write the deploy marker $DEPLOY_MARKER_FILE — without it the watchdog could restart genesis-server mid-restore"
        die "cannot write the deploy marker — live database left untouched"
    elif [ "$_marker_rc" -ne 0 ]; then
        log "ERROR: a deploy already holds $DEPLOY_MARKER_FILE (pid $DEPLOY_MARKER_HOLDER) — refusing concurrent update+restore"
        die "another live deploy owns the deploy marker — live database left untouched"
    fi
    log "Holding deploy-in-progress marker (pid $$) so the watchdog won't revive genesis-server mid-restore"
    if systemctl --user is-active --quiet genesis-server 2>/dev/null; then
        log "Stopping genesis-server before SQLite restore (will NOT auto-restart)..."
        # Only record "stopped" if the stop actually succeeded — otherwise the
        # end-of-run note would tell the operator to restart a server that never
        # stopped (and is still holding the DB).
        if systemctl --user stop genesis-server 2>/dev/null \
            && ! systemctl --user is-active --quiet genesis-server 2>/dev/null; then
            _SERVER_WAS_STOPPED=true
        else
            die "could not confirm genesis-server stopped — live database left untouched"
        fi
    fi
    # Older installs may still have the deprecated relay running with its own
    # database handle. Stop it too; otherwise the open-handle fence below must
    # abort an otherwise valid recovery.
    if systemctl --user is-active --quiet genesis-bridge 2>/dev/null; then
        log "Stopping legacy genesis-bridge before SQLite restore (will NOT auto-restart)..."
        if ! systemctl --user stop genesis-bridge 2>/dev/null \
            || systemctl --user is-active --quiet genesis-bridge 2>/dev/null; then
            die "could not confirm genesis-bridge stopped — live database left untouched"
        fi
    fi
    # The background database check (genesis-db-integrity-check, started by a
    # boot that deferred its check) holds the database open, so the open-handle
    # scan below would refuse the restore, and its contain step could stop
    # units or write a marker mid-restore. It is a read-only check: stop it.
    if systemctl --user is-active --quiet genesis-db-integrity-check.service 2>/dev/null; then
        log "Stopping the background database check before SQLite restore..."
        if ! systemctl --user stop genesis-db-integrity-check.service 2>/dev/null \
            || systemctl --user is-active --quiet genesis-db-integrity-check.service 2>/dev/null; then
            die "could not confirm the background database check stopped — live database left untouched"
        fi
    fi
}

_BACKUP_PASSPHRASE="${GENESIS_BACKUP_PASSPHRASE:-}"

# Circular-trap fallback: if the passphrase is not in the environment (e.g.
# secrets.env was lost — the exact disaster this backup exists for), read it
# from the host-side escrow the credential bridge writes. Without this, an
# encrypted backup of a lost secrets.env would be undecryptable. Lookup logic
# lives in lib/passphrase_escrow.sh (shared with backup.sh's SF4 round-trip).
# shellcheck source=scripts/lib/passphrase_escrow.sh
source "$_SCRIPT_DIR/lib/passphrase_escrow.sh"
if [ -z "$_BACKUP_PASSPHRASE" ]; then
    passphrase_escrow_lookup
    if [ -n "$ESCROW_PASSPHRASE" ]; then
        _BACKUP_PASSPHRASE="$ESCROW_PASSPHRASE"
        log "Using escrowed backup passphrase from $ESCROW_SOURCE (env passphrase absent)"
    fi
fi

# G.4 host-side credential mirror fallback. If the Tier-1 backup clone lacks the
# encrypted creds/secrets payloads (e.g. a freshly rebuilt container whose backup
# clone has not been re-cloned yet), fall back to the host-side mirror on the
# shared mount — or, for a host-side restore, the guardian's host-only archive.
# Ordered candidate roots (shared mount preferred, then the host-only archive).
# Sections 7/8 resolve the secrets source and the creds source INDEPENDENTLY,
# each picking the first candidate that carries ITS OWN payload — so a partial
# mirror (e.g. creds present but secrets lost) never masks a complete archive.
_cred_fallback_sources() {
    $_RESTORE_MANAGED && return 0
    printf '%s\n' \
        "${GENESIS_CREDS_MIRROR:-}" \
        "$HOME/.genesis/shared/guardian/creds-mirror" \
        "$HOME/.local/state/genesis-guardian/shared/guardian/creds-mirror" \
        "$HOME/.local/state/genesis-guardian/creds-archive"
}

# decrypt_file <src.gpg> <dst>
decrypt_file() {
    local src="$1" dst="$2"
    backup_passphrase_valid "$_BACKUP_PASSPHRASE" || return 1
    printf '%s' "$_BACKUP_PASSPHRASE" | python3 \
        "$_SCRIPT_DIR/../src/genesis/guardian/cred_integrity.py" decrypt-backup "$src" "$dst" 2>/dev/null
}

# _pv_overlaps <a> <b>: true when the two paths are the same or one holds the
# other. Staging the card vault must never land on (or over) the live vault,
# which a GENESIS_CREDS_STAGE pointed at GENESIS_HOME would do with no symlink.
_pv_overlaps() {
    local a b
    # The staging path's own last component stays literal: an earlier staged
    # copy that is a symlink is moved aside (never followed) by _pv_stage_vault.
    a="$(realpath -m -- "$(dirname -- "$1")")/$(basename -- "$1")"
    b="$(realpath -m -- "$2")"
    case "$a/" in "$b/"*) return 0 ;; esac
    case "$b/" in "$a/"*) return 0 ;; esac
    return 1
}

# The live vault under every resolution of GENESIS_HOME: the value now, the one
# the core-path lib took when sourced (the shell's, which the vault CLI uses), and
# the one secrets.env sets (the server's), read on its own because restore loads
# secrets.env wholesale only when GENESIS_MERGE_OVERRIDE_DIR is unset.
# _PV_OVERLAP names the one that matched.
_pv_overlaps_live() {
    local live
    for live in "$_PV_LIVE" "$_BACKUP_CORE_VAULT" ${_PV_SECRETS_VAULT:+"$_PV_SECRETS_VAULT"} \
        "$HOME/.genesis/payment_vault"; do
        if _pv_overlaps "$1" "$live"; then
            _PV_OVERLAP="$live"
            return 0
        fi
    done
    return 1
}

# _pv_stage_vault: decrypt $_PV_ARCHIVE into a private temp file, unpack it into
# a NEW directory (payment_vault_unpack checks member types, names and the
# vault itself), move any earlier staged vault aside (never deleted), then
# rename the new one into place and print how to use it. Never places it.
_pv_stage_vault() {
    local tarf dir why aside
    _PV_STAGING=1  # from here on, the EXIT trap removes any .payment_vault.* temp
    tarf="$(umask 077 && mktemp -p "$CREDS_STAGE" .payment_vault.tar.XXXXXX 2>/dev/null)" || {
        warn "Payment vault: cannot create a temp file in $CREDS_STAGE; not staged"
        return 1
    }
    if ! decrypt_file "$_PV_ARCHIVE" "$tarf"; then
        rm -f -- "$tarf"
        warn "Payment vault: decrypting $PAYMENT_VAULT_ARCHIVE failed; not staged"
        return 1
    fi
    if ! dir="$(payment_vault_unpack "$tarf" "$CREDS_STAGE")"; then
        why="$dir"
        rm -f -- "$tarf"
        warn "Payment vault: the archive failed its check ($why); not staged, do not use it"
        return 1
    fi
    rm -f -- "$tarf"
    if [ -e "$_PV_STAGE" ] || [ -L "$_PV_STAGE" ]; then
        aside="$_PV_STAGE.pre-restore-$(date -u +%Y%m%dT%H%M%SZ).$$"
        if ! mv -T -- "$_PV_STAGE" "$aside"; then
            rm -rf -- "$dir"
            warn "Payment vault: could not move the earlier staged vault aside; not staged"
            return 1
        fi
        log "Payment vault: the earlier staged copy was moved aside to $aside"
    fi
    if ! mv -T -- "$dir" "$_PV_STAGE"; then
        rm -rf -- "$dir"
        warn "Payment vault: could not rename the staged vault into place; not staged"
        return 1
    fi
    log "Payment vault: staged at $_PV_STAGE (NOT placed). To use it, on a box with no vault:"
    log "      1. confirm $_PV_LIVE does not exist (placing it over a live vault would bring"
    log "         back retired cards or replace a newer key)"
    log "      2. systemctl --user stop genesis-server"
    log "      3. mv -T \"$_PV_STAGE\" \"$_PV_LIVE\""
    log "      4. systemctl --user start genesis-server, then: python -m genesis vault status"
    log "         (\"key loaded\" proves the key and the cards match; a vault backed up"
    log "         before its migration asks for python -m genesis vault migrate once)"
    if [ -n "$_PV_SECRETS_VAULT" ] \
        && [ "$(realpath -m -- "$_PV_SECRETS_VAULT")" != "$(realpath -m -- "$_PV_LIVE")" ]; then
        log "      NOTE: genesis-server reads the vault at $_PV_SECRETS_VAULT (GENESIS_HOME in"
        log "      secrets.env), not $_PV_LIVE: use that path in steps 1 and 3"
    fi
    log "      Until it is placed (or retired: git rm creds/$PAYMENT_VAULT_ARCHIVE in the backups"
    log "      repo), every backup reports payment_vault: missing and fails."
    if [ "$CREDS_SRC_DIR" != "$BACKUP_DIR/creds" ]; then
        warn "Payment vault: it came from the fallback copy $CREDS_SRC_DIR (the host mirror or its never-pruned archive), which may hold a vault since retired"
    fi
    return 0
}

# read_payload <path-without-.gpg> → echo resolved path and whether decryption needed.
# Populates __PAYLOAD_SRC (to read) and __PAYLOAD_NEEDS_DECRYPT (true/false).
# Returns 1 if neither encrypted nor plaintext form exists.
resolve_payload() {
    local base="$1"
    if [ -f "${base}.gpg" ]; then
        __PAYLOAD_SRC="${base}.gpg"
        __PAYLOAD_NEEDS_DECRYPT=true
        return 0
    elif [ -f "$base" ]; then
        __PAYLOAD_SRC="$base"
        __PAYLOAD_NEEDS_DECRYPT=false
        return 0
    fi
    return 1
}

# Confirm prompt (skipped with --force or --dry-run).
confirm() {
    local prompt="$1" reply
    $FORCE && return 0
    $DRY_RUN && return 0
    # `read` returning non-zero means EOF (no TTY to answer), NOT a decline —
    # without this, an unattended run (e.g. `python -m genesis restore` with no
    # --force) has EVERY confirm silently return false, skips every section, and
    # exits 0 "success" having restored nothing. Refuse loudly instead. (N4)
    if ! read -r -p "$prompt [y/N] " reply; then
        die "no TTY to confirm '$prompt' — re-run with --force for an unattended restore"
    fi
    [[ "$reply" =~ ^[yY]([eE][sS])?$ ]]
}

# ── Obtain backup repo ───────────────────────────────────────────────
_EXPLICIT_LOCAL_SOURCE=false
if [ -n "$BACKUP_REPO_OVERRIDE" ] && { [ -d "$BACKUP_REPO_OVERRIDE/.git" ] || [ -d "$BACKUP_REPO_OVERRIDE" ]; }; then
    BACKUP_DIR="$BACKUP_REPO_OVERRIDE"
    _EXPLICIT_LOCAL_SOURCE=true
    log "Using backup source: $BACKUP_DIR"
elif [ -n "$REQUESTED_SNAPSHOT" ]; then
    [ -z "$BACKUP_REPO_OVERRIDE" ] || die "with --snapshot, --from must name an existing local directory"
    [ "$(_backend_resolve)" != none ] || die "--snapshot requires a configured off-site backend"
elif [ -n "$BACKUP_REPO_OVERRIDE" ]; then
    if [ "$(_backend_resolve)" != none ] && ! $DATABASE_ONLY; then
        log "Off-site recovery does not require a Tier-1 clone"
    else
        log "Cloning backup repo from $BACKUP_REPO_OVERRIDE..."
        mkdir -p "$(dirname "$BACKUP_DIR")"
        $DRY_RUN || git clone "$BACKUP_REPO_OVERRIDE" "$BACKUP_DIR"
    fi
elif [ ! -d "$BACKUP_DIR/.git" ] && [ ! -d "$BACKUP_DIR" ]; then
    if [ "$(_backend_resolve)" != none ] && ! $DATABASE_ONLY; then
        log "Off-site recovery does not require a Tier-1 clone"
    else
        BACKUP_REPO="${GENESIS_BACKUP_REPO:-}"
        if [ -z "$BACKUP_REPO" ]; then
            die "Backup not found at $BACKUP_DIR and GENESIS_BACKUP_REPO unset. Pass --from <url-or-path>."
        fi
        log "Cloning backup repo..."
        mkdir -p "$(dirname "$BACKUP_DIR")"
        $DRY_RUN || git clone "$BACKUP_REPO" "$BACKUP_DIR"
    fi
fi

if { [ -z "$REQUESTED_SNAPSHOT" ] || $_EXPLICIT_LOCAL_SOURCE; } \
    && [ -d "$BACKUP_DIR/.git" ] && { [ "$(_backend_resolve)" = none ] || $DATABASE_ONLY; }; then
    (cd "$BACKUP_DIR" && git pull --rebase --quiet 2>/dev/null) || log "git pull failed, continuing with local backup state"
fi

# ── Off-site (backend) pull ──────────────────────────────────────────
_AUDIT_SRC="$BACKUP_DIR/audit/merge_overrides"
# The large binaries (SQLite dump, Qdrant snapshots, transcripts) live ONLY on the
# off-site backend — gitignored from Tier-1 — so on a fresh DR box they must be
# pulled from the latest dated COMPLETE snapshot before the restore sections below
# can find them. Destination is the pluggable backend (none/local/smb).
_pull_from_offsite() {
    backend_init
    trap 'backend_cleanup' RETURN
    local be identity workspace_root pinned snap host_dir off_host latest hosts dates names rc marker component destination fname listing stage
    be="$(backend_name)"
    [ "$be" = none ] && return 0
    # Hook audit records are self-contained Tier-1 payloads, not snapshot state.
    # Only an independently identified repository may supplement off-site restore.
    _AUDIT_SRC=""
    local tier1_root backup_root
    tier1_root=$(git -C "$BACKUP_DIR" rev-parse --show-toplevel 2>/dev/null) || tier1_root=""
    backup_root=$(realpath -- "$BACKUP_DIR" 2>/dev/null) || backup_root=""
    if [ -n "$tier1_root" ] && [ "$tier1_root" = "$backup_root" ]; then
        _AUDIT_SRC="$BACKUP_DIR/audit/merge_overrides"
        log "Audit source: separate Tier-1 repository $BACKUP_DIR"
    fi
    _RESTORE_MANAGED=true
    _TRANSCRIPTS_FROM_SNAPSHOT=true
    _EXTRA_FROM_SNAPSHOT=true
    _TRANSCRIPTS_PULLED=""
    _EXTRA_PULLED=""
    if $DRY_RUN && [ -z "$REQUESTED_SNAPSHOT" ]; then
        log "off-site: (dry-run) would resume or select a snapshot via $be"
        return 0
    fi
    workspace_root="$HOME/backups/.genesis-restore"
    python3 - "$workspace_root" "$BACKUP_DIR" "$GENESIS_DIR" "${_BACKEND_LOCAL_ROOT:-}" <<'PYBOUNDARY' || die "restore workspace overlaps a backup or recovery target"
import pathlib
import sys
workspace = pathlib.Path(sys.argv[1]).resolve()
for raw in sys.argv[2:]:
    if not raw:
        continue
    other = pathlib.Path(raw).resolve()
    if workspace == other or workspace in other.parents or other in workspace.parents:
        raise SystemExit(1)
PYBOUNDARY
    identity="$be:${_BACKEND_LOCAL_ROOT:-${_BACKEND_NAS:-}}"
    local -a pin_identity=()
    if [ -n "$REQUESTED_SNAPSHOT" ] && ! $REFRESH_SNAPSHOT; then pin_identity+=("$identity"); fi
    pinned=$(python3 "$_SCRIPT_DIR/lib/restore_selection.py" pinned "$workspace_root" "${pin_identity[@]}") \
        || die "cannot read pinned restore selection; no local fallback permitted"
    _latest_complete() {
        local hd="$1" entries st children
        entries=$(backend_list_dirs_strict "$hd") || return 1
        while IFS= read -r st; do
            [[ "$st" =~ ^[0-9]{8}T[0-9]{6}Z$ ]] || continue
            children=$(backend_list_strict "$hd/$st") || return 1
            if grep -Fxq COMPLETE <<<"$children"; then printf '%s\n' "$st"; return 0; fi
        done < <(printf '%s\n' "$entries" | sort -ru)
        return 3
    }
    marker=""
    if [ -n "$pinned" ] && ! $REFRESH_SNAPSHOT; then
        if [ -n "$REQUESTED_SNAPSHOT" ] && {
            [ "${pinned##*/}" != "$REQUESTED_SNAPSHOT" ] ||
            { [ -n "${GENESIS_BACKUP_NAS_HOST:-}" ] && [ "${pinned%/*}" != "Genesis/$GENESIS_BACKUP_NAS_HOST" ]; }
        }; then
            die "requested snapshot differs from the pinned selection; use --refresh-snapshot to change it"
        fi
        snap="$pinned"
        log "off-site: resuming pinned snapshot ${snap##*/} (backend: $be)"
    else
        backend_available || die "off-site backend unavailable; no local fallback permitted"
        off_host="${GENESIS_BACKUP_NAS_HOST:-$(hostname)}"
        hosts=$(backend_list_dirs_strict Genesis) || die "off-site: cannot list source hosts"
        host_dir="Genesis/$off_host"
        if ! grep -Fxq -- "$off_host" <<<"$hosts"; then
            if [ -n "$REQUESTED_SNAPSHOT" ] && [ -n "${GENESIS_BACKUP_NAS_HOST:-}" ]; then
                die "off-site: no source snapshots under the configured host"
            fi
            [ "$(grep -c . <<<"$hosts")" = 1 ] || die "off-site: no COMPLETE dated snapshot; no restorable payloads found"
            host_dir="Genesis/$hosts"
            log "off-site: no snapshots under host '$off_host' — using the only host: $hosts"
        fi
        if [ -n "$REQUESTED_SNAPSHOT" ]; then
            [[ "$host_dir" =~ ^Genesis/[A-Za-z0-9._-]+$ && "$host_dir" != Genesis/. && "$host_dir" != Genesis/.. ]] \
                || die "off-site: invalid host for requested snapshot"
            latest="$REQUESTED_SNAPSHOT"
            dates=$(backend_list_dirs_strict "$host_dir") || die "off-site: cannot list requested source dates"
            grep -Fxq "$latest" <<<"$dates" || die "off-site: requested snapshot $latest was not found under $host_dir"
            listing=$(backend_list_strict "$host_dir/$latest") || die "off-site: cannot inspect requested snapshot $latest"
            grep -Fxq COMPLETE <<<"$listing" || die "off-site: requested snapshot $latest has no COMPLETE marker"
        else
            rc=0
            latest=$(_latest_complete "$host_dir") || rc=$?
            [ "$rc" -eq 0 ] || [ "$rc" -eq 3 ] || die "off-site: cannot inspect source snapshots"
            [ -n "$latest" ] || die "off-site: no COMPLETE dated snapshot; no restorable payloads found"
        fi
        snap="$host_dir/$latest"
        # Validate the selected marker before publishing selection, including refresh.
        _SELECTED_MARKER_TMP=$(mktemp -p "$GENESIS_BIG_TMP" selected-complete.XXXXXX)
        marker="$_SELECTED_MARKER_TMP"
        backend_get "$snap/COMPLETE" "$marker" || die "off-site: cannot validate selected COMPLETE marker for $latest"
        if [ -n "$REQUESTED_SNAPSHOT" ]; then
            $DRY_RUN || log "off-site: pulling requested snapshot $latest (backend: $be)"
        else
            log "off-site: pulling latest snapshot $latest (backend: $be)"
        fi
    fi
    if $DRY_RUN; then
        if [ -n "$marker" ]; then
            python3 "$_SCRIPT_DIR/lib/restore_selection.py" validate-marker "$marker" \
                || die "off-site: invalid COMPLETE marker for $latest"
        fi
        log "off-site: (dry-run) would restore requested snapshot ${snap##*/} from ${snap%/*} (backend: $be)"
        _SUCCESS=true
        exit 0
    fi
    _RESTORE_WORKSPACE=$(python3 "$_SCRIPT_DIR/lib/restore_selection.py" open "$workspace_root" "$identity" "$snap" "$REFRESH_SNAPSHOT" "$marker") || die "cannot open private restore selection"
    [ -z "$marker" ] || rm -f "$marker"
    _SELECTED_MARKER_TMP=""
    BACKUP_DIR="$_RESTORE_WORKSPACE/view"
    host_dir="${snap%/*}"

    # Successful parent listings establish optional-directory absence. A failed
    # listing remains unknown/failed and never authorizes ambient cached files.
    _selected_list() {
        local path="$1" parent children
        parent="${path%/*}"
        if [ "$parent" = "$snap" ]; then
            children=$(backend_list_strict "$parent") || return 1
        else
            local parent_rc=0
            children=$(_selected_list "$parent") || parent_rc=$?
            [ "$parent_rc" -eq 0 ] || return "$parent_rc"
        fi
        if ! grep -Fxq "${path##*/}" <<<"$children"; then return 3; fi
        backend_list_strict "$path"
    }
    _selected_pull_component() {
        local remote="$1" target="$2" pattern="$3" entries status=0 name temporary
        entries=$(python3 "$_SCRIPT_DIR/lib/restore_selection.py" inventory "$_RESTORE_WORKSPACE" "$target") || status=$?
        if [ "$status" -ne 0 ] && [ "$status" -ne 3 ]; then die "damaged selected inventory: $target"; fi
        if [ "$status" -eq 3 ]; then
            status=0
            entries=$(_selected_list "$snap/$remote") || status=$?
            if [ "$status" -eq 3 ]; then
                python3 "$_SCRIPT_DIR/lib/restore_selection.py" state "$_RESTORE_WORKSPACE" "$target" empty || die "cannot record empty inventory"
                return
            elif [ "$status" -ne 0 ]; then
                python3 "$_SCRIPT_DIR/lib/restore_selection.py" state "$_RESTORE_WORKSPACE" "$target" failed || die "cannot record failed inventory"
                warn "off-site: failed to list $remote in selected snapshot"
                return
            fi
            entries=$(printf '%s\n' "$entries" | grep -E "$pattern" | sort -u || true)
            local -a inventory=()
            while IFS= read -r name; do [ -n "$name" ] && inventory+=("$name"); done <<<"$entries"
            if [ "${#inventory[@]}" -eq 0 ]; then
                python3 "$_SCRIPT_DIR/lib/restore_selection.py" state "$_RESTORE_WORKSPACE" "$target" empty || die "cannot record inventory"
            else
                python3 "$_SCRIPT_DIR/lib/restore_selection.py" state "$_RESTORE_WORKSPACE" "$target" expected -- "${inventory[@]}" || die "cannot record inventory"
            fi
        fi
        while IFS= read -r name; do
            [ -n "$name" ] || continue
            status=0
            python3 "$_SCRIPT_DIR/lib/restore_selection.py" cached "$_RESTORE_WORKSPACE" "$target" -- "$name" || status=$?
            if [ "$status" -ne 0 ] && [ "$status" -ne 3 ]; then die "unsafe selected cache payload: $target/$name"; fi
            if [ "$status" -eq 3 ]; then
                temporary=$(mktemp -p "$_RESTORE_WORKSPACE" .payload.XXXXXX)
                if backend_get "$snap/$remote/$name" "$temporary" && python3 "$_SCRIPT_DIR/lib/restore_selection.py" publish "$_RESTORE_WORKSPACE" "$target" -- "$name" "$temporary"; then :
                else warn "off-site: failed to pull $remote/$name from selected snapshot"; fi
                rm -f "$temporary"
            fi
        done <<<"$entries"
    }
    marker="$_RESTORE_WORKSPACE/COMPLETE"
    python3 "$_SCRIPT_DIR/lib/restore_selection.py" marker "$_RESTORE_WORKSPACE" "$marker" || die "selected COMPLETE cache failed validation"
    _selected_pull_component data data '^(genesis\.sql(\.gpg)?)$'
    if [ ! -f "$BACKUP_DIR/data/genesis.sql.gpg" ] && [ ! -f "$BACKUP_DIR/data/genesis.sql" ]; then
        warn "off-site: selected snapshot has no verified SQLite payload; database not recovered"
    fi
    _selected_pull_component qdrant data/qdrant '^[A-Za-z0-9._-]+\.snapshot(\.gpg)?$'
    _selected_pull_component memory memory '^[A-Za-z0-9._-]+\.gpg$'
    _selected_pull_component config_overrides config_overrides '^[A-Za-z0-9._-]+\.local\.yaml$'
    _selected_pull_component secrets secrets '^secrets\.env\.gpg$'
    _selected_pull_component eval eval '^[A-Za-z0-9._-]+\.gpg$'
    _selected_pull_component eval/golden eval/golden '^[A-Za-z0-9._-]+\.gpg$'
    _selected_pull_component identity identity '^[A-Za-z0-9_][A-Za-z0-9._-]*\.gpg$'
    _selected_pull_component user_config user_config '^[A-Za-z0-9_][A-Za-z0-9._-]*\.gpg$'
    _selected_pull_component claude_backup claude_backup '^claude_backup\.tar$'
    _selected_pull_component claude_history claude_history '^history\.jsonl\.gpg$'
    _selected_pull_component creds creds '^[A-Za-z0-9._-]+\.gpg$'
    _selected_pull_component creds/ssh creds/ssh '^[A-Za-z0-9._-]+\.gpg$'

    _selected_pull_transcripts() {
        local transcript_mode mode_rc=0 pool_expected=false root_children classification_known=true
        local pool_generation listing rc=0
        # A version declared by COMPLETE takes precedence over directory contents.
        if ! pool_generation=$(python3 "$_SCRIPT_DIR/lib/transcript_archive.py" pool-marker "$marker"); then
            warn "off-site: invalid transcript pool declaration in selected COMPLETE marker"
            return
        fi
        # Persist classification only after successful inventory/format evidence.
        # Retries can authenticate the cached manifest without a fresh listing.
        transcript_mode=$(python3 "$_SCRIPT_DIR/lib/restore_selection.py" mode "$_RESTORE_WORKSPACE") || mode_rc=$?
        if grep -Fxq 'transcript-pool 1' "$marker"; then pool_expected=true; fi
        if [ "$mode_rc" -ne 0 ] && [ "$mode_rc" -ne 3 ]; then die "damaged transcript classification"; fi
        if [ "$transcript_mode" = legacy ] && $pool_expected; then
            warn "off-site: transcript classification contradicts selected COMPLETE marker"
            return
        fi
        if [ "$mode_rc" -eq 3 ]; then
            if root_children=$(backend_list_strict "$snap"); then
                if grep -Fxq TRANSCRIPT_POOL <<<"$root_children"; then pool_expected=true; fi
            elif ! $pool_expected; then
                classification_known=false
                warn "off-site: cannot inspect selected snapshot root inventory"
            fi
            if $classification_known; then
                listing=$(_selected_list "$snap/transcripts") || rc=$?
                if [ -z "$pool_generation" ] && grep -Fxq manifest-v2.json.gpg <<<"$listing"; then
                    warn "off-site: verified transcript manifest has no matching COMPLETE declaration"
                    return
                fi
                if $pool_expected; then
                    transcript_mode=pooled
                    [ "$rc" -ne 3 ] || warn "off-site: required pooled transcript inventory missing"
                elif [ "$rc" -eq 0 ]; then
                    if grep -Fxq POOLED <<<"$listing" || grep -Fxq manifest-v1.json.gpg <<<"$listing"; then
                        transcript_mode=pooled
                    else
                        transcript_mode=legacy
                    fi
                elif [ "$rc" -eq 3 ]; then
                    transcript_mode=legacy
                else
                    warn "off-site: failed to list transcripts in selected snapshot"
                fi
                if [ -n "$transcript_mode" ]; then
                    python3 "$_SCRIPT_DIR/lib/restore_selection.py" mode "$_RESTORE_WORKSPACE" "$transcript_mode" >/dev/null || die "cannot pin transcript classification"
                fi
            fi
        fi
        if [ "$transcript_mode" = pooled ]; then
            mkdir -p "$BACKUP_DIR/transcripts"
            if ! _TRANSCRIPTS_PULLED=$(transcript_pool_pull "$host_dir" "$snap" "$BACKUP_DIR/transcripts" "$_RESTORE_WORKSPACE/cache/transcripts" "$pool_generation"); then
                warn "off-site: transcript pooled inventory/object recovery incomplete"
            fi
        elif [ "$transcript_mode" = legacy ]; then
            _selected_pull_component transcripts transcripts '^[A-Za-z0-9._-]+\.gpg$'
            if [ -d "$BACKUP_DIR/transcripts" ]; then
                _TRANSCRIPTS_PULLED=$(find "$BACKUP_DIR/transcripts" -maxdepth 1 -type f -name '*.gpg' -printf '%f\n')
            fi
        fi
    }
    _selected_pull_transcripts
    if [ "$(python3 "$_SCRIPT_DIR/lib/restore_selection.py" format "$_RESTORE_WORKSPACE")" = 'genesis-snapshot 1' ]; then
        names=$(awk '$1 == "extra" {print $2}' "$marker")
        local -a extra_names=()
        while IFS= read -r fname; do
            [ -n "$fname" ] || continue
            [[ "$fname" =~ ^[A-Za-z0-9._-]+\.tar\.gpg$ ]] || { warn "off-site: invalid extra inventory"; continue; }
            extra_names+=("$fname")
        done <<<"$names"
        if [ "${#extra_names[@]}" -gt 0 ]; then
            if ! python3 "$_SCRIPT_DIR/lib/restore_selection.py" inventory "$_RESTORE_WORKSPACE" extra >/dev/null; then
                python3 "$_SCRIPT_DIR/lib/restore_selection.py" state "$_RESTORE_WORKSPACE" extra expected -- "${extra_names[@]}" || die "cannot record extra inventory"
            fi
            _selected_pull_component extra extra '^[A-Za-z0-9._-]+\.tar\.gpg$'
            [ ! -d "$BACKUP_DIR/extra" ] || _EXTRA_PULLED=$(find "$BACKUP_DIR/extra" -maxdepth 1 -type f -name '*.tar.gpg' -printf '%f\n')
        fi
        while IFS= read -r fname; do
            case "$fname" in
                identity/*|user_config/*) warn "off-site: that backup run did not capture $fname; the snapshot holds its last good copy, if any" ;;
                *) warn "off-site: snapshot does not hold extra directory $fname (backup skipped it that run)" ;;
            esac
        done < <(awk '$1 == "skipped" {$1=""; sub(/^ /, ""); print}' "$marker" | tr -cd '[:print:]\n')
        # These sources were deliberately omitted. warn() would fail a successful restore.
        while IFS= read -r fname; do
            log "WARNING: selected date omitted optional file $fname (missing or nonregular at backup)"
        done < <(LC_ALL=C awk '/^omitted creds\/[A-Za-z0-9._-]+\.gpg$/ {print $2}' "$marker")
        local omitted_ssh
        omitted_ssh=$(LC_ALL=C awk '/^omitted ssh [1-9][0-9]*$/ {print $3; exit}' "$marker")
        if [ -n "$omitted_ssh" ]; then
            log "WARNING: selected date omitted $omitted_ssh retained SSH file(s) absent from that collection"
        fi
        # The run that wrote this snapshot did not back up the card vault (§8 says so).
        if grep -q '^payment_vault' "$marker"; then
            _PV_GAP="$(awk '$1 == "payment_vault" {print $2; exit}' "$marker" | tr -cd 'a-z')"
            _PV_GAP="${_PV_GAP:-unknown}"  # a malformed line still means a gap
        fi
    elif [ -s "$marker" ]; then warn "off-site: unknown COMPLETE format; extra recovery withheld"; fi
}

if $_EXPLICIT_LOCAL_SOURCE; then
    log "Using explicit local source without off-site replacement"
    if [ -n "$REQUESTED_SNAPSHOT" ]; then
        log "--snapshot applies only to off-site recovery; local source remains selected"
    fi
    if $REFRESH_SNAPSHOT; then
        log "--refresh-snapshot applies only to off-site recovery; local source remains selected"
    fi
else
    _pull_from_offsite
fi

# N5: a restore that finds NO payloads at all (empty/wrong BACKUP_DIR, no
# off-site) used to log "no payload" per section and exit 0 "success" having
# restored nothing — dangerous for an unattended DR run pointed at the wrong
# place. Fail loudly up front instead. A backup that is present with existing
# destinations can be skipped later because those copies are being preserved.
# Any-file (not just *.gpg): §4/§4b restore memory/eval with `find -type f`, so a
# legacy plaintext memory file (arbitrary extension) IS restorable and must count
# here — matching what the sections actually accept, or the guard false-fails a
# valid legacy backup.
_dir_has_file() { [ -d "$1" ] && find "$1" -type f -print -quit 2>/dev/null | grep -q .; }
# A top-level regular *.gpg file: what §4d and §4e restore (a README is not one).
_dir_has_flat_gpg() {
    [ -d "$1" ] && find "$1" -maxdepth 1 -type f -name '*.gpg' -print -quit 2>/dev/null | grep -q .
}
_backup_has_payload() {
    local d="$BACKUP_DIR" _m
    { [ -f "$d/data/genesis.sql.gpg" ] || [ -f "$d/data/genesis.sql" ]; } && return 0
    _dir_has_file "$d/data/qdrant" && return 0
    _dir_has_file "$d/transcripts" && return 0
    _dir_has_file "$d/memory" && return 0
    _dir_has_file "$d/eval" && return 0
    _dir_has_flat_gpg "$d/identity" && return 0
    _dir_has_flat_gpg "$d/user_config" && return 0
    _dir_has_file "$d/claude_backup" && return 0
    [ -f "$d/claude_history/history.jsonl.gpg" ] && return 0
    # §4c restores these; matched to what §4c reads (`*.tar.gpg`), not any file.
    find "$d/extra" -maxdepth 1 -type f -name '*.tar.gpg' -print -quit 2>/dev/null | grep -q . && return 0
    _dir_has_file "$d/creds" && return 0
    # §6d restores this store, so it is a restorable payload and must be counted
    # here or a backup whose ONLY surviving payload is the audit trail dies at the
    # guard below and never reaches the section that would restore it — after this
    # change advertised it as a Tier-1 payload (Codex P2, PR #1609). A partial
    # Tier-1 recovery, or a run that skipped the encrypted sections, is exactly
    # when that shape occurs.
    # Matched to what §6d actually restores (`-name '*.jsonl'`), NOT the generic
    # `_dir_has_file`, which accepts any file: a backup killed between staging a
    # mirror copy and sweeping leaves a `.<name>.partial.<pid>` scrap, and a mirror
    # holding zero restorable records would otherwise satisfy this guard and let the
    # run report success having restored nothing.
    find "$_AUDIT_SRC" -maxdepth 1 -type f -name '*.jsonl' -print -quit \
        2>/dev/null | grep -q . && return 0
    [ -f "$d/secrets/secrets.env.gpg" ] && return 0
    find "$d/config_overrides" -type f -name '*.local.yaml' -print -quit 2>/dev/null | grep -q . && return 0
    # §7/§8 also restore secrets/creds from the host-side credential MIRROR when
    # BACKUP_DIR lacks them (a no-git DR box whose only surviving copy is the
    # guardian mirror) — so a mirror payload counts too, or the guard would
    # wrongly refuse that recovery path.
    while IFS= read -r _m; do
        [ -n "$_m" ] || continue
        [ -f "$_m/secrets/secrets.env.gpg" ] && return 0
        _dir_has_file "$_m/creds" && return 0
    done < <(_cred_fallback_sources)
    return 1
}
if ! $DRY_RUN && ! _backup_has_payload; then
    die "no restorable payloads found under $BACKUP_DIR (empty or wrong backup source, and no off-site snapshot pulled) — nothing to restore"
fi
if $DATABASE_ONLY \
    && [ ! -f "$BACKUP_DIR/data/genesis.sql.gpg" ] \
    && [ ! -f "$BACKUP_DIR/data/genesis.sql" ]; then
    die "database-only restore requires a SQLite payload"
fi

# Check encrypted payloads exist without passphrase → fail fast.
_has_encrypted=false
for candidate in "$BACKUP_DIR"/data/genesis.sql.gpg "$BACKUP_DIR"/secrets/secrets.env.gpg; do
    [ -f "$candidate" ] && _has_encrypted=true
done
# `|| true`: find exits 1 for any start point that is absent (most backups lack
# some of these), and under pipefail that status hid a match found further on.
if { find "$BACKUP_DIR"/transcripts "$BACKUP_DIR"/memory "$BACKUP_DIR"/data/qdrant "$BACKUP_DIR"/extra "$BACKUP_DIR"/identity "$BACKUP_DIR"/user_config "$BACKUP_DIR"/claude_backup "$BACKUP_DIR"/claude_history "$BACKUP_DIR"/analytics -name '*.gpg' -print -quit 2>/dev/null || true; } | grep -q . || [ -f "$BACKUP_DIR/claude_backup/claude_backup.tar" ]; then
    _has_encrypted=true
fi
if $_has_encrypted && [ -z "$_BACKUP_PASSPHRASE" ]; then
    die "Backup contains encrypted payloads but GENESIS_BACKUP_PASSPHRASE is unset"
fi


log "Mode: $( $DRY_RUN && echo dry-run || echo apply )  Force: $FORCE"

# ── 1. SQLite ────────────────────────────────────────────────────────
log "--- SQLite ---"
DB_FILE="$GENESIS_DIR/data/genesis.db"
if resolve_payload "$BACKUP_DIR/data/genesis.sql"; then
    src="$__PAYLOAD_SRC"
    _RECOVERING_QUARANTINED_DB=false
    if $DATABASE_ONLY && [ -f "$DB_FILE" ]; then
        _QUARANTINE_CHECK_OUTPUT=""
        _QUARANTINE_CHECK_RC=0
        _QUARANTINE_CHECK_OUTPUT=$(PYTHONPATH="$_SCRIPT_DIR/../src" python3 - "$DB_FILE" <<'PY'
import sys

from genesis.db.integrity import database_is_quarantined

raise SystemExit(0 if database_is_quarantined(sys.argv[1]) else 1)
PY
        ) || _QUARANTINE_CHECK_RC=$?
        case "$_QUARANTINE_CHECK_RC" in
            0)
                _RECOVERING_QUARANTINED_DB=true
                log "SQLite: live database is quarantined; verified recovery may replace it"
                ;;
            1) ;;
            *)
                die "could not determine live database quarantine state (${_QUARANTINE_CHECK_OUTPUT:-checker unavailable})"
                ;;
        esac
    fi
    if { [ -e "$DB_FILE" ] || [ -L "$DB_FILE" ]; } \
        && ! $FORCE && ! $_RECOVERING_QUARANTINED_DB; then
        log "SQLite: existing destination kept (use --force to replace)"
    else
        if $DRY_RUN; then
            log "SQLite: would restore from $src → $DB_FILE"
        elif confirm "Restore SQLite from $(basename "$src") into $DB_FILE?"; then
            mkdir -p "$(dirname "$DB_FILE")"
            _SQL_TMP=$(mktemp -p "$GENESIS_BIG_TMP")  # ~269MB dump — keep off cc-tmp/RAM
            if $__PAYLOAD_NEEDS_DECRYPT; then
                decrypt_file "$src" "$_SQL_TMP" || { warn "SQLite decrypt failed"; rm -f "$_SQL_TMP"; }
            else
                cp "$src" "$_SQL_TMP"
            fi
            if [ -s "$_SQL_TMP" ]; then
                command -v sqlite3 >/dev/null \
                    || die "SQLite: sqlite3 binary not installed — live database left untouched"

                # Import and validate away from the live path. No failure before
                # the final rename is allowed to alter the current DB trio.
                _DB_STAGE="${DB_FILE}.restore-stage.$$"
                rm -f "$_DB_STAGE"
                sqlite3 "$_DB_STAGE" ".read $_SQL_TMP" \
                    || die "SQLite .read failed in staging — live database left untouched"
                _ic=$(sqlite3 "$_DB_STAGE" "PRAGMA integrity_check;" 2>&1) \
                    || die "SQLite staged integrity_check could not complete — live database left untouched"
                [ "$_ic" = "ok" ] \
                    || die "SQLite staged integrity_check FAILED (${_ic:-no output}) — live database left untouched"
                _fk=$(sqlite3 "$_DB_STAGE" "PRAGMA foreign_key_check;" 2>&1) \
                    || die "SQLite staged foreign_key_check could not complete — live database left untouched"
                [ -z "$_fk" ] \
                    || die "SQLite staged foreign_key_check FAILED — live database left untouched"
                _schema_count=$(sqlite3 "$_DB_STAGE" \
                    "SELECT count(*) FROM sqlite_schema WHERE name NOT LIKE 'sqlite_%';")
                [ "${_schema_count:-0}" -gt 0 ] \
                    || die "SQLite staged database has no application schema — live database left untouched"
                log "SQLite: staged candidate passed integrity, foreign-key, and schema checks"

                PYTHONPATH="$_SCRIPT_DIR/../src" python3 -m genesis.db.crud.peer_restore "$_DB_STAGE" \
                    || die "SQLite peer authority reset failed — live database left untouched"

                _quiesce_genesis_server
                # Durable crash fence. If power is lost anywhere in the swap,
                # startup fails closed instead of creating an empty DB at a
                # temporarily missing path. A verified replacement inode clears
                # this marker below.
                PYTHONPATH="$_SCRIPT_DIR/../src" python3 -m genesis.db.integrity mark \
                    "$DB_FILE" --source restore-in-progress \
                    --detail "validated candidate staged; database swap in progress" \
                    >/dev/null \
                    || die "could not establish durable database quarantine — live database left untouched"

                # Session-scoped MCP processes can outlive genesis-server. The
                # marker is established before this scan, so all shared open
                # paths refuse from here onward; any already-open handle would
                # keep writing the old inode/WAL after swap and is fatal.
                #
                # Output and exit status are captured SEPARATELY, and BOTH are
                # refusals. The previous form — `find ... | grep -q .` under
                # `set -o pipefail` — reported find's status, so any unreadable
                # /proc entry (routine: other-uid processes are not inspectable
                # from here) discarded grep's success and the guard could not
                # fire at all. Measured with a guaranteed match, it still went
                # silent: a no-op guard on any real box, in the one place built
                # to prevent the corruption that took production down.
                #
                # An inspection that could not complete establishes NOTHING, so
                # it refuses rather than warning. Descriptors are inherited and
                # passable (SCM_RIGHTS), so no property of the current file
                # narrows the holder set for us — visibility must be resolved
                # operationally, by an inspector with sufficient authority or a
                # verified offline boundary, and never assumed.
                # Conclusive visibility needs AUTHORITY, not just a scan: from
                # an unprivileged uid, /proc/<pid>/fd is unreadable for other-uid
                # processes (measured here: 21 of 83 fd dirs), so a plain scan
                # cannot tell "no holder" from "could not look". The narrow
                # privileged read-only `find` below closes that gap — ONLY the
                # scan is privileged; the restore itself never runs as root.
                # Measured: as root, 0 of 86 fd dirs are unreadable and the scan
                # exits clean. Without a way to inspect conclusively we refuse,
                # because an unseen process is an UNKNOWN holder, not an absent
                # one. Descriptors are inherited and passable (SCM_RIGHTS), so no
                # property of the file narrows the holder set for us.
                # Accept ONLY a complete scan: no holders AND no inspection
                # errors. A pid vanishing between the glob and the traversal
                # makes find exit nonzero, so a single attempt refuses roughly
                # 1 in 10 legitimate restores on a healthy box (measured). We
                # retry a bounded number of times rather than classifying error
                # text: the wording differs between find implementations (this
                # box's is bfs) and inferring permission-to-proceed from a
                # message is exactly the fragility to avoid.
                #
                # HOLDERS ARE CHECKED FIRST, and a holder refuses regardless of
                # any error reported alongside it — an incomplete scan that DID
                # see a handle is still conclusive about that handle.
                #
                # Attempts are sized against a measured failure rate, not
                # picked: a single scan refused ~1 in 10 times on an idle box,
                # and a 3-attempt bound still failed during a full test suite
                # where subprocess churn is heavy. 5 leaves a residual that is
                # rare enough to be acceptable for a supplementary guard, and
                # the cost is ~1s per retry, only on the failing path.
                # Scan-mode seam. Default `auto` borrows the same authority as
                # before; the other modes exist so a test can drive a branch
                # explicitly instead of inheriting the host's sudoers (a suite
                # gated on the host's privilege environment passes where sudo
                # exists and silently stops exercising the guard where it does
                # not), and so an operator who has established a verified
                # offline boundary by other means can say so out loud rather
                # than being refused.
                #   auto  — uid 0, else `sudo -n`, else refuse (legacy behaviour)
                #   plain — unprivileged scan; refuses when the scan REPORTS an
                #           error, and refuses outright where procfs is mounted
                #           with hidepid (where it cannot see every PID at all)
                #   sudo  — require `sudo -n`; refuse if unavailable
                #   none  — skip the scan; AUTHORITATIVE-BOUNDARY ASSUMED
                _HOLDER_SCAN_MODE="${GENESIS_RESTORE_HOLDER_SCAN:-auto}"
                _HOLDER_ATTEMPTS=5
                _HOLDER_ATTEMPT=0
                _HOLDER_OUT=""
                _HOLDER_RC=1
                # /proc/<pid>/fd symlinks name the RESOLVED target (with
                # " (deleted)" appended once the file is unlinked), and -lname
                # matches its operand as a GLOB against that text. Three
                # consequences, each a reviewed defect in the prefix pattern
                # "$DB_FILE*" this replaces: a symlinked component in DB_FILE
                # never matches the resolved link text (the guard goes blind); a
                # glob metacharacter in the path matches the wrong files; and
                # the prefix also matched this script's own
                # .pre-restore.<epoch> safety copies, so a forensic tool
                # holding one refused a restore that copy cannot affect. Match
                # the RESOLVED path, glob-escaped, against exactly the live
                # artifacts — main, -wal, -shm — each also in its " (deleted)"
                # form, so an unlinked-but-still-open handle (the shape the
                # 2026-09-18 incident actually had) still refuses.
                _DB_SCAN_REAL=$(readlink -f -- "$DB_FILE" 2>/dev/null) \
                    || _DB_SCAN_REAL="$DB_FILE"
                _DB_SCAN_PAT=$(printf '%s' "$_DB_SCAN_REAL" | sed 's/[][\\*?]/\\&/g')
                if [ "$_HOLDER_SCAN_MODE" = "none" ]; then
                    # `log`, not `warn`: warn() appends to _FAILURES, which makes
                    # the whole restore exit non-zero. Skipping the scan is an
                    # explicit operator choice, not a failure of the run.
                    log "SQLite: live-handle scan SKIPPED (GENESIS_RESTORE_HOLDER_SCAN=none). Sound only when exclusion is established by other means (a verified offline boundary); this scan is a supplementary guard, never exclusion."
                    _HOLDER_RC=0
                    _HOLDER_ATTEMPT=0
                fi
                while [ "$_HOLDER_SCAN_MODE" != "none" ] \
                    && [ "$_HOLDER_ATTEMPT" -lt "$_HOLDER_ATTEMPTS" ]; do
                    _HOLDER_ATTEMPT=$((_HOLDER_ATTEMPT + 1))
                    _HOLDER_OUT=""
                    _HOLDER_RC=0
                    case "$_HOLDER_SCAN_MODE" in
                    plain)
                        # An unprivileged glob silently OMITS hidepid-hidden PID
                        # directories, and find then exits 0 over the visible
                        # subset — so "no error" is NOT "complete visibility" and
                        # the guard would pass with a holder it cannot see. Under
                        # hidepid this mode cannot deliver what it claims, so it
                        # refuses rather than returning a clean-looking result.
                        # Match the OPTION, never an enumerated value list:
                        # `hidepid=[12]` missed `hidepid=4` and the symbolic
                        # spellings (`noaccess`, `invisible`, `ptraceable`) the
                        # 5.8+ multi-instance procfs work introduced. Anything
                        # not explicitly 0/off refuses — same RULE as
                        # scripts/check_cc_running_versions.sh, which already
                        # learned this closed-set-of-values mistake. One
                        # deliberate divergence from its regex: only the LAST
                        # /proc mount line is evaluated, because /proc/mounts
                        # lists overmounts in order and an any-line match lets a
                        # stale `hidepid=off` entry beneath the effective
                        # hidepid mount stand the refusal down (measured in
                        # review; the mirror still has that hole — tracked as a
                        # follow-up issue).
                        _HP_LINE=""
                        _HP_LINE=$(grep -E '(^| )/proc proc ' /proc/mounts 2>/dev/null | tail -n 1) \
                            || _HP_LINE=""
                        if printf '%s' "$_HP_LINE" | grep -qE '(,| )hidepid=' \
                            && ! printf '%s' "$_HP_LINE" | grep -qE '(,| )hidepid=(0|off)(,| )'; then
                            _HOLDER_RC=2
                        else
                            _HOLDER_OUT=$(find /proc/[0-9]*/fd \( \
                                -lname "$_DB_SCAN_PAT" -o -lname "$_DB_SCAN_PAT (deleted)" \
                                -o -lname "$_DB_SCAN_PAT-wal" -o -lname "$_DB_SCAN_PAT-wal (deleted)" \
                                -o -lname "$_DB_SCAN_PAT-shm" -o -lname "$_DB_SCAN_PAT-shm (deleted)" \
                                -o -lname "$_DB_SCAN_PAT-journal" -o -lname "$_DB_SCAN_PAT-journal (deleted)" \
                                \) -print 2>/dev/null) \
                                || _HOLDER_RC=$?
                        fi
                        ;;
                    sudo)
                        # No `sudo -n true` pre-probe: sudo authorization is
                        # COMMAND-specific, so a least-privilege sudoers rule
                        # granting exactly the scan command below fails a `true`
                        # probe and the restore refused with precisely the
                        # authority it needed. The scan itself is the probe —
                        # an unauthorized sudo makes it exit non-zero, which is
                        # already the refusal path. Its stderr is suppressed so
                        # a persistent authorization failure does not print a
                        # password prompt error once per retry; the die message
                        # names the sudoers requirement instead.
                        #
                        # The glob MUST expand inside the privileged shell.
                        # `sudo find /proc/[0-9]*/fd ...` expands the bracket
                        # in the CALLER, before sudo starts — so under
                        # procfs `hidepid=2` the hidden PID directories are
                        # absent from find's operands, find succeeds over the
                        # visible subset, and the guard passes while an
                        # unseen holder exists. That is a fail-open in the
                        # exact direction this guard exists to prevent.
                        if command -v sudo >/dev/null 2>&1; then
                            _HOLDER_OUT=$(sudo -n sh -c \
                                'find /proc/[0-9]*/fd \( -lname "$1" -o -lname "$1 (deleted)" -o -lname "$1-wal" -o -lname "$1-wal (deleted)" -o -lname "$1-shm" -o -lname "$1-shm (deleted)" -o -lname "$1-journal" -o -lname "$1-journal (deleted)" \) -print 2>/dev/null' \
                                _ "$_DB_SCAN_PAT" 2>/dev/null) || _HOLDER_RC=$?
                        else
                            _HOLDER_RC=2
                        fi
                        ;;
                    auto)
                        if [ "$(id -u)" -eq 0 ]; then
                            _HOLDER_OUT=$(find /proc/[0-9]*/fd \( \
                                -lname "$_DB_SCAN_PAT" -o -lname "$_DB_SCAN_PAT (deleted)" \
                                -o -lname "$_DB_SCAN_PAT-wal" -o -lname "$_DB_SCAN_PAT-wal (deleted)" \
                                -o -lname "$_DB_SCAN_PAT-shm" -o -lname "$_DB_SCAN_PAT-shm (deleted)" \
                                -o -lname "$_DB_SCAN_PAT-journal" -o -lname "$_DB_SCAN_PAT-journal (deleted)" \
                                \) -print 2>/dev/null) \
                                || _HOLDER_RC=$?
                        elif command -v sudo >/dev/null 2>&1; then
                            # Glob inside the privileged shell — see the `sudo`
                            # branch above: expanding it in the caller omits
                            # hidepid-hidden PIDs and turns the guard fail-open.
                            # And no `sudo -n true` pre-probe, for the same
                            # reason as that branch: authorization is command-
                            # specific, so the scan itself is the probe. An
                            # unauthorized sudo exits non-zero here, exhausts
                            # the bounded retry loop, and refuses — the same
                            # terminal state the old pre-probe reached, without
                            # rejecting a least-privilege sudoers rule that
                            # grants exactly this scan.
                            _HOLDER_OUT=$(sudo -n sh -c \
                                'find /proc/[0-9]*/fd \( -lname "$1" -o -lname "$1 (deleted)" -o -lname "$1-wal" -o -lname "$1-wal (deleted)" -o -lname "$1-shm" -o -lname "$1-shm (deleted)" -o -lname "$1-journal" -o -lname "$1-journal (deleted)" \) -print 2>/dev/null' \
                                _ "$_DB_SCAN_PAT" 2>/dev/null) || _HOLDER_RC=$?
                        else
                            # No uid that can see every /proc/<pid>/fd, and no
                            # non-interactive elevation to borrow one. Retrying
                            # cannot fix this, but the retry loop is bounded and
                            # this branch simply exhausts it and refuses.
                            _HOLDER_RC=2
                        fi
                        ;;
                    *)
                        die "unknown GENESIS_RESTORE_HOLDER_SCAN='${_HOLDER_SCAN_MODE}' (expected auto|plain|sudo|none) — quarantine retained"
                        ;;
                    esac
                    if [ -n "$_HOLDER_OUT" ] || [ "$_HOLDER_RC" -eq 0 ]; then
                        break
                    fi
                    [ "$_HOLDER_ATTEMPT" -lt "$_HOLDER_ATTEMPTS" ] && sleep 1
                done
                if [ -n "$_HOLDER_OUT" ]; then
                    die "SQLite database still has open process handles after server stop — quarantine retained:
${_HOLDER_OUT}"
                fi
                if [ "$_HOLDER_RC" -ne 0 ]; then
                    die "SQLite holder inspection could NOT be completed conclusively after ${_HOLDER_ATTEMPT} attempt(s) (last rc=${_HOLDER_RC}) — refusing rather than assuming no holder exists. An unreadable /proc/<pid>/fd is an UNKNOWN holder, not an absent one. Resolve visibility (run this restore as a uid that can read every /proc/<pid>/fd, or grant non-interactive sudo for the scan — the privileged command is a \`sh -c 'find /proc/[0-9]*/fd ...'\` wrapper, so a sudoers rule must permit that sh invocation, not just \`find\`) or establish a verified offline boundary, then re-run. This scan is a supplementary guard, NOT exclusion: it cannot by itself prevent a new holder appearing between inspection and replacement. Quarantine retained."
                fi

                # `mv SOURCE DIR` moves the source INSIDE a directory and exits
                # 0, so a DB_FILE that resolves to a directory would swallow the
                # staged database, report a successful swap, and fail only at
                # final verification — with the staged file stranded inside the
                # directory. A directory here is a misconfiguration, never a
                # database; refuse before touching anything.
                if [ -d "$DB_FILE" ]; then
                    die "DB_FILE '$DB_FILE' is a directory — a rename onto it would move the staged database INSIDE it and report success. Fix the path before restoring. Quarantine retained."
                fi
                sync -f "$_DB_STAGE"
                _PRE_RESTORE=""
                _MOVED_WAL=false
                _MOVED_SHM=false
                _REMOVED_WAL=false
                _REMOVED_SHM=false
                if [ -f "$DB_FILE" ]; then
                    _PRE_RESTORE="${DB_FILE}.pre-restore.$(date +%s)"
                    # Hard-link the quiesced main file so DB_FILE remains valid
                    # until the candidate's single atomic rename.
                    ln "$DB_FILE" "$_PRE_RESTORE" \
                        || die "could not preserve pre-restore database — quarantine retained"
                fi
                # The sidecars are cleared REGARDLESS of whether a pre-restore
                # copy was taken. This is not a detail: a stale WAL surviving the
                # rename REPLAYS onto the restored database, replacing its pages
                # with the old database's — and it does so SILENTLY, because the
                # result is self-consistent, so the post-install integrity check
                # passes and the restore reports success. Sharing the
                # `[ -f "$DB_FILE" ]` guard above would skip this whole block
                # exactly when the main file is absent or is not a regular file,
                # which is the case that needs it most.
                #
                # With somewhere to move them to, they are RENAMED ASIDE:
                # a same-directory rename is atomic and preserves bytes exactly,
                # so the failure path needs no copy and no verification, and a
                # copy killed mid-write (measured: 1024 of 64189 bytes) can no
                # longer leave a TRUNCATED sidecar at the live path. With no
                # pre-restore copy there is nowhere to move them, and removing
                # them is the only way to stop the replay.
                for _sidecar in wal shm; do
                    # "Any pathname present", not "a regular file": `-f` is FALSE
                    # for a dangling symlink and for a directory, so a `-f` guard
                    # silently skips them where the base's unconditional `rm -f`
                    # cleared whatever was there. A left-behind dangling `-wal`
                    # symlink is not inert — SQLite cannot create the sidecar
                    # through a dangling target, so the restored service fails to
                    # open for writes while the read-only final check passes.
                    if [ ! -e "$DB_FILE-$_sidecar" ] && [ ! -L "$DB_FILE-$_sidecar" ]; then
                        continue
                    fi
                    if [ -n "$_PRE_RESTORE" ]; then
                        # A failed move must not exit before rolling back the ones
                        # already moved: the live main DB would be left present
                        # with its WAL/SHM gone — the de-fanged state this block
                        # exists to prevent, and the same class as the original
                        # defect, reintroduced in a different phase. A same-
                        # directory mv is a rename, so it either moved or it did
                        # not; there is no partial state to reason about.
                        if ! mv "$DB_FILE-$_sidecar" "${_PRE_RESTORE}-${_sidecar}" 2>/dev/null; then
                            # Say what actually happened: when the FIRST move is
                            # the one that failed, nothing was moved and nothing
                            # was "moved back" — a message claiming a rollback
                            # ran would misstate the on-disk state to the
                            # operator reading it mid-incident.
                            if ! $_MOVED_WAL && ! $_MOVED_SHM; then
                                die "could not move the live ${_sidecar} aside — nothing had been moved before it, so the live database and its sidecars are as they were${_PRE_RESTORE:+ (pre-restore hard link at ${_PRE_RESTORE} retained)}. Quarantine retained."
                            fi
                            _ROLLBACK_OK=true
                            if $_MOVED_WAL; then
                                mv "${_PRE_RESTORE}-wal" "$DB_FILE-wal" 2>/dev/null \
                                    || _ROLLBACK_OK=false
                            fi
                            if $_MOVED_SHM; then
                                mv "${_PRE_RESTORE}-shm" "$DB_FILE-shm" 2>/dev/null \
                                    || _ROLLBACK_OK=false
                            fi
                            if $_ROLLBACK_OK; then
                                die "could not move the live ${_sidecar} aside — the sidecars moved before it were moved back, so the live database is as it was. Quarantine retained."
                            fi
                            die "could not move the live ${_sidecar} aside AND a previously moved sidecar could not be moved back — the live DB is missing its WAL and/or SHM. Recover from ${_PRE_RESTORE}* before retrying. Quarantine retained."
                        fi
                        # Record the ACTION, not whether the destination now exists:
                        # a stale artifact left at that path by an earlier run that
                        # shared the same epoch second would otherwise read as "we
                        # moved this one" and be moved back in its place.
                        case "$_sidecar" in
                        wal) _MOVED_WAL=true ;;
                        shm) _MOVED_SHM=true ;;
                        esac
                    else
                        rm -f "$DB_FILE-$_sidecar" \
                            || die "could not remove the stale ${_sidecar} — quarantine retained"
                        case "$_sidecar" in
                        wal) _REMOVED_WAL=true ;;
                        shm) _REMOVED_SHM=true ;;
                        esac
                    fi
                done
                if [ -n "$_PRE_RESTORE" ]; then
                    _kept="DB"
                    $_MOVED_WAL && _kept="${_kept}, WAL"
                    $_MOVED_SHM && _kept="${_kept}, SHM"
                    log "SQLite: preserved raw pre-restore artifacts (${_kept}) → $_PRE_RESTORE*"
                fi
                if $_REMOVED_WAL || $_REMOVED_SHM; then
                    log "SQLite: no pre-restore main database (absent or not a regular file) — stale sidecars REMOVED, not moved aside, so a failed swap cannot move them back"
                fi
                # The sidecars were moved aside above, so the rename is the only
                # remaining mutation. On failure each sidecar that was moved is
                # moved BACK — a same-directory rename preserves bytes exactly,
                # so there is nothing to copy and nothing to verify. Tracking is
                # per-sidecar, so "there was nothing to restore" can never be
                # reported as "restored and verified".
                if ! mv "$_DB_STAGE" "$DB_FILE"; then
                    _TRIO_OK=true
                    if $_MOVED_WAL; then
                        mv "${_PRE_RESTORE}-wal" "$DB_FILE-wal" 2>/dev/null || _TRIO_OK=false
                    fi
                    if $_MOVED_SHM; then
                        mv "${_PRE_RESTORE}-shm" "$DB_FILE-shm" 2>/dev/null || _TRIO_OK=false
                    fi
                    if ! $_TRIO_OK; then
                        die "SQLite atomic replacement failed AND a sidecar could not be moved back — the live DB is missing its WAL and/or SHM. Recover from ${_PRE_RESTORE:-<no pre-restore copy was taken>} before retrying. Quarantine retained."
                    fi
                    if $_MOVED_WAL || $_MOVED_SHM; then
                        die "SQLite atomic replacement failed; the live DB and its sidecars were moved back into place unchanged — the live database is as it was. Quarantine retained."
                    fi
                    # Branch on what was RECORDED, not on the negation of the other
                    # pair: `!(MOVED_WAL || MOVED_SHM)` does not imply there was no
                    # pre-restore copy — a copy with no sidecars present leaves both
                    # flags false, and that is the ordinary clean-shutdown shape.
                    if $_REMOVED_WAL || $_REMOVED_SHM; then
                        die "SQLite atomic replacement failed; there was no pre-restore copy, so the live -wal/-shm were REMOVED and cannot be restored. The live main database is as it was (absent or not a regular file) and now has no sidecars. Quarantine retained."
                    fi
                    die "SQLite atomic replacement failed; nothing was moved aside and nothing was removed, so the live database and its sidecars are as they were${_PRE_RESTORE:+ (pre-restore copy at ${_PRE_RESTORE})}. Quarantine retained."
                fi
                _DB_STAGE=""
                sync -f "$DB_FILE"
                sync -f "$(dirname "$DB_FILE")"
                _FINAL_CHECK_OUTPUT=""
                if ! _FINAL_CHECK_OUTPUT=$( \
                    PYTHONPATH="$_SCRIPT_DIR/../src" python3 -m genesis.db.integrity check \
                        "$DB_FILE" --source restore-complete --quarantine-on-failure 2>&1
                ); then
                    # Explicit corruption already produced a marker. Operational
                    # or otherwise indeterminate failure deliberately did not;
                    # fence the installed inode without mislabelling it corrupt.
                    if ! PYTHONPATH="$_SCRIPT_DIR/../src" python3 -c '
import sys
from genesis.db.integrity import database_is_quarantined
raise SystemExit(0 if database_is_quarantined(sys.argv[1]) else 1)
' "$DB_FILE"; then
                        PYTHONPATH="$_SCRIPT_DIR/../src" python3 -m genesis.db.integrity mark \
                            "$DB_FILE" --source restore-final-verification-incomplete \
                            --detail "${_FINAL_CHECK_OUTPUT:-final integrity check failed without detail}" \
                            >/dev/null \
                            || die "installed database final verification failed and durable fence could not be established"
                    fi
                    die "installed database failed final verification — quarantine retained"
                fi
                _SQLITE_RESTORED=true
                log "SQLite: restored and verified → $DB_FILE"
            else
                die "SQLite: dump payload is empty — live database left untouched"
            fi
            rm -f "$_SQL_TMP"
        else
            log "SQLite: skipped (user declined)"
        fi
    fi
else
    log "SQLite: no backup payload found (neither genesis.sql.gpg nor genesis.sql)"
fi

if $DATABASE_ONLY; then
    if $DRY_RUN; then
        _SUCCESS=true
        log "Database-only restore dry-run complete"
        exit 0
    fi
    $_SQLITE_RESTORED || die "database-only restore did not install a database"
    if [ ${#_FAILURES[@]} -ne 0 ]; then
        exit 1
    fi
    _SUCCESS=true
    log "Database-only restore complete; genesis-server remains stopped for operator verification"
    exit 0
fi

# ── 2. Qdrant ────────────────────────────────────────────────────────
log "--- Qdrant ---"
if [ -d "$BACKUP_DIR/data/qdrant" ]; then
    # Verify Qdrant is reachable before we try anything.
    if ! curl -sf "$QDRANT_URL/" >/dev/null; then
        warn "Qdrant at $QDRANT_URL not reachable — skipping collection restore"
    else
        # Build a dedup'd collection → source map. When both .snapshot and
        # .snapshot.gpg exist for the same collection, prefer the encrypted
        # form (the plaintext is stale from a pre-encryption backup).
        declare -A _SNAPSHOTS
        while IFS= read -r -d '' snap; do
            name=$(basename "$snap")
            case "$name" in
                *.snapshot.gpg) coll="${name%.snapshot.gpg}" ;;
                *.snapshot)     coll="${name%.snapshot}" ;;
                *) continue ;;
            esac
            existing="${_SNAPSHOTS[$coll]:-}"
            if [ -z "$existing" ] || [[ "$snap" == *.gpg ]]; then
                _SNAPSHOTS[$coll]="$snap"
            fi
        done < <(find "$BACKUP_DIR/data/qdrant" -maxdepth 1 \
            \( -name '*.snapshot' -o -name '*.snapshot.gpg' \) -print0 2>/dev/null)

        for coll in "${!_SNAPSHOTS[@]}"; do
            snap="${_SNAPSHOTS[$coll]}"
            # If the collection already exists with points, don't clobber.
            existing_count=$(curl -sf "$QDRANT_URL/collections/$coll" 2>/dev/null \
                | python3 -c "import sys,json;d=json.load(sys.stdin);print(d.get('result',{}).get('points_count',0))" 2>/dev/null \
                || echo "0")
            if [ "${existing_count:-0}" -gt 0 ] && ! $FORCE; then
                log "Qdrant: '$coll' has $existing_count points — skipping (use --force)"
                continue
            fi
            if $DRY_RUN; then
                log "Qdrant: would upload $(basename "$snap") → collection '$coll'"
                _QDRANT_RESTORED=$(( _QDRANT_RESTORED + 1 ))
                continue
            fi
            if ! confirm "Restore Qdrant collection '$coll' (this will recreate it)?"; then
                log "Qdrant: '$coll' skipped (user declined)"
                continue
            fi

            # Decrypt to tempfile if encrypted — curl -F needs a real fs path.
            upload_src="$snap"
            _QDRANT_TMP=""
            if [[ "$snap" == *.gpg ]]; then
                if [ -z "$_BACKUP_PASSPHRASE" ]; then
                    warn "Qdrant: '$coll' is encrypted but GENESIS_BACKUP_PASSPHRASE unset — skipping"
                    continue
                fi
                _QDRANT_TMP=$(mktemp -p "$GENESIS_BIG_TMP" --suffix=.snapshot)  # large — keep off cc-tmp/RAM
                if ! decrypt_file "$snap" "$_QDRANT_TMP"; then
                    warn "Qdrant: decrypt failed for '$coll'"
                    rm -f "$_QDRANT_TMP"
                    continue
                fi
                upload_src="$_QDRANT_TMP"
            fi

            log "Qdrant: uploading '$coll' snapshot..."
            resp=$(curl -sf -X POST "$QDRANT_URL/collections/$coll/snapshots/upload?priority=snapshot" \
                -F "snapshot=@$upload_src" 2>/dev/null) || {
                warn "Qdrant: upload failed for '$coll'"
                [ -n "$_QDRANT_TMP" ] && rm -f "$_QDRANT_TMP"
                continue
            }
            [ -n "$_QDRANT_TMP" ] && rm -f "$_QDRANT_TMP"

            ok=$(echo "$resp" | python3 -c "import sys,json;print(json.load(sys.stdin).get('result',False))" 2>/dev/null || echo false)
            if [ "$ok" = "True" ]; then
                _QDRANT_RESTORED=$(( _QDRANT_RESTORED + 1 ))
                post_count=$(curl -sf "$QDRANT_URL/collections/$coll" \
                    | python3 -c "import sys,json;print(json.load(sys.stdin)['result']['points_count'])" 2>/dev/null || echo "?")
                log "Qdrant: '$coll' restored ($post_count points)"
            else
                warn "Qdrant: upload returned non-ok for '$coll': $resp"
            fi
        done
    fi
else
    log "Qdrant: no snapshots in backup"
fi

# ── 3. CC transcripts ────────────────────────────────────────────────
log "--- Transcripts ---"
if [ -d "$BACKUP_DIR/transcripts" ]; then
    _v2_flags=("${_TRANSCRIPT_PREFERENCES[@]}")
    $FORCE && _v2_flags+=(--force)
    $DRY_RUN && _v2_flags+=(--dry-run)
    if $_TRANSCRIPTS_FROM_SNAPSHOT; then
        _selected_transcripts=$(mktemp -p "$GENESIS_BIG_TMP" selected-transcripts.XXXXXX)
        printf '%s' "$_TRANSCRIPTS_PULLED" >"$_selected_transcripts"
        _v2_flags+=(--selected "$_selected_transcripts")
    fi
    _v2_rc=0
    _v2_count=$(printf '%s' "$_BACKUP_PASSPHRASE" | python3 "$_SCRIPT_DIR/lib/transcript_archive.py" restore-set \
        "$BACKUP_DIR/transcripts" --root "$HOME/.claude/projects" "--project=$_CC_PROJECT_ID" \
        --scratch "$GENESIS_BIG_TMP" "${_v2_flags[@]}") || _v2_rc=$?
    [[ "$_v2_count" =~ ^[0-9]+$ ]] && _TRANSCRIPT_RESTORED=$_v2_count
    [ "$_v2_rc" -eq 0 ] || warn "transcript restore incomplete (invalid captures or unresolved freshness)"
    rm -f "${_selected_transcripts:-}"
    log "Transcripts: $_TRANSCRIPT_RESTORED restored"
else
    log "Transcripts: no backup directory"
fi

# ── 4. Auto-memory ───────────────────────────────────────────────────
log "--- Memory ---"
if [ -d "$BACKUP_DIR/memory" ]; then
    mkdir -p "$MEMORY_DIR"
    while IFS= read -r -d '' src; do
        rel="${src#$BACKUP_DIR/memory/}"
        dst_rel="${rel%.gpg}"
        dst="$MEMORY_DIR/$dst_rel"
        if { [ -e "$dst" ] || [ -L "$dst" ]; } && ! $FORCE; then
            log "Memory: existing $dst_rel kept (use --force to replace)"
            continue
        fi
        if $DRY_RUN; then
            log "Memory: would restore $rel → $dst"
            _MEMORY_RESTORED=$(( _MEMORY_RESTORED + 1 ))
            continue
        fi
        mkdir -p "$(dirname "$dst")"
        if [[ "$src" == *.gpg ]]; then
            decrypt_file "$src" "$dst" || { warn "memory decrypt failed: $rel"; continue; }
        else
            cp "$src" "$dst"
        fi
        _MEMORY_RESTORED=$(( _MEMORY_RESTORED + 1 ))
    done < <(find "$BACKUP_DIR/memory" -type f -print0 2>/dev/null)
    log "Memory: $_MEMORY_RESTORED restored"
else
    log "Memory: no backup directory"
fi

# ── 4b. Eval golden sets ─────────────────────────────────────────────
log "--- Eval golden sets ---"
if [ -d "$BACKUP_DIR/eval" ]; then
    _EVAL_TARGET="$HOME/.genesis/eval"
    mkdir -p "$_EVAL_TARGET"
    while IFS= read -r -d '' src; do
        rel="${src#"$BACKUP_DIR"/eval/}"
        dst_rel="${rel%.gpg}"
        dst="$_EVAL_TARGET/$dst_rel"
        if { [ -e "$dst" ] || [ -L "$dst" ]; } && ! $FORCE; then
            log "Eval: existing $dst_rel kept (use --force to replace)"
            continue
        fi
        if $DRY_RUN; then
            log "Eval: would restore $rel → $dst"
            _EVAL_RESTORED=$(( _EVAL_RESTORED + 1 ))
            continue
        fi
        mkdir -p "$(dirname "$dst")"
        if [[ "$src" == *.gpg ]]; then
            decrypt_file "$src" "$dst" || { warn "eval decrypt failed: $rel"; continue; }
        else
            cp "$src" "$dst"
        fi
        _EVAL_RESTORED=$(( _EVAL_RESTORED + 1 ))
    done < <(find "$BACKUP_DIR/eval" -type f -print0 2>/dev/null)
    log "Eval golden sets: $_EVAL_RESTORED restored"
else
    log "Eval golden sets: no backup directory"
fi

# ── 4d. Per-install identity files ───────────────────────────────────
# USER.md, the seeded SOUL.md/VOICE.md copies and the <stem>.local.md layers
# (backup §6e). A name is restored only when it is a .local.md or its .example
# ships in this checkout, so a file the repo still ships as tracked is never
# overwritten. A copy byte-identical to its .example is a fresh seed, not an edit,
# so the backup replaces it whichever ran first on a rebuilt box.
log "--- Identity files ---"
if [ -d "$BACKUP_DIR/identity" ]; then
    _IDENTITY_TARGET="$GENESIS_DIR/src/genesis/identity"
    _IDENTITY_STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
    if [ -L "$_IDENTITY_TARGET" ]; then
        warn "identity files: $_IDENTITY_TARGET is a symlink; not restored through it"
    elif [ ! -d "$_IDENTITY_TARGET" ]; then
        warn "identity files: $_IDENTITY_TARGET is missing (clone the repo first); not restored"
    else
        while IFS= read -r -d '' src; do
            name="${src##*/}"
            name="${name%.gpg}"
            dst="$_IDENTITY_TARGET/$name"
            case "$name" in
                *.local.md) ;;
                USER.md|SOUL.md|VOICE.md)
                    if [ ! -f "$dst.example" ]; then
                        log "Identity: $name ships tracked in this checkout; the repo copy wins"
                        continue
                    fi ;;
                *) warn "identity files: unexpected payload $name; skipped"; continue ;;
            esac
            # Second line of defence: a file git tracks here is the repo's, whatever
            # the layout says (a git error, e.g. no repository, leaves the rule above).
            if git --literal-pathspecs -C "$GENESIS_DIR" ls-files --error-unmatch -- "src/genesis/identity/$name" >/dev/null 2>&1; then
                log "Identity: $name is tracked in this checkout; the repo copy wins"
                continue
            fi
            # Freshness cannot be read from mtimes: a downloaded or freshly cloned
            # copy carries its transfer time. So a local file that is neither absent
            # nor a fresh seed (byte-identical to its .example) is kept unless
            # --force, and --force keeps a copy of it before replacing it.
            if [ -f "$dst" ] && ! cmp -s -- "$dst" "$dst.example"; then
                if ! $FORCE; then
                    log "Identity: $name is already here and is not a fresh seed; kept (--force replaces it, keeping a copy)"
                    _IDENTITY_KEPT=$(( _IDENTITY_KEPT + 1 ))
                    continue
                fi
                _identity_aside="$(_backup_core_home)/restore-displaced/$_IDENTITY_STAMP"
                if $DRY_RUN; then
                    log "Identity: would move the local $name aside to $_identity_aside/$name"
                else
                    if ! { mkdir -p -- "$_identity_aside" && cp -p -- "$dst" "$_identity_aside/$name"; }; then
                        warn "identity files: could not keep a copy of $name; not replaced"
                        continue
                    fi
                    log "Identity: the replaced $name is kept at $_identity_aside/$name"
                fi
            fi
            if $DRY_RUN; then
                log "Identity: would restore $name → $dst"
                _IDENTITY_RESTORED=$(( _IDENTITY_RESTORED + 1 ))
                continue
            fi
            decrypt_file "$src" "$dst" || { warn "identity decrypt failed: $name"; continue; }
            _IDENTITY_RESTORED=$(( _IDENTITY_RESTORED + 1 ))
        done < <(find "$BACKUP_DIR/identity" -maxdepth 1 -type f -name '*.gpg' -print0 2>/dev/null)
        log "Identity files: $_IDENTITY_RESTORED restored"
    fi
else
    log "Identity files: no backup directory"
fi

# ── 4e. User config directory ────────────────────────────────────────
# ~/.genesis/config (backup §6g): the settings overlays and the other files this
# install set for itself. Copies are flat, `__` standing for `/`. Every decoded
# segment is checked, and no parent on the way may be a symlink, so a payload name
# can never write outside the directory. Existing local files are kept unless --force.
log "--- User config ---"
if [ -d "$BACKUP_DIR/user_config" ]; then
    _UCFG_TARGET="$HOME/.genesis/config"
    _UCFG_STAMP="${_IDENTITY_STAMP:-$(date -u +%Y%m%dT%H%M%SZ)}"
    if [ -L "$_UCFG_TARGET" ]; then
        warn "user config: $_UCFG_TARGET is a symlink; not restored through it"
    else
        # Nothing is pruned (backup §6g), so a path that turned from a file into a
        # directory, or back, leaves copies of both layouts. Restoring deepest first
        # lets the directory layout land; the other side is then a layout conflict,
        # skipped and counted as kept, and both copies stay in the backup. This
        # favours the directory (the layout code creates: modules/,
        # research-profiles/, reflection/); it does not know which side is newer.
        _ucfg_by_depth() {
            local f n d
            while IFS= read -r -d '' f; do
                n="${f##*/}"
                d="${n//__/}"
                printf '%06d\t%s\0' "$(( (${#n} - ${#d}) / 2 ))" "$f"
            done < <(find "$BACKUP_DIR/user_config" -maxdepth 1 -type f -name '*.gpg' -print0 2>/dev/null)
        }
        # A dry run creates nothing, so the directories a real run would make are
        # recorded here and treated as present: the preview reports the same
        # conflicts the real run meets.
        declare -A _ucfg_planned=()
        while IFS= read -r -d '' src; do
            src="${src#*$'\t'}"
            name="${src##*/}"
            _stem="${name%.gpg}"
            rel="${_stem//__//}"
            _ucfg_bad=false
            # A control byte (a newline would end `read` below early, so only part of
            # the name would be checked), or a '_' beside a '/' (a path the backup
            # never writes, since it would not decode back to itself), is refused first.
            case "$rel" in ''|*[[:cntrl:]]*|/*|*/|*_/*|*/_*) _ucfg_bad=true ;; esac
            _ucfg_parts=()
            $_ucfg_bad || IFS='/' read -r -a _ucfg_parts <<< "$rel"
            for _seg in "${_ucfg_parts[@]}"; do
                case "$_seg" in ''|.|..) _ucfg_bad=true ;; esac
            done
            case "$rel" in genesis.yaml|watchgod.conf|serena-shared.json|codebase-managed.json|codebase-managed.json.*|genesis.malformed-*|*.bak-*|*.tmp) _ucfg_bad=true ;; esac
            # Containment, checked on the resolved path as well as on the segments.
            case "$(realpath -m -- "$_UCFG_TARGET/$rel")/" in
                "$(realpath -m -- "$_UCFG_TARGET")"/?*) ;;
                *) _ucfg_bad=true ;;
            esac
            if $_ucfg_bad; then
                warn "user config: unexpected payload $(printf '%q' "$name"); skipped"
                continue
            fi
            dst="$_UCFG_TARGET/$rel"
            _ucfg_dir="$_UCFG_TARGET"
            _ucfg_file_in_way=false
            for _seg in "${_ucfg_parts[@]:0:${#_ucfg_parts[@]}-1}"; do
                _ucfg_dir="$_ucfg_dir/$_seg"
                if [ -L "$_ucfg_dir" ]; then
                    _ucfg_bad=true
                elif [ -e "$_ucfg_dir" ] && [ ! -d "$_ucfg_dir" ]; then
                    _ucfg_file_in_way=true
                fi
            done
            # A symlink on the way could lead the write outside the directory.
            if $_ucfg_bad || [ -L "$dst" ]; then
                warn "user config: $rel runs through a symlink; skipped"
                continue
            fi
            # The other layout of the same path is here: a layout conflict, not a
            # failure. The copy stays in the backup.
            if $_ucfg_file_in_way || [ -d "$dst" ] || [ -n "${_ucfg_planned[$rel]:-}" ]; then
                log "User config: $rel conflicts with the file or directory already at its path; kept as it is (both layouts stay in the backup)"
                _USER_CONFIG_KEPT=$(( _USER_CONFIG_KEPT + 1 ))
                continue
            fi
            # Freshness cannot be read from mtimes (a downloaded or cloned copy carries
            # its transfer time), so a file already here is kept unless --force, which
            # keeps a copy of it first. A fresh box holds only the files the section
            # never restores (watchgod.conf, serena-shared.json, genesis.yaml).
            if [ -f "$dst" ]; then
                if ! $FORCE; then
                    log "User config: $rel is already here; kept (--force replaces it, keeping a copy)"
                    _USER_CONFIG_KEPT=$(( _USER_CONFIG_KEPT + 1 ))
                    continue
                fi
                _ucfg_aside="$(_backup_core_home)/restore-displaced/$_UCFG_STAMP/config"
                if $DRY_RUN; then
                    log "User config: would move the local $rel aside to $_ucfg_aside/$rel"
                elif ! { mkdir -p -- "$(dirname "$_ucfg_aside/$rel")" && cp -p -- "$dst" "$_ucfg_aside/$rel"; }; then
                    warn "user config: could not keep a copy of $rel; not replaced"
                    continue
                else
                    log "User config: the replaced $rel is kept at $_ucfg_aside/$rel"
                fi
            fi
            if $DRY_RUN; then
                log "User config: would restore $rel → $dst"
                _USER_CONFIG_RESTORED=$(( _USER_CONFIG_RESTORED + 1 ))
                _ucfg_p="$(dirname -- "$rel")"
                while [ "$_ucfg_p" != "." ] && [ "$_ucfg_p" != "/" ]; do
                    _ucfg_planned[$_ucfg_p]=1
                    _ucfg_p="$(dirname -- "$_ucfg_p")"
                done
                continue
            fi
            mkdir -p "$(dirname "$dst")" || { warn "user config: cannot create the directory for $rel"; continue; }
            decrypt_file "$src" "$dst" || { warn "user config decrypt failed: $rel"; continue; }
            _USER_CONFIG_RESTORED=$(( _USER_CONFIG_RESTORED + 1 ))
        done < <(_ucfg_by_depth | sort -z -t $'\t' -k1,1r -k2,2)
        log "User config: $_USER_CONFIG_RESTORED restored"
    fi
else
    log "User config: no backup directory"
fi

# ── 4h. User-level Claude Code config (backup.sh §6h) ────────────────
# ~/.claude (CLAUDE.md, install-local skills, hookify/hooks/personas and
# history.jsonl). Copies keep their path relative to ~/.claude, so
# claude_backup/skills/<name>/references/x.md.gpg restores to that same
# relative path — never a flattened basename. Copies set aside under an
# unopenable/ directory (made under another passphrase) are not restored.
# An existing local file is kept unless --force, which keeps a copy first
# (as §4d/§4e); no symlink on the way to the destination is written through.
log "--- Claude Code config ---"
_CLAUDE_SRC_DIR="$BACKUP_DIR/claude_backup"
_CLAUDE_UNPACK_TMP=""
if [ -f "$BACKUP_DIR/claude_backup/claude_backup.tar" ] && ! find "$BACKUP_DIR/claude_backup" -type f -name '*.gpg' ! -path '*/unopenable/*' -print -quit 2>/dev/null | grep -q .; then
    _CLAUDE_UNPACK_TMP="$(mktemp -d "${TMPDIR:-/tmp}/genesis-claude-unpack.XXXXXX" 2>/dev/null || true)"
    if [ -z "$_CLAUDE_UNPACK_TMP" ] && [ -n "${GENESIS_BIG_TMP:-}" ] && [ -d "$GENESIS_BIG_TMP" ]; then
        _CLAUDE_UNPACK_TMP="$(mktemp -d -p "$GENESIS_BIG_TMP" genesis-claude-unpack.XXXXXX 2>/dev/null || true)"
    fi
    if [ -z "$_CLAUDE_UNPACK_TMP" ]; then
        warn "claude config: failed to allocate staging directory to unpack claude_backup.tar"
    elif [ -n "$_CLAUDE_UNPACK_TMP" ]; then
        if python3 - "$BACKUP_DIR/claude_backup/claude_backup.tar" "$_CLAUDE_UNPACK_TMP" <<'UNPACK_PY'
import os, pathlib, sys, tarfile

tar_path, out_dir = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2]).resolve()
with tarfile.open(tar_path, "r") as tf:
    for m in tf.getmembers():
        if not m.isfile():
            continue
        rel = pathlib.PurePosixPath(m.name)
        parts = [p for p in rel.parts if p != "."]
        if not parts or rel.is_absolute() or any(p in ("..", "unopenable") for p in parts):
            continue
        if not parts[-1].endswith(".gpg"):
            continue
        dst = (out_dir / pathlib.Path(*parts)).resolve()
        if out_dir not in dst.parents:
            continue
        dst.parent.mkdir(parents=True, exist_ok=True)
        with tf.extractfile(m) as src_f, open(dst, "wb") as dst_f:
            dst_f.write(src_f.read())
UNPACK_PY
        then
            _CLAUDE_SRC_DIR="$_CLAUDE_UNPACK_TMP"
        else
            warn "claude config: failed to unpack off-site claude_backup.tar"
        fi
    fi
fi
if [ -d "$_CLAUDE_SRC_DIR" ] || [ -f "$BACKUP_DIR/claude_history/history.jsonl.gpg" ]; then
    _CLAUDE_TARGET="$HOME/.claude"
    _claude_stamp="${_IDENTITY_STAMP:-$(date -u +%Y%m%dT%H%M%SZ)}"
    if [ -L "$_CLAUDE_TARGET" ]; then
        warn "claude config: $_CLAUDE_TARGET is a symlink; not restored through it"
    else
        declare -A _CLAUDE_MODES=()
        if [ -f "$_CLAUDE_SRC_DIR/modes.manifest.gpg" ] && [ -n "$_BACKUP_PASSPHRASE" ]; then
            _claude_modes_dec="$(umask 077 && mktemp "${TMPDIR:-/tmp}/genesis-claude-modes.XXXXXX" 2>/dev/null || true)"
            if [ -n "$_claude_modes_dec" ] && decrypt_file "$_CLAUDE_SRC_DIR/modes.manifest.gpg" "$_claude_modes_dec"; then
                while IFS=$'\t' read -r _cmode _crel; do
                    if [[ "$_cmode" =~ ^[0-7]{3,4}$ ]] && [ -n "$_crel" ]; then
                        _CLAUDE_MODES["$_crel"]="$_cmode"
                    fi
                done <"$_claude_modes_dec"
            fi
            [ -n "${_claude_modes_dec:-}" ] && rm -f -- "$_claude_modes_dec"
        fi
        declare -A _claude_planned=()
        _restore_claude_item() {
            local src="$1" rel="$2"
            local _claude_bad=false _claude_file_in_way=false _seg dst _claude_dir _claude_aside _orig_mode _owner_mode _claude_p
            local -a _claude_parts=()
            case "$rel" in ''|/*|*/|*[[:cntrl:]]*) _claude_bad=true ;; esac
            $_claude_bad || IFS='/' read -r -a _claude_parts <<< "$rel"
            for _seg in "${_claude_parts[@]}"; do
                case "$_seg" in ''|.|..|unopenable) _claude_bad=true ;; esac
            done
            case "$(realpath -m -- "$_CLAUDE_TARGET/$rel")/" in
                "$(realpath -m -- "$_CLAUDE_TARGET")"/?*) ;;
                *) _claude_bad=true ;;
            esac
            if $_claude_bad; then
                warn "claude config: unexpected payload $rel; skipped"
                return 0
            fi
            dst="$_CLAUDE_TARGET/$rel"
            _claude_dir="$_CLAUDE_TARGET"
            for _seg in "${_claude_parts[@]:0:${#_claude_parts[@]}-1}"; do
                _claude_dir="$_claude_dir/$_seg"
                if [ -L "$_claude_dir" ]; then
                    _claude_bad=true
                elif [ -e "$_claude_dir" ] && [ ! -d "$_claude_dir" ]; then
                    _claude_file_in_way=true
                fi
            done
            if $_claude_bad || [ -L "$dst" ]; then
                warn "claude config: $rel runs through a symlink; skipped"
                return 0
            fi
            if $_claude_file_in_way || [ -d "$dst" ] || [ -n "${_claude_planned[$rel]:-}" ]; then
                log "WARNING: claude config: $rel kept conflict — parent or target already exists with the other layout (both layouts stay in the backup)"
                _CLAUDE_KEPT=$(( _CLAUDE_KEPT + 1 ))
                return 0
            fi
            if [ -e "$dst" ] && [ ! -f "$dst" ]; then
                warn "claude config: $rel is not a regular file here; skipped"
                return 0
            fi
            if [ -f "$dst" ]; then
                if ! $FORCE; then
                    log "Claude config: $rel is already here; kept (--force replaces it, keeping a copy)"
                    _CLAUDE_KEPT=$(( _CLAUDE_KEPT + 1 ))
                    return 0
                fi
                _claude_aside="$(_backup_core_home)/restore-displaced/$_claude_stamp/claude"
                if $DRY_RUN; then
                    log "Claude config: would move the local $rel aside to $_claude_aside/$rel"
                elif ! { mkdir -p -- "$(dirname "$_claude_aside/$rel")" && cp -p -- "$dst" "$_claude_aside/$rel"; }; then
                    warn "claude config: could not keep a copy of $rel; not replaced"
                    return 0
                else
                    log "Claude config: the replaced $rel is kept at $_claude_aside/$rel"
                fi
            fi
            if $DRY_RUN; then
                log "Claude config: would restore $rel → $dst"
                _CLAUDE_RESTORED=$(( _CLAUDE_RESTORED + 1 ))
                _claude_p="$(dirname -- "$rel")"
                while [ "$_claude_p" != "." ] && [ "$_claude_p" != "/" ]; do
                    _claude_planned[$_claude_p]=1
                    _claude_p="$(dirname -- "$_claude_p")"
                done
                return 0
            fi
            mkdir -p "$(dirname "$dst")" || { warn "claude config: cannot create the directory for $rel"; return 0; }
            decrypt_file "$src" "$dst" || { warn "claude config decrypt failed: $rel"; return 0; }
            _orig_mode="${_CLAUDE_MODES[$rel]:-}"
            if [ -n "$_orig_mode" ]; then
                _owner_mode="$(printf '%o' $(( 8#$_orig_mode & 8#0700 )))"
                chmod "$_owner_mode" "$dst" 2>/dev/null || warn "claude config: could not restore mode $_owner_mode on $rel"
            elif [[ "$rel" == hooks/* ]] && head -c 2 "$dst" 2>/dev/null | grep -qx '#!'; then
                chmod u+x "$dst" 2>/dev/null || true
            fi
            _CLAUDE_RESTORED=$(( _CLAUDE_RESTORED + 1 ))
        }
        if [ -d "$_CLAUDE_SRC_DIR" ]; then
            _claude_by_depth() {
                local f rel stripped
                while IFS= read -r -d '' f; do
                    rel="${f#"$_CLAUDE_SRC_DIR"/}"
                    [ "$rel" = "modes.manifest.gpg" ] && continue
                    rel="${rel%.gpg}"
                    stripped="${rel//\//}"
                    printf '%06d\t%s\0' "$(( ${#rel} - ${#stripped} ))" "$f"
                done < <(find "$_CLAUDE_SRC_DIR" -type f -name '*.gpg' ! -path '*/unopenable/*' -print0 2>/dev/null)
            }
            while IFS= read -r -d '' src; do
                src="${src#*$'\t'}"
                rel="${src#"$_CLAUDE_SRC_DIR"/}"
                rel="${rel%.gpg}"
                _restore_claude_item "$src" "$rel"
            done < <(_claude_by_depth | sort -z -t $'\t' -k1,1r -k2,2)
        fi
        if [ -f "$BACKUP_DIR/claude_history/history.jsonl.gpg" ]; then
            _restore_claude_item "$BACKUP_DIR/claude_history/history.jsonl.gpg" "history.jsonl"
        fi
        log "Claude Code config: $_CLAUDE_RESTORED restored"
    fi
else
    log "Claude Code config: no backup directory"
fi
[ -n "${_CLAUDE_UNPACK_TMP:-}" ] && rm -rf -- "$_CLAUDE_UNPACK_TMP" 

# ── 4c. Opt-in extra directories (backup.sh §6f) ─────────────────────
# Each extra/<name>.tar.gpg holds ONE directory, members stored relative to
# $HOME, restored as a unit by scripts/lib/extra_restore.py (its docstring has
# the member rules). This section decides WHERE: the destination's parent must
# resolve inside the real $HOME (an existing symlink there may stay inside $HOME,
# never lead out), the destination must not be a symlink, and it must not overlap
# a path the core restore owns. Staging is created next to the destination, so
# the final step is a rename on one filesystem. An existing non-empty directory
# is replaced only under --force, and is then moved aside to
# <dir>.pre-restore-<stamp>, never deleted; an empty one counts as absent. After
# an off-site pull, only archives from the selected snapshot are restored. A
# refusal or failure for one archive is recorded and the rest of the restore runs.
_xt_skip() {  # warn, drop this archive's temps, and let the caller `continue`
    warn "$1"
    rm -f "${_XT_TAR:-}" "${_XT_ERR:-}" 2>/dev/null || true
    _rm_stage "${_XT_STAGE:-}" || warn "extra restore: could not remove the staging dir $_XT_STAGE (it holds decrypted data; remove it by hand)"
    _XT_TAR="" _XT_ERR="" _XT_STAGE=""
}
_xt_errtext() { head -c 300 "$_XT_ERR" 2>/dev/null | tr '\n' ' '; }
log "--- Extra directories ---"
# Only archives a list names are restored, never whatever happens to sit in extra/
# (a file an earlier backup could not remove must not resurrect an old directory):
# the names pulled from the selected snapshot, or else the backup's local manifest
# ($BACKUP_DIR/.extra-manifest), which backup.sh rewrites on every run (same format
# as the COMPLETE marker).
_xt_allowed="" _xt_listed=false
_xt_manifest="$BACKUP_DIR/.extra-manifest"
if $_EXTRA_FROM_SNAPSHOT; then
    _xt_allowed="$_EXTRA_PULLED" _xt_listed=true
elif [ -f "$_xt_manifest" ] && [ "$(head -1 "$_xt_manifest")" = "genesis-snapshot 1" ]; then
    _xt_listed=true
    _xt_allowed="$(awk '$1 == "extra" {print $2}' "$_xt_manifest" | grep -E '^[A-Za-z0-9._-]+\.tar\.gpg$' || true)"
    while IFS= read -r _xt_sk; do
        case "$_xt_sk" in
            identity/*|user_config/*) warn "the last local backup did not capture $_xt_sk; its last good copy, if any, is restored" ;;
            *) warn "extra directory ${_xt_sk:-(unnamed entry)} was not in the last local backup; it is not restored" ;;
        esac
    done < <(awk '$1 == "skipped" {$1 = ""; sub(/^ /, ""); print}' "$_xt_manifest" | tr -cd '[:print:]\n')
    while IFS= read -r _xt_n; do
        if [ -n "$_xt_n" ] && [ ! -f "$BACKUP_DIR/extra/$_xt_n" ]; then
            warn "extra archive $_xt_n is listed in .extra-manifest but missing from $BACKUP_DIR/extra; not restored"
        fi
    done <<<"$_xt_allowed"
fi
if ! $_xt_listed && find "$BACKUP_DIR/extra" -maxdepth 1 -type f -name '*.tar.gpg' -print -quit 2>/dev/null | grep -q .; then
    warn "extra: $BACKUP_DIR/extra holds archives but no readable .extra-manifest, so which belong to the last backup is unknown; none restored"
    log "Extra directories: 0 archive(s) restored"
elif find "$BACKUP_DIR/extra" -maxdepth 1 -type f -name '*.tar.gpg' -print -quit 2>/dev/null | grep -q .; then
    _xt_home_real="$(realpath -- "$HOME")"
    _xt_helper="$_SCRIPT_DIR/lib/extra_restore.py"
    while IFS= read -r -d '' src; do
        name="$(basename "$src")"
        if ! grep -Fxq -- "$name" <<<"$_xt_allowed"; then
            if $_EXTRA_FROM_SNAPSHOT; then
                log "Extra: skipping $name (not supplied by the selected off-site snapshot)"
            else
                log "Extra: skipping $name (not listed in .extra-manifest: left from an earlier backup)"
            fi
            continue
        fi
        if [ "$name" = transcript-analytics-v1.tar.gpg ]; then
            warn "analytics data requires settings recovery support; archive retained"
            continue
        fi
        if $DRY_RUN; then
            log "Extra: would restore archive $name (one directory under \$HOME)"
            _EXTRA_RESTORED=$(( _EXTRA_RESTORED + 1 ))
            continue
        fi
        if ! _XT_TAR="$(mktemp -p "$GENESIS_BIG_TMP" extra-restore.XXXXXX.tar)" \
            || ! _XT_ERR="$(mktemp -p "$GENESIS_BIG_TMP" extra-restore.XXXXXX.err)"; then
            _xt_skip "extra archive $name: cannot create a temp file in $GENESIS_BIG_TMP"
            continue
        fi
        if ! decrypt_file "$src" "$_XT_TAR"; then
            _xt_skip "extra decrypt failed: $name"
            continue
        fi
        _xt_rc=0
        _xt_root="$(python3 "$_xt_helper" root "$_XT_TAR" 2>"$_XT_ERR")" || _xt_rc=$?
        if [ "$_xt_rc" -ne 0 ] || [ -z "$_xt_root" ]; then
            _xt_skip "extra archive refused (rc=$_xt_rc): $name: $(_xt_errtext)"
            continue
        fi
        _xt_target="$HOME/$_xt_root"
        _xt_parent="$(dirname "$_xt_target")"
        _xt_inside=false
        case "$(realpath -m -- "$_xt_parent")/" in
            "$_xt_home_real"/*) _xt_inside=true ;;
        esac
        # Checked before mkdir (so mkdir -p never creates directories through a
        # symlink that leads out) and again after it.
        if $_xt_inside && mkdir -p -- "$_xt_parent" 2>/dev/null; then
            case "$(realpath -- "$_xt_parent")/" in
                "$_xt_home_real"/*) ;;
                *) _xt_inside=false ;;
            esac
        elif $_xt_inside; then
            _xt_skip "extra archive $name: could not create $_xt_parent"
            continue
        fi
        if ! $_xt_inside; then
            _xt_skip "extra archive refused: $name: an existing symlink in the destination path leads outside \$HOME"
            continue
        fi
        if [ -L "$_xt_target" ]; then
            _xt_skip "extra archive refused: $name: the destination ~/$_xt_root is a symlink (not replaced; restore it by hand)"
            continue
        fi
        if ! backup_capture_path _xt_resolved realpath -m -- "$_xt_target"; then
            _xt_skip "extra archive refused: $name: cannot normalize destination"
            continue
        fi
        _xt_core_rc=0
        # A snapshot from before §4e existed holds ~/.genesis/config (or a directory
        # under it) only as an extra archive; with no user_config/ payload to restore
        # it from, the archive is it. Only the config entry is left out of the check.
        _xt_cfg="$(realpath -m -- "$HOME/.genesis/config")"
        _xt_skip_core=""
        case "$_xt_resolved/" in
            "$_xt_cfg"/*)
                _dir_has_flat_gpg "$BACKUP_DIR/user_config" || _xt_skip_core=config ;;
        esac
        _xt_core="$(backup_core_overlap "$_xt_resolved" "$_xt_skip_core")" || _xt_core_rc=$?
        if [ "$_xt_core_rc" -eq 0 ]; then
            _xt_skip "extra archive refused: $name: ~/$_xt_root overlaps $_xt_core, which the core restore owns"
            continue
        elif [ "$_xt_core_rc" -ne 1 ]; then
            _xt_skip "extra archive refused: $name: cannot establish core path separation"
            continue
        fi
        _xt_aside=""
        if [ -d "$_xt_target" ] && [ -r "$_xt_target" ] && [ -x "$_xt_target" ] \
            && [ -z "$(ls -A -- "$_xt_target" 2>/dev/null)" ]; then
            :  # an empty directory (e.g. created by bootstrap) counts as absent; the helper
               # removes it only once the restored tree is ready to take its place
        elif [ -e "$_xt_target" ]; then
            if ! $FORCE; then
                _xt_skip "extra archive $name: ~/$_xt_root exists and was not replaced (re-run with --force; the current one is then moved aside)"
                continue
            fi
            # The helper builds the name: short (at most 100 bytes of the directory's
            # own name), cut on a character boundary, never past NAME_MAX.
            _xt_aside=auto
        fi
        if ! _XT_STAGE="$(mktemp -d -p "$_xt_parent" .extra.restore.XXXXXX 2>/dev/null)"; then
            _XT_STAGE=""
            _xt_skip "extra archive $name: cannot create a staging dir in $_xt_parent"
            continue
        fi
        _xt_rc=0
        _xt_out="$(python3 "$_xt_helper" swap "$_XT_TAR" "$_XT_STAGE" "$_xt_root" "$_xt_target" "$_xt_aside" 2>"$_XT_ERR")" || _xt_rc=$?
        case "$_xt_rc" in
            0) ;;
            4) warn "extra archive refused members (unsafe), the rest restored: $name: $(_xt_errtext)" ;;
            6) warn "extra archive $name restored, but a step after the rename failed (durability or directory modes): $(_xt_errtext)" ;;
            *)
                _xt_skip "extra archive refused (could not be restored, rc=$_xt_rc): $name: $(_xt_errtext)${_xt_out:+ [$_xt_out]}"
                continue
                ;;
        esac
        _rm_stage "$_XT_STAGE" || warn "extra restore: could not remove the staging dir $_XT_STAGE (it holds decrypted data; remove it by hand)"
        rm -f "$_XT_TAR" "$_XT_ERR"
        _XT_STAGE="" _XT_TAR="" _XT_ERR=""
        case "$_xt_out" in
            "aside "*) log "Extra: previous ~/$_xt_root kept at ${_xt_out#aside }" ;;
        esac
        _EXTRA_RESTORED=$(( _EXTRA_RESTORED + 1 ))
        log "Extra: restored $name → ~/$_xt_root"
    done < <(find "$BACKUP_DIR/extra" -maxdepth 1 -type f -name '*.tar.gpg' -print0 2>/dev/null)
    log "Extra directories: $_EXTRA_RESTORED archive(s) restored"
else
    log "Extra directories: none in backup"
fi

# ── 5. In-repo CC memory backup ──────────────────────────────────────
log "--- CC memory (in-repo) ---"
# The backup.sh stores this under $GENESIS_DIR/data/cc-memory-backup (gitignored).
# There's a narrow restore_cc_memory.sh already — delegate to it if present.
CC_MEM_BACKUP="$GENESIS_DIR/data/cc-memory-backup"
if ! $_RESTORE_MANAGED && [ -x "$GENESIS_DIR/scripts/restore_cc_memory.sh" ] && [ -d "$CC_MEM_BACKUP" ]; then
    if $DRY_RUN; then
        log "CC memory: would run restore_cc_memory.sh"
        _CCMEM_RESTORED=true
    else
        bash "$GENESIS_DIR/scripts/restore_cc_memory.sh" "$GENESIS_DIR" \
            && _CCMEM_RESTORED=true \
            || warn "CC memory restore failed"
    fi
else
    log "CC memory: no cc-memory-backup dir or restore_cc_memory.sh — skipped"
fi

# ── 6. Local config overlays ─────────────────────────────────────────
log "--- Local config overlays ---"
if [ -d "$BACKUP_DIR/config_overrides" ]; then
    while IFS= read -r -d '' src; do
        name=$(basename "$src")
        dst="$GENESIS_DIR/config/$name"

        if { [ -e "$dst" ] || [ -L "$dst" ]; } && ! $FORCE; then
            log "Overlay: existing $name kept (use --force to replace)"
            continue
        fi
        if $DRY_RUN; then
            log "Overlay: would restore $name → $dst"
            _OVERLAYS_RESTORED=$(( _OVERLAYS_RESTORED + 1 ))
            continue
        fi
        mkdir -p "$(dirname "$dst")"
        cp "$src" "$dst"
        _OVERLAYS_RESTORED=$(( _OVERLAYS_RESTORED + 1 ))
    done < <(find "$BACKUP_DIR/config_overrides" -maxdepth 1 -name '*.local.yaml' -print0 2>/dev/null)
    log "Overlays: $_OVERLAYS_RESTORED restored"
else
    log "Overlays: no backup directory"
fi

# ── 7. Secrets ───────────────────────────────────────────────────────
log "--- Secrets ---"
SECRETS_SRC="$BACKUP_DIR/secrets/secrets.env.gpg"
if [ ! -f "$SECRETS_SRC" ]; then
    while IFS= read -r _d; do
        [ -n "$_d" ] && [ -f "$_d/secrets/secrets.env.gpg" ] || continue
        SECRETS_SRC="$_d/secrets/secrets.env.gpg"
        log "Secrets: Tier-1 clone payload absent — using host-side mirror $SECRETS_SRC"
        break
    done < <(_cred_fallback_sources)
fi
if [ -f "$SECRETS_SRC" ]; then
    if [ -f "$SECRETS_FILE" ] && ! $FORCE; then
        log "Secrets: $SECRETS_FILE already exists — skipping (use --force to overwrite)"
    else
        if $DRY_RUN; then
            log "Secrets: would decrypt → $SECRETS_FILE"
        elif confirm "Decrypt secrets → $SECRETS_FILE?"; then
            mkdir -p -m 0700 "$(dirname "$SECRETS_FILE")"
            if decrypt_file "$SECRETS_SRC" "$SECRETS_FILE"; then
                chmod 0600 "$SECRETS_FILE"
                _SECRETS_RESTORED=true
                log "Secrets: decrypted → $SECRETS_FILE (chmod 0600)"
            else
                warn "Secrets: decrypt failed"
            fi
        else
            log "Secrets: skipped (user declined)"
        fi
    fi
else
    log "Secrets: no backup payload at $SECRETS_SRC"
fi

# ── 7b. Hook audit stores ───────────────────────────────────────────
# NEVER overwrite a live record, even under --force. Restoring is purely ADDITIVE
# and that is a property of the store's shape rather than a rule we enforce: each
# file is named from the writing instant plus pid, so a backup file and a live one
# cannot collide unless they ARE the same record. The explicit existence test below
# fills the gaps a rebuild left and cannot destroy anything a running install has
# written since — deliberately not `cp -n`, whose skip is indistinguishable from a
# copy in its exit status and which coreutils warns may change behaviour.
log "--- Hook audit stores ---"
# ASK, do not assume — same resolver the writer and the pruner use. Restoring to
# the hardcoded default put an install with a custom GENESIS_MERGE_OVERRIDE_DIR
# back together with its audit trail in a directory nothing reads (Codex P2,
# PR #1609).
# The resolver reads the ENVIRONMENT, and a custom store is normally configured
# only in secrets.env — which this script restores, and which on the disaster this
# backup exists for does not exist until it has. So load it first, and note that
# this whole section runs AFTER "Secrets" for exactly that reason: resolving before
# then put the records in the default directory while the writers went on using the
# configured one, leaving the recovered audit trail orphaned (Codex P2, PR #1609).
if [ -f "$SECRETS_FILE" ] && [ -z "${GENESIS_MERGE_OVERRIDE_DIR:-}" ]; then
    # shellcheck source=scripts/lib/load_secrets.sh
    source "$_SCRIPT_DIR/lib/load_secrets.sh" 2>/dev/null || true
    if declare -F load_secrets_file >/dev/null 2>&1; then
        load_secrets_file "$SECRETS_FILE" || true
    fi
fi
_AUDIT_DST="$(python3 "$_SCRIPT_DIR/hooks/audit_jsonl.py" --store-dir GENESIS_MERGE_OVERRIDE_DIR 2>/dev/null \
    || printf '%s' "$HOME/.genesis/merge_overrides")"
if [ ! -d "$_AUDIT_SRC" ]; then
    log "Audit stores: no backup payload"
elif $DRY_RUN; then
    log "Audit stores: would restore $(find "$_AUDIT_SRC" -maxdepth 1 -type f -name '*.jsonl' 2>/dev/null | wc -l) file(s) → $_AUDIT_DST"
else
    mkdir -p "$_AUDIT_DST" && chmod 0700 "$_AUDIT_DST"
    _AUDIT_RESTORED=0
    while IFS= read -r -d '' _f; do
        # 0600 to match the writer's own guarantee; umask alone would not promise it.
        _dst="$_AUDIT_DST/$(basename "$_f")"
        # Count only REAL copies. `cp -n` exits 0 when it SKIPS an existing file, so
        # counting its status reported every skipped file as restored. Test the
        # destination's absence instead, which is the condition actually meant.
        if [ ! -e "$_dst" ]; then
            # Copy to a TEMP name and rename into place. A bare `cp` that fails
            # partway — a full disk is the realistic one — leaves a truncated
            # JSONL at the destination, adds no warning, and lets the restore
            # report success; every later restore then SKIPS that file because
            # `-e` is now true, even with --force, so the corruption is permanent
            # and silent (Codex P2, PR #1609). rename(2) is atomic within the
            # directory, so the destination either does not exist or is whole.
            _tmp="$_dst.partial.$$"
            if cp "$_f" "$_tmp" 2>/dev/null && mv -f "$_tmp" "$_dst" 2>/dev/null; then
                chmod 0600 "$_dst" 2>/dev/null || true
                _AUDIT_RESTORED=$(( _AUDIT_RESTORED + 1 ))
            else
                rm -f "$_tmp" 2>/dev/null || true
                warn "audit record $(basename "$_f") could not be restored"
            fi
        fi
    done < <(find "$_AUDIT_SRC" -maxdepth 1 -type f -name '*.jsonl' -print0 2>/dev/null)
    log "Audit stores: $_AUDIT_RESTORED file(s) restored → $_AUDIT_DST (existing left untouched)"
fi

# ── 8. Critical credential & wiring files → staging (non-destructive) ─
# Decrypted to a staging dir, never auto-placed: clobbering a live ~/.ssh key or
# credential file mid-restore is dangerous. On a fresh rebuild, move them into
# place from the staging dir (paths logged below). These live in the Tier-1 git
# clone, so no off-site pull is needed.
log "--- Credential & wiring files ---"
CREDS_SRC_DIR="$BACKUP_DIR/creds"
# Key the fallback on actual .gpg PAYLOAD presence, not directory existence:
# backup.sh skips creds when the passphrase was unset (§8), which can leave an
# empty/placeholder creds/ dir; and a partial mirror may have creds/ without the
# .gpg files. Pick the first candidate that actually carries creds payload, so a
# hollow mirror never masks a complete archive. set -e-safe (checks in `if`).
_creds_has_payload() { find "$1" -name '*.gpg' -print -quit 2>/dev/null | grep -q .; }
if ! { [ -d "$CREDS_SRC_DIR" ] && _creds_has_payload "$CREDS_SRC_DIR"; }; then
    while IFS= read -r _d; do
        [ -n "$_d" ] && [ -d "$_d/creds" ] && _creds_has_payload "$_d/creds" || continue
        CREDS_SRC_DIR="$_d/creds"
        log "Creds: Tier-1 clone payload absent — using host-side mirror $CREDS_SRC_DIR"
        break
    done < <(_cred_fallback_sources)
fi
if [ -d "$CREDS_SRC_DIR" ]; then
    CREDS_STAGE="${GENESIS_CREDS_STAGE:-$HOME/.genesis/restore-creds}"
    _CREDS_STAGED=0
    # Private-by-creation: make the stage dir 0700 and set umask 077 BEFORE any
    # plaintext is written, so decrypted SSH keys / credentials are never briefly
    # world-readable on a multi-user host (no window between write and chmod).
    if ! $DRY_RUN; then
        mkdir -p "$CREDS_STAGE" && chmod 0700 "$CREDS_STAGE"
    fi
    _prev_umask="$(umask)"; umask 077
    while IFS= read -r -d '' _gpg; do
        _rel="${_gpg#"$CREDS_SRC_DIR"/}"       # e.g. ssh/id_ed25519.gpg
        _out="$CREDS_STAGE/${_rel%.gpg}"        # strip trailing .gpg
        if $DRY_RUN; then
            log "Creds: would decrypt → $_out"
            continue
        fi
        mkdir -p "$(dirname "$_out")"
        if decrypt_file "$_gpg" "$_out"; then
            chmod 0600 "$_out"
            _CREDS_STAGED=$(( _CREDS_STAGED + 1 ))
        else
            warn "Creds: decrypt failed for $_rel"
        fi
    done < <(find "$CREDS_SRC_DIR" -type f -name '*.gpg' ! -name "$PAYMENT_VAULT_ARCHIVE" ! -name "$PAYMENT_VAULT_LAST_GOOD" -print0)
    umask "$_prev_umask"
    if ! $DRY_RUN; then
        log "Creds: $_CREDS_STAGED file(s) decrypted → $CREDS_STAGE (staged, NOT auto-placed)"
        log "      Move into place manually (ssh/ → ~/.ssh/, gh_hosts.yml → ~/.config/gh/hosts.yml, etc.)."
    fi
    # Place the five per-install keys back to their live paths (#5298), keeping
    # every other credential staged as above. Never follow a symlink; preserve
    # existing files unless --force (which keeps a displaced copy first).
    _creds_core_home="$(_backup_core_home)"
    _creds_stamp="${_IDENTITY_STAMP:-$(date -u +%Y%m%dT%H%M%SZ)}"
    _prev_key_umask="$(umask)"; umask 077
    for _kspec in \
        "boundary_key:${_creds_core_home}" \
        "internal_api_token:${_creds_core_home}" \
        "cc_oauth_token.env:${HOME}/.genesis" \
        "flask_secret_key:${HOME}/.genesis" \
        "vnc_passwd:${HOME}/.genesis"; do
        _kname="${_kspec%%:*}"
        _kdir="${_kspec#*:}"
        _kdst="${_kdir}/${_kname}"
        if $DRY_RUN; then
            [ -f "$CREDS_SRC_DIR/${_kname}.gpg" ] || continue
        else
            _ksrc="$CREDS_STAGE/${_kname}"
            [ -f "$_ksrc" ] || continue
        fi
        if [ -L "$_kdir" ] || [ -L "$_kdst" ]; then
            warn "Creds: $_kname destination $_kdst runs through a symlink; skipped"
            continue
        fi
        if [ -e "$_kdst" ] && [ ! -f "$_kdst" ]; then
            warn "Creds: $_kname destination $_kdst is not a regular file; skipped"
            continue
        fi
        if [ -f "$_kdst" ]; then
            if ! $FORCE; then
                log "Creds: $_kname is already at $_kdst; kept (--force replaces it, keeping a copy)"
                continue
            fi
            _k_aside="$(_backup_core_home)/restore-displaced/$_creds_stamp/creds"
            if $DRY_RUN; then
                log "Creds: would move the local $_kname aside to $_k_aside/$_kname"
            elif ! { mkdir -p -- "$_k_aside" && chmod 0700 "$_k_aside" && cp -p -- "$_kdst" "$_k_aside/$_kname"; }; then
                warn "Creds: could not keep a copy of $_kname; not replaced"
                continue
            else
                log "Creds: the replaced $_kname is kept at $_k_aside/$_kname"
            fi
        fi
        if $DRY_RUN; then
            log "Creds: would place $_kname → $_kdst (mode 0600)"
            continue
        fi
        if ! mkdir -p -- "$_kdir"; then
            warn "Creds: cannot create directory $_kdir for $_kname"
            continue
        fi
        _ktmp="$(mktemp -p "$_kdir" ".${_kname}.restore.XXXXXXXX" 2>/dev/null || true)"
        if [ -n "$_ktmp" ] && cp -- "$_ksrc" "$_ktmp" && chmod 0600 "$_ktmp" && mv -f -- "$_ktmp" "$_kdst"; then
            log "Creds: placed $_kname → $_kdst (0600)"
        else
            [ -n "$_ktmp" ] && rm -f -- "$_ktmp"
            warn "Creds: failed to place $_kname → $_kdst"
        fi
    done
    umask "$_prev_key_umask"
    # The card vault: one archive, decrypted here (never by the loop above) and
    # only after its checks, so a refused archive never leaves a plaintext copy
    # behind. It comes from this restore's source: an off-site pull reads the
    # selected snapshot's private view (CREDS_SRC_DIR is under it), never the
    # checkout, so an archive left there by an older backup cannot be staged.
    # A DRY RUN of an off-site restore is the exception: it selects and pulls
    # nothing, so CREDS_SRC_DIR is still the checkout, and what is there says
    # nothing about the snapshot a real run would select.
    _PV_ARCHIVE="$CREDS_SRC_DIR/$PAYMENT_VAULT_ARCHIVE"
    _PV_STAGE="$CREDS_STAGE/payment_vault"
    _PV_LIVE="$(_backup_core_home)/payment_vault"
    # The vault genesis-server uses when secrets.env sets GENESIS_HOME: read with
    # the server's own parser (python-dotenv, which interpolates ${VAR}), an empty
    # value meaning the default as in genesis.env.genesis_home(), and a relative
    # one anchored at the repo, the unit's WorkingDirectory. Only that key leaves
    # the file.
    _PV_SECRETS_VAULT=""
    if [ -f "$SECRETS_FILE" ]; then
        _pv_py="$_SCRIPT_DIR/../.venv/bin/python"
        [ -x "$_pv_py" ] || _pv_py="$(command -v python3.12 || command -v python3 || true)"
        if [ -n "$_pv_py" ] && _PV_SECRETS_VAULT="$("$_pv_py" -I -c '
import os, sys
try:
    from dotenv import dotenv_values
except ImportError:
    sys.exit(3)
value = dotenv_values(sys.argv[1]).get("GENESIS_HOME")
if value is not None:
    home = os.path.expanduser(value) if value else os.path.expanduser("~/.genesis")
    print(os.path.join(sys.argv[2], home, "payment_vault"))
' "$SECRETS_FILE" "$GENESIS_DIR" 2>/dev/null)"; then
            :
        else
            # No python-dotenv: the shell parser (no ${VAR} interpolation).
            _PV_SECRETS_VAULT="$(
                unset GENESIS_HOME
                # shellcheck source=scripts/lib/load_secrets.sh
                source "$_SCRIPT_DIR/lib/load_secrets.sh" >/dev/null 2>&1 \
                    && load_secrets_file "$SECRETS_FILE" >/dev/null 2>&1
                # A ${VAR} value needs dotenv's interpolation: no guess here.
                if [ -n "${GENESIS_HOME+x}" ] && [[ "$GENESIS_HOME" != *'$'* ]]; then
                    _BACKUP_CORE_CWD="$GENESIS_DIR"
                    printf '%s/payment_vault' "$(_backup_core_home)"
                fi
            )"
        fi
    fi
    _PV_STAGED=false
    if $DRY_RUN && $_RESTORE_MANAGED; then
        # The refusals that do not depend on the snapshot still apply, so a dry
        # run never predicts a stage the real run would refuse.
        if ! command -v realpath >/dev/null 2>&1; then
            warn "Payment vault: not staged. realpath is not installed, so the staging path cannot be checked against the live vault"
        elif _pv_overlaps_live "$_PV_STAGE"; then
            warn "Payment vault: not staged. Its staging path $_PV_STAGE overlaps the live vault $_PV_OVERLAP (check GENESIS_CREDS_STAGE)"
        else
            log "Creds: would stage the card vault only if the selected off-site snapshot holds $PAYMENT_VAULT_ARCHIVE (a dry run pulls nothing, so it cannot tell)"
        fi
    elif [ -n "${_PV_GAP:-}" ]; then
        # The selected snapshot's run did not back up the vault. What it carries is
        # an earlier run's archive, which is not staged as if it were this snapshot's.
        if [ -f "$CREDS_SRC_DIR/$PAYMENT_VAULT_LAST_GOOD" ] && [ ! -L "$CREDS_SRC_DIR/$PAYMENT_VAULT_LAST_GOOD" ]; then
            warn "Payment vault: not staged. The selected snapshot's backup did not capture the vault (vault step: $_PV_GAP). It carries the last good archive from an earlier run at $CREDS_SRC_DIR/$PAYMENT_VAULT_LAST_GOOD. To stage that one, make a new empty directory <dir>, copy the file to <dir>/creds/$PAYMENT_VAULT_ARCHIVE, and run restore.sh --from <dir>"
        else
            warn "Payment vault: not staged. The selected snapshot's backup did not capture the vault (vault step: $_PV_GAP), and no earlier archive was pulled from it (see any off-site pull warning above)"
        fi
    elif [ -L "$_PV_ARCHIVE" ]; then
        warn "Payment vault: not staged. $PAYMENT_VAULT_ARCHIVE in the backup source is a symlink"
    elif [ -f "$_PV_ARCHIVE" ]; then
        if ! command -v realpath >/dev/null 2>&1; then
            warn "Payment vault: not staged. realpath is not installed, so the staging path cannot be checked against the live vault"
        elif _pv_overlaps_live "$_PV_STAGE"; then
            warn "Payment vault: not staged. Its staging path $_PV_STAGE overlaps the live vault $_PV_OVERLAP (check GENESIS_CREDS_STAGE)"
        elif $DRY_RUN; then
            log "Creds: would stage the card vault from $PAYMENT_VAULT_ARCHIVE"
            _PV_STAGED=true
        else
            _pv_stage_vault && _PV_STAGED=true
        fi
    fi
    # Whatever is still at the staging path was not written by this restore.
    if ! $_PV_STAGED && ! $DRY_RUN \
        && { [ -e "$_PV_STAGE/identity.key" ] || [ -e "$_PV_STAGE/identity.age" ]; }; then
        log "NOTE: $_PV_STAGE holds a vault from an EARLIER restore, not from this backup"
    fi
else
    log "Creds: no backup payload at $CREDS_SRC_DIR"
fi

# ── Done ─────────────────────────────────────────────────────────────
# A COMPLETE off-site snapshot can legitimately lack a Qdrant collection (the
# backup gates each collection on its being reachable+fresh that run — Qdrant is
# rebuildable from SQLite, so fresh-SQL-without-vectors beats no-snapshot). Warn
# loudly when we restored the DB but no vectors, so the operator rebuilds them
# instead of running on a silently-empty vector store.
if ! $DRY_RUN && $_SQLITE_RESTORED && [ "$_QDRANT_RESTORED" -eq 0 ]; then
    log "NOTE: SQLite restored but 0 Qdrant collections were in this snapshot."
    log "      Rebuild the vector store from the DB: python -m genesis reindex (or scripts/reindex_fts_to_qdrant.py)."
fi
if $_SERVER_WAS_STOPPED; then
    log "NOTE: genesis-server was stopped for the restore and left stopped."
    log "      Verify the restored DB, then: systemctl --user start genesis-server"
fi
if [ ${#_FAILURES[@]} -eq 0 ]; then
    _SUCCESS=true
    log "Restore complete"
else
    log "Restore complete with ${#_FAILURES[@]} warning(s):"
    for f in "${_FAILURES[@]}"; do log "  - $f"; done
    # Exit non-zero so CI / cron can flag partial restores.
    exit 1
fi
