#!/usr/bin/env bash
# Manage the authenticated v2 transcript generation and seed batches.
set -euo pipefail
umask 077

usage() {
    local command="${0##*/}"
    echo "Usage: $command {commission|status}"
    echo "       $command seed {new|BATCH} FROZEN_CAPTURE_DIR SECONDS [CAPTURE_NAME ...]"
    echo "       Keep the seed directory and captures read-only until verified export."
    echo "       $command export BATCH OUTPUT_PARENT SECONDS"
}

_SCRIPT_DIR="$(unset CDPATH; cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
case "${1:-}" in
    --help|-h) usage; exit 0 ;;
    commission|status) [ "$#" -eq 1 ] || { usage >&2; exit 2; } ;;
    seed|export)
        if [ "$#" -lt 4 ] || [[ "$3" != /* || ! "$4" =~ ^[1-9][0-9]{0,5}$ ]] ||
            { [[ ! "$2" =~ ^[a-f0-9]{32}$ ]] && [[ "$1:$2" != seed:new ]]; } ||
            { [ "$#" -gt 4 ] && [[ "$1:$2" != seed:new ]]; }; then
            usage >&2
            exit 2
        fi
        if [ "$0" != transcript-pool-worker ]; then
            exec python3 "$_SCRIPT_DIR/lib/transcript_seed_deadline.py" "$_SCRIPT_DIR/${BASH_SOURCE[0]##*/}" "$@"
        fi
        ;;
    *) usage >&2; exit 2 ;;
esac

fail() {
    printf 'transcript pool: %s\n' "$*" >&2
    exit 1
}

if [ -z "${HOME:-}" ]; then
    HOME="$(getent passwd "$(id -u)" | cut -d: -f6)" || HOME=""
    [ -n "$HOME" ] || fail "HOME could not be resolved"
    export HOME
fi

GENESIS_DIR="${GENESIS_DIR:-$HOME/genesis}"
# shellcheck source=scripts/lib/live_system_guard.sh
source "$_SCRIPT_DIR/lib/live_system_guard.sh"
# shellcheck source=scripts/lib/dr_lock.sh
source "$_SCRIPT_DIR/lib/dr_lock.sh"
refuse_if_test_fenced_live "$GENESIS_DIR" || exit 97
refuse_if_test_fenced_live "$DR_LOCK_DIR" || exit 97
# Resolve the lock against the entry environment, as backup and restore do.
dr_lock_open
if ! flock -n "$DR_LOCK_FD"; then
    echo "transcript pool: backup/restore lock is busy" >&2
    exit 73
fi
dr_lock_stamp pool-migration

# shellcheck source=scripts/lib/secrets_path.sh
source "$_SCRIPT_DIR/lib/secrets_path.sh"
# shellcheck source=scripts/lib/load_secrets.sh
source "$_SCRIPT_DIR/lib/load_secrets.sh"
# shellcheck source=scripts/lib/passphrase_escrow.sh
source "$_SCRIPT_DIR/lib/passphrase_escrow.sh"
# shellcheck source=scripts/lib/backup_backends.sh
source "$_SCRIPT_DIR/lib/backup_backends.sh"
# shellcheck source=scripts/lib/transcript_pool.sh
source "$_SCRIPT_DIR/lib/transcript_pool.sh"
# shellcheck source=scripts/lib/transcript_pool_seed.sh
source "$_SCRIPT_DIR/lib/transcript_pool_seed.sh"

_secrets_file="$(genesis_secrets_path "$GENESIS_DIR")"
load_secrets_file "$_secrets_file"
if [ -f "$_secrets_file" ]; then
    backup_passphrase_file_valid "$_secrets_file" || fail "invalid backup passphrase file"
fi
_BACKUP_PASSPHRASE="${GENESIS_BACKUP_PASSPHRASE:-}"
[ -n "$_BACKUP_PASSPHRASE" ] && backup_passphrase_valid "$_BACKUP_PASSPHRASE" \
    || fail "backup passphrase is missing or invalid"

