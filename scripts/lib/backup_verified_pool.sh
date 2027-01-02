# shellcheck shell=bash
# shellcheck disable=SC2154
# The backup driver owns the DR lock and cleanup of _T2_VERIFY_DIR.

_backup_host_configured() {
    _T2_HOST_DIR="Genesis/${GENESIS_BACKUP_NAS_HOST:-$(hostname)}"
    if [ "$_T2_POOL_MODE" = verified ]; then
        _pool_host_safe "$_T2_HOST_DIR"
    else
        [[ "$_T2_HOST_DIR" =~ ^Genesis/[A-Za-z0-9._-]+$ &&
            "$_T2_HOST_DIR" != Genesis/. && "$_T2_HOST_DIR" != Genesis/.. ]]
    fi
}

_backup_pool_admit() {
    _T2_STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
    _T2_DIR="$_T2_HOST_DIR/$_T2_STAMP"
    case "$_T2_POOL_MODE" in
        flat)
            if [ -n "$_T2_CAPTURE_DIR" ] && [ "$(backend_name)" = local ]; then
                local resolved
                IFS= read -r -d '' resolved < <(_t_ctl realpath -e -z -- "$_BACKEND_LOCAL_ROOT") || return 1
                _backup_capture_disjoint "$_T2_CAPTURE_DIR" "$resolved" || return 1
            fi
            backend_mkdir "$_T2_HOST_DIR" && _backup_reserve_date
            return
            ;;
        verified) ;;
        *) log "WARNING: invalid transcript pool mode"; return 1 ;;
    esac
    if ! $_SQL_FRESH || ! $_SQL_RESTORABLE ||
        [ ! -f data/genesis.sql.gpg ] || [ "$_SQLITE_BACKUP_VERIFIED" != true ] ||
        [ -z "${_BACKUP_PASSPHRASE:-}" ] || [ -n "$_QDRANT_FAILED" ] ||
        [ "$_T2_SOURCE_INCOMPLETE" = true ]; then
        log "WARNING: verified snapshot requires complete sources, a backup passphrase and fresh database backups"
        return 1
    fi
    [ -n "${_T2_VERIFY_DIR:-}" ] || return 1
    local _backend_id
    _pool_destination_identity || return 1
    # Destination identity canonicalizes the mounted root after the Git attempt.
    if [ "$(backend_name)" = local ] && ! _backup_capture_disjoint "$_T2_CAPTURE_DIR" "$_BACKEND_LOCAL_ROOT"; then
        log "WARNING: resolved off-site root overlaps transcript capture, withholding verified snapshot"
        return 1
    fi
    _T2_GENERATION="$(_pool_read_generation "$_T2_HOST_DIR" "$_T2_VERIFY_DIR")" || {
        log "WARNING: verified transcript generation unavailable"
        return 1
    }
    local family="$_T2_HOST_DIR/transcript-verified"
    _T2_OBJECTS="$family/$_T2_GENERATION/objects"
    backend_fence_file "$family/$_T2_GENERATION/generation.json.gpg" &&
        backend_fence_file "$family/active.json.gpg" || return 1
    _backup_pool_retain_flat &&
        _pool_python pool-manifest "$_T2_CAPTURE_DIR" --destination "$_T2_VERIFY_DIR/manifest.gpg" \
            --project="$_CC_PROJECT_ID" \
            --snapshot "$_T2_DIR" --scratch "$_T2_VERIFY_DIR" --generation "$_T2_GENERATION" \
            > "$_T2_VERIFY_DIR/rows" || return 1
    [ "$(tail -n 1 -- "$_T2_VERIFY_DIR/rows")" = . ] || return 1
    _TRANSCRIPT_COUNT=$(wc -l < "$_T2_VERIFY_DIR/rows") || return 1
    _TRANSCRIPT_COUNT=$((_TRANSCRIPT_COUNT - 1))
    backend_check_atomic_new "$_T2_OBJECTS" "$_T2_VERIFY_DIR" || return 1
    _backup_reserve_date &&
        _backup_listing_has backend_list_dirs_strict "$_T2_HOST_DIR" &&
        _backup_listing_has backend_list_dirs_strict "$_T2_DIR"
}