_host="Genesis/${GENESIS_BACKUP_NAS_HOST:-$(hostname)}"
_pool_host_safe "$_host" || fail "invalid configured backup host"
_family="$_host/transcript-verified"
_locator="$_family/active.json.gpg"
_work=""
cleanup() {
    backend_cleanup
    if [ -n "$_work" ]; then rm -rf -- "$_work"; fi
}
trap cleanup EXIT
if [ "$0" = transcript-pool-worker ]; then
    trap 'exit 130' INT
    trap 'exit 143' TERM
fi
backend_init || fail "could not initialize backup backend"

GENESIS_BIG_TMP="${GENESIS_BACKUP_TMPDIR:-$HOME/tmp}"
refuse_if_test_fenced_live "$GENESIS_BIG_TMP" || exit 97
mkdir -p -- "$GENESIS_BIG_TMP"
_work="$(mktemp -d -p "$GENESIS_BIG_TMP" transcript-commission.XXXXXXXX)"

read_generation() {
    local generation record
    backend_get_probe "$_locator" "$_work/locator-download" || return "$?"
    generation=$(_pool_python pool-read-authority "$_work/locator-download" --record-kind locator \
        --host "$_host" --backend-id "$_backend_id" --scratch "$_work") || return 1
    backend_get_probe "$_family/$generation/generation.json.gpg" "$_work/record-download" || return 1
    record=$(_pool_python pool-read-authority "$_work/record-download" --record-kind generation \
        --host "$_host" --backend-id "$_backend_id" --generation "$generation" --scratch "$_work") || return 1
    [ "$record" = "$generation" ] || return 1
    backend_probe_directory "$_family/$generation/objects" || return 1
    printf '%s\n' "$generation"
}

ensure_directory() {
    if backend_probe_directory "$1"; then return 0; else
        [ "$?" -eq 3 ] && backend_mkdir_exclusive "$1"
    fi
}

publish_record() {
    local source="$1" destination="$2"
    if ! backend_put_atomic_new "$source" "$destination" "$_work"; then
        # A successful server operation can lose its acknowledgment.
        backend_get_probe "$destination" "$_work/publish-readback" \
            && cmp -s -- "$source" "$_work/publish-readback" \
            && backend_fence_file "$destination" || return 1
    fi
}

verify_record() {
    _pool_python pool-read-authority "$1" --record-kind "$2" --host "$_host" \
        --backend-id "$_backend_id" --generation "$3" --scratch "$_work" >/dev/null
}

migrate() {
    # Each transfer stays in the worker's process group so a signal to the
    # launcher can stop its whole job before the shared lock is released.
    set +m
    _BACKEND_TIMEOUT_OPTIONS=(--foreground)
    local _BACKEND_DEADLINE=""
    if [ "$0" = transcript-pool-worker ]; then
        _BACKEND_DEADLINE="${_SEED_DEADLINE:?missing batch deadline}"
    fi
    local action="$1" generation directory kind backend_identity _backend_id
    case "$(backend_name)" in
        smb) backend_identity="smb:$_BACKEND_NAS" ;;
        local)
            [[ "$_BACKEND_LOCAL_ROOT" == /* ]] || fail "a local backup root must be absolute"
            IFS= read -r -d '' _BACKEND_LOCAL_ROOT < <(_t_ctl realpath -e -z -- "$_BACKEND_LOCAL_ROOT") \
                || fail "local backup root unavailable"
            refuse_if_test_fenced_live "$_BACKEND_LOCAL_ROOT" || exit 97
            backend_identity="local:$_BACKEND_LOCAL_ROOT"
            ;;
        *) fail "backup backend is unsupported" ;;
    esac
    backend_available || fail "backup backend unavailable"
    _backend_id="$(printf '%s' "$backend_identity" | sha256sum)"
    _backend_id="${_backend_id%% *}"
    if generation="$(read_generation)"; then
        if [[ "$action" = commission || "$action" = seed ]]; then
            backend_fence_file "$_family/$generation/generation.json.gpg" &&
                backend_fence_file "$_locator" || fail "generation authority could not be made durable"
        fi
        if [[ "$action" = seed || "$action" = export ]]; then
            _run_seed_batch "$action" "$generation" "$2" "$3" "${@:5}"
            return
        fi
        printf '%s\n' "$generation"
        return 0
    else
        [ "$?" -eq 3 ] || fail "existing generation authority could not be verified"
    fi
    if [ "$action" = status ]; then return 3; fi
    [ "$action" = commission ] || fail "commission the generation before migrating batches"

    generation="$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
    for kind in generation locator; do
        _pool_python pool-write-authority "$_work/$kind.gpg" --record-kind "$kind" \
            --host "$_host" --backend-id "$_backend_id" --generation "$generation" --scratch "$_work" \
            && verify_record "$_work/$kind.gpg" "$kind" "$generation" \
            || fail "could not create an authenticated $kind record"
    done

    if backend_probe_directory "$_host"; then
        :
    else
        [ "$?" -eq 3 ] || fail "configured backup host could not be inspected"
        ensure_directory Genesis || fail "backup namespace could not be verified"
        backend_verify_empty_directory Genesis || fail "configured backup host is absent from a nonempty namespace"
        backend_mkdir_exclusive "$_host" || fail "configured backup host could not be created"
    fi
    ensure_directory "$_family" || fail "generation family could not be verified"
    # Prove create-only publication before reserving a generation, so an
    # unsupported destination leaves nothing that every retry would repeat.
    local capability=0
    backend_check_atomic_new "$_family" "$_work" || capability=$?
    case "$capability" in
        0) ;;
        4)
            if [ "$(backend_name)" = smb ]; then
                fail "the smb server replaced an existing file on rename without the replace flag, so records cannot be published without overwriting"
            fi
            fail "the $(backend_name) backup destination supports neither hard links nor rename without replacement, so records cannot be published without overwriting"
            ;;
        *) fail "create-only publication could not be verified on the $(backend_name) backup destination" ;;
    esac
    directory="$_family/$generation"
    backend_mkdir_exclusive "$directory" || fail "generation directory could not be reserved"
    backend_mkdir_exclusive "$directory/objects" || fail "object directory could not be reserved"
    backend_verify_empty_directory "$directory/objects" || fail "object directory could not be proved empty"
    publish_record "$_work/generation.gpg" "$directory/generation.json.gpg" || fail "generation publication unconfirmed"
    backend_get_probe "$directory/generation.json.gpg" "$_work/record-download" \
        && verify_record "$_work/record-download" generation "$generation" \
        || fail "published generation record could not be authenticated"
    publish_record "$_work/locator.gpg" "$_locator" || fail "locator publication unconfirmed"
    local confirmed
    confirmed="$(read_generation)" || fail "published generation authority could not be verified"
    [ "$confirmed" = "$generation" ] || fail "published generation differs from the commissioned generation"
    printf '%s\n' "$confirmed"
}

if [ "$0" = transcript-pool-worker ]; then
    migrate "$@"
    exit
fi

stop_migration_worker() {
    local worker="$1" attempt
    if [ -n "$worker" ]; then
        kill -TERM -- "-$worker" 2>/dev/null || true
        for ((attempt = 0; attempt < 20; attempt++)); do
            kill -0 -- "-$worker" 2>/dev/null || break
            sleep 0.1
        done
        kill -KILL -- "-$worker" 2>/dev/null || true
    fi
}

# Keep the lock until Bash's interruptible wait and group shutdown complete.
cancel_migration() {
    local status="$1" worker="${_worker:-${!:-}}"
    trap '' INT TERM
    stop_migration_worker "$worker"
    if [ -n "$worker" ]; then wait "$worker" 2>/dev/null || true; fi
    exit "$status"
}

trap 'cancel_migration 130' INT
trap 'cancel_migration 143' TERM
set -m
( trap - EXIT INT TERM; migrate "$@" ) &
_worker=$!
set +m
_result=0
wait "$_worker" || _result=$?
if [ "$_result" -gt 128 ]; then cancel_migration "$_result"; fi
exit "$_result"