_backup_reserve_date() {
    backend_mkdir_exclusive "$_T2_DIR" || {
        log "WARNING: off-site snapshot could not reserve its exact date"
        return 1
    }
}

_backup_listing_has() {
    local list="$1" target="$2" listing
    listing=$("$list" "${target%/*}") || return 1
    grep -Fxq -- "${target##*/}" <<< "$listing"
}

_backup_capture_disjoint() {
    [[ -n "$1" && -n "$2" && "$2" != / && "$1/" != "$2/"* && "$2/" != "$1/"* ]]
}

_backup_capture_location() {
    local input="$1" relative protected home_real
    [[ "$input" = /* ]] || return 1
    local lexical mount_path=""
    if [ "$(_backend_resolve)" = local ] && [ -n "${GENESIS_BACKUP_LOCAL_PATH:-}" ]; then
        # -ms is lexical only. Reject a direct overlap before probing either path.
        IFS= read -r -d '' mount_path < <(realpath -msz -- "$GENESIS_BACKUP_LOCAL_PATH") || return 1
        IFS= read -r -d '' lexical < <(realpath -msz -- "$input") || return 1
        _backup_capture_disjoint "$lexical" "$mount_path" || return 1
    fi
    [ ! -L "$input" ] || return 1
    IFS= read -r -d '' _T2_CAPTURE_DIR < <(realpath -m -z -- "$input") || return 1
    IFS= read -r -d '' home_real < <(realpath -e -z -- "$HOME") || return 1
    [[ "$_T2_CAPTURE_DIR" = "$home_real/"?* ]] || return 1
    [ -z "$mount_path" ] || _backup_capture_disjoint "$_T2_CAPTURE_DIR" "$mount_path" || return 1
    # Check before running recursive Tier 1 producers, even during rollback.
    for protected in "$BACKUP_DIR" "$GENESIS_DIR" "$HOME/.claude" "$HOME/.genesis" \
        "$_GENESIS_HOME" "$HOME/.ssh" "$GENESIS_BIG_TMP"; do
        [ -n "$protected" ] || continue
        IFS= read -r -d '' relative < <(_t_ctl realpath -m -z -- "$protected") || return 1
        _backup_capture_disjoint "$_T2_CAPTURE_DIR" "$relative" || return 1
    done
    refuse_if_test_fenced_live "$_T2_CAPTURE_DIR"
}

_backup_find_checked() {
    if { [ "$_T2_POOL_MODE" = verified ] && [ -L "$1" ]; } ||
        ! find "$@" -print0 2>/dev/null; then
        printf '%s\0' '//find-failed'
    fi
}

_backup_source_available() {
    local path="$1" kind="$2" status=0
    if [ "$_T2_POOL_MODE" = flat ]; then
        if [ "$kind" = named ]; then [ -f "$path" ]; return; fi
        [ -d "$path" ]
        return
    fi
    python3 - "$path" "$kind" <<'PY' || status=$?
import os
import stat
import sys

try:
    if sys.argv[2] == "named":
        # Like test -f, follow a link to a regular file.
        sys.exit(0 if stat.S_ISREG(os.stat(sys.argv[1]).st_mode) else 3)
    mode = os.lstat(sys.argv[1]).st_mode
except FileNotFoundError:
    sys.exit(3)
except OSError:
    sys.exit(1)
sys.exit(0 if stat.S_ISDIR(mode) else 1)
PY
    case "$status" in
        0) return 0 ;;
        3) return 3 ;;
        *)
            _T2_SOURCE_INCOMPLETE=true
            log "WARNING: required snapshot source cannot be inspected or has the wrong type"
            return 1
            ;;
    esac
}

_backup_source_directory() {
    _backup_source_available "$1" directory
}

_backup_pool_capture() {
    $_ENCRYPT_READY && [ -n "$_T2_CAPTURE_DIR" ] || return 1
    (umask 077; mkdir -p -- "$_T2_CAPTURE_DIR") || return 1
    [ -O "$_T2_CAPTURE_DIR" ] && [ "$(stat -c '%a' -- "$_T2_CAPTURE_DIR")" = 700 ] || return 1
    # Keep plaintext outside recursive Tier 1 sources even on interruption.
    _T2_VERIFY_DIR=$(mktemp -d -p "$_T2_CAPTURE_DIR" .writer.XXXXXXXX) || return 1
    _backup_pool_cleanup() { rm -rf -- "$_T2_VERIFY_DIR"; }
    _pool_python backup "$HOME/.claude/projects" --destination "$_T2_CAPTURE_DIR" \
        --scratch "$_T2_VERIFY_DIR" || return 1
    _TRANSCRIPT_COUNT=$(find "$_T2_CAPTURE_DIR" -maxdepth 1 -type f -name '*.gpg' -printf . | wc -c)
}

_backup_pool_retain_flat() {
    local source staged
    while IFS= read -r -d '' source; do
        [ "$source" != "//find-failed" ] || return 1
        [ -f "$source" ] && [ ! -L "$source" ] || return 1
        [ "$source" = "transcripts/${source##*/}" ] || return 1
        local destination="$_T2_CAPTURE_DIR/${source##*/}"
        if [[ -e "$destination" || -L "$destination" ]]; then
            if [ -L "$destination" ] || ! cmp -s -- "$source" "$destination"; then
                log "WARNING: retained flat capture differs from the seeded copy"
                return 1
            fi
            continue
        fi
        staged=$(mktemp -p "$_T2_CAPTURE_DIR" .flat-stage.XXXXXXXX) || return 1
        if ! cp -pT -- "$source" "$staged" || ! sync -- "$staged" ||
            ! _local_publish_new "$staged" "$destination"; then
            rm -f -- "$staged"
            return 1
        fi
        rm -f -- "$staged" || return 1
    done < <(_backup_find_checked transcripts -mindepth 1 -name '*.gpg')
}

_backup_tier2_put() {
    if [ "$_T2_POOL_MODE" = flat ]; then
        backend_put "$@"
        return
    fi
    local source="$1" target="$2" readback="$_T2_VERIFY_DIR/core-readback"
    local relative="${target#"$_T2_DIR"/}"
    _backup_restore_can_select "$relative" || return 1
    case "$relative" in
        # Failed vault runs intentionally carry their last-good copy as a gap.
        "creds/$PAYMENT_VAULT_LAST_GOOD") ;;
        memory/*.gpg|eval/*.gpg|creds/*.gpg|secrets/*.gpg|identity/*.gpg|user_config/*.gpg|claude_history/*.gpg)
            # Use restore's authenticated decoder. A successful bare gpg
            # exit alone does not prove the input was encrypted.
            printf '%s' "$_BACKUP_PASSPHRASE" | python3 \
                "$_SCRIPT_DIR/../src/genesis/guardian/cred_integrity.py" \
                decrypt-backup-stream "$source" >/dev/null 2>&1 || {
                log "WARNING: snapshot core ciphertext cannot be read with the current passphrase"
                return 1
            }
            ;;
        claude_backup/claude_backup.tar)
            local _cb_verify_dir _cb_prev_umask _cb_member _cb_ok=true _cb_count=0
            _cb_prev_umask="$(umask)"
            umask 077
            _cb_verify_dir="$(mktemp -d -p "$_T2_VERIFY_DIR" claude-verify.XXXXXXXX)" || {
                umask "$_cb_prev_umask"
                log "WARNING: cannot create private staging dir to verify snapshot claude_backup archive"
                return 1
            }
            if ! tar -xf "$source" -C "$_cb_verify_dir" >/dev/null 2>&1; then
                rm -rf -- "$_cb_verify_dir"
                umask "$_cb_prev_umask"
                log "WARNING: snapshot claude_backup archive is not a readable tar"
                return 1
            fi
            while IFS= read -r -d '' _cb_member; do
                if [ "$_cb_member" = "//find-failed" ] || [ ! -f "$_cb_member" ] || [ -L "$_cb_member" ]; then
                    _cb_ok=false
                    break
                fi
                _cb_count=$(( _cb_count + 1 ))
                if ! printf '%s' "$_BACKUP_PASSPHRASE" | python3 \
                    "$_SCRIPT_DIR/../src/genesis/guardian/cred_integrity.py" \
                    decrypt-backup-stream "$_cb_member" >/dev/null 2>&1; then
                    _cb_ok=false
                    break
                fi
            done < <(_backup_find_checked "$_cb_verify_dir" -name '*.gpg')
            rm -rf -- "$_cb_verify_dir"
            umask "$_cb_prev_umask"
            if ! $_cb_ok || [ "$_cb_count" -eq 0 ]; then
                log "WARNING: snapshot claude_backup archive member cannot be read with the current passphrase"
                return 1
            fi
            ;;
    esac
    backend_put_atomic_new "$source" "$target" "$_T2_VERIFY_DIR" || true
    backend_get_probe "$target" "$readback" && cmp -s -- "$source" "$readback" &&
        backend_fence_file "$target" || return 1
    case "$relative" in
        COMPLETE) _backup_listing_has backend_list_strict "$target" ;;
        "extra/${_T2_CONFIG_ARCHIVE:-}") _T2_VERIFIED_PATHS+=("$target") ;;
        extra/*)
            # Extras use the existing per-archive gap reporting, independently
            # of the required inventory and the final receipt.
            _backup_listing_has backend_list_strict "${target%/*}" &&
                _backup_listing_has backend_list_strict "$target"
            ;;
        *) _T2_VERIFIED_PATHS+=("$target") ;;
    esac
}

_backup_verify_core_inventory() {
    local target parent name listing
    local -A inventoried=() visible=() checked=()
    for target in "${_T2_VERIFIED_PATHS[@]}"; do
        while [ "$target" != "$_T2_DIR" ] && [ -z "${checked[$target]:-}" ]; do
            parent=${target%/*}
            if [ -z "${inventoried[$parent]:-}" ]; then
                listing=$(backend_list_strict "$parent") || return 1
                while IFS= read -r name; do visible["$parent/$name"]=1; done <<< "$listing"
                inventoried["$parent"]=1
            fi
            [ -n "${visible[$target]:-}" ] || return 1
            checked["$target"]=1
            target=$parent
        done
    done
}

_backup_restore_can_select() {
    local path="$1"
    # Mirror the existing reader's component scopes. Any other payload remains
    # unconfirmed until the reader can select it during disaster recovery.
    case "$path" in
        # Restore excludes these basenames at every depth and handles only
        # the top-level vault archives through its dedicated checks.
        "creds/ssh/$PAYMENT_VAULT_ARCHIVE"|"creds/ssh/$PAYMENT_VAULT_LAST_GOOD") return 1 ;;
        COMPLETE|TRANSCRIPT_POOL|transcripts/manifest-v2.json.gpg|data/genesis.sql.gpg|secrets/secrets.env.gpg|claude_backup/claude_backup.tar|claude_history/history.jsonl.gpg)
            return 0 ;;
        qdrant/*) [[ "$path" =~ ^qdrant/[A-Za-z0-9._-]+\.snapshot\.gpg$ ]] ;;
        config_overrides/*) [[ "$path" =~ ^config_overrides/[A-Za-z0-9._-]+\.local\.yaml$ ]] ;;
        identity/*|user_config/*) [[ "$path" =~ ^(identity|user_config)/[A-Za-z0-9_][A-Za-z0-9._-]*\.gpg$ ]] ;;
        *) [[ "$path" =~ ^(memory|eval|eval/golden|creds|creds/ssh|extra)/[A-Za-z0-9._-]+\.gpg$ ]] ;;
    esac
}

_backup_tier1_index_safe() {
    local range=HEAD found ref
    local -a paths=(data transcripts extra .extra-manifest .extra-manifest.tmp)
    found=$(git ls-files -- "${paths[@]}") || return 1
    [ -z "$found" ] && git diff --cached --quiet -- "${paths[@]}" || return 1
    if git rev-parse --verify --quiet 'HEAD^{commit}' >/dev/null; then
        if git rev-parse --verify --quiet '@{u}^{commit}' >/dev/null; then range='@{u}..HEAD'; fi
        found=$(git log --full-history -m --format=%H "$range" -- "${paths[@]}") || return 1
    else
        ref=$(git symbolic-ref --quiet HEAD) || return 1
        [[ "$ref" = refs/heads/* ]] || return 1
        found=$(git for-each-ref --format='%(refname)' "$ref") || return 1
    fi
    [ -z "$found" ]
}

_backup_tier1_stage() {
    local candidates git_dir rc=0
    local -a exclude=(':(exclude,top)data' ':(exclude,top)transcripts' ':(exclude,top)extra'
        ':(exclude,top).extra-manifest' ':(exclude,top).extra-manifest.tmp')
    git_dir=$(git rev-parse --absolute-git-dir) || return 1
    candidates=$(mktemp -p "$git_dir" tier1-paths.XXXXXXXX) || return 1
    if ! git ls-files --cached --others --exclude-standard -z -- . "${exclude[@]}" > "$candidates"; then
        rc=1
    elif [ -s "$candidates" ]; then
        git --literal-pathspecs add -A --pathspec-from-file="$candidates" --pathspec-file-nul || rc=1
    fi
    rm -f -- "$candidates" || return 1
    return "$rc"
}

_backup_tier2_mkdir() {
    if ! backend_mkdir "$@"; then
        log "WARNING: could not create snapshot payload directory"
        _T2_OK=false
    fi
}

_backup_complete_receipt() {
    local name
    printf 'genesis-snapshot 1\n' || return 1
    if [ "$_T2_POOL_MODE" = verified ]; then
        printf 'transcript-pool 1\ntranscript-pool-format 2\ntranscript-pool-generation %s\n' "$_T2_GENERATION" || return 1
        for name in "${_T2_OMITTED_CREDS[@]}"; do
            printf 'omitted creds/%s\n' "$name" || return 1
        done
        # Unlike the fixed names above, SSH basenames can identify people.
        if [ "$_T2_OMITTED_SSH" -gt 0 ]; then
            printf 'omitted ssh %s\n' "$_T2_OMITTED_SSH" || return 1
        fi
    fi
    for name in "${_EXTRA_UPLOADED[@]}"; do printf 'extra %s\n' "$name" || return 1; done
    for name in "${_EXTRA_SKIP_LABELS[@]}"; do printf 'skipped %s\n' "$name" || return 1; done
    for name in "${_EXTRA_PARTIAL_LABELS[@]}"; do printf 'partial %s\n' "$name" || return 1; done
    case "$_PV_STATUS" in
        ok|absent) ;;
        *) printf 'payment_vault %s\n' "$_PV_STATUS" || return 1 ;;
    esac
}

_backup_pool_objects() {
    local _work="$_T2_VERIFY_DIR" inventory name object size remote rc complete=false
    inventory=$(backend_list_strict "$_T2_OBJECTS") || return 1
    local -A listed=()
    while IFS= read -r object; do
        if [[ "$object" =~ ^[0-9]+-[a-f0-9]{64}\.gpg$ ]]; then listed["$object"]=1; fi
    done <<< "$inventory"
    while IFS=$'\t' read -r name object size; do
        if [ "$name" = . ]; then
            complete=true
            break
        fi
        [ -z "${listed["$object"]:-}" ] || continue
        remote="$_T2_OBJECTS/$object"
        rc=0
        backend_get_probe "$remote" "$_work/seed-final" || rc=$?
        case "$rc" in
            0) _seed_verify_object "$_work/seed-final" "$object" "$size" || return 1 ;;
            3) _seed_install_object "$_T2_CAPTURE_DIR/$name" "$remote" "$object" "$size" || return 1 ;;
            *) return 1 ;;
        esac
        listed["$object"]=1
    done < "$_work/rows"
    $complete || return 1
    printf 'transcript-pool 1\n' > "$_work/pool-marker" || return 1
    _backup_tier2_put "$_work/manifest.gpg" "$_T2_DIR/transcripts/manifest-v2.json.gpg" &&
        _backup_tier2_put "$_work/pool-marker" "$_T2_DIR/TRANSCRIPT_POOL"
}

_backup_pool_final_pass() {
    local object size count=0 bytes=0
    # The approved manifest uses one row per capture. Read each distinct
    # object once in the final pass, even when several capture names share it.
    awk -F '\t' '$0 == "." {complete=1; next} !seen[$2]++ {print $2 "\t" $3}
        END {if (!complete) exit 1; print "."}' "$_T2_VERIFY_DIR/rows" > "$_T2_VERIFY_DIR/objects" || return 1
    local -a objects=() sizes=()
    while IFS=$'\t' read -r object size; do
        if [ "$object" = . ]; then
            [ "$count" -eq 0 ] || _backup_pool_verify_group "${objects[@]}" -- "${sizes[@]}"
            return "$?"
        fi
        if [ "$count" -gt 0 ] && { [ "$count" -ge 24 ] || [ "$((bytes + size))" -gt 134217728 ]; }; then
            _backup_pool_verify_group "${objects[@]}" -- "${sizes[@]}" || return 1
            objects=() sizes=() count=0 bytes=0
        fi
        objects+=("$object") sizes+=("$size")
        count=$((count + 1)) bytes=$((bytes + size))
    done < "$_T2_VERIFY_DIR/objects"
    return 1
}

_backup_pool_verify_group() (
    local -a objects=() sizes=()
    while [ "$1" != -- ]; do objects+=("$1"); shift; done
    shift
    sizes=("$@")
    local scratch commands="" object payload index
    scratch=$(mktemp -d -p "$_T2_VERIFY_DIR" final-group.XXXXXXXX) || return 1
    trap 'rm -rf -- "$scratch"' EXIT
    if [ "$(backend_name)" = smb ]; then
        _smb_paths_ok "$scratch" || return 1
        for object in "${objects[@]}"; do
            [[ "$object" =~ ^[0-9]+-[a-f0-9]{64}\.gpg$ ]] || return 1
            commands+="get \"$object\" \"$scratch/$object\";"
        done
        local _SMB_OP_TIMEOUT="$_BACKEND_XFER_TIMEOUT"
        # A grouped client's last status cannot speak for earlier GETs.
        _smb_checked_command "$_T2_OBJECTS" "$commands" >/dev/null || true
    fi
    for index in "${!objects[@]}"; do
        object="${objects[$index]}"
        [[ "$object" =~ ^[0-9]+-[a-f0-9]{64}\.gpg$ ]] || return 1
        payload="$scratch/$object"
        if [ ! -f "$payload" ] || ! _seed_verify_object "$payload" "$object" "${sizes[$index]}" >/dev/null 2>&1; then
            backend_get_probe "$_T2_OBJECTS/$object" "$payload" &&
                _seed_verify_object "$payload" "$object" "${sizes[$index]}" || return 1
        fi
        backend_fence_file "$_T2_OBJECTS/$object" || return 1
    done
)
