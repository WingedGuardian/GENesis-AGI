# shellcheck shell=bash
# shellcheck disable=SC2154
# The migration launcher owns the DR lock, deadline and private scratch.
_seed_python() {
    printf '%s' "$_BACKUP_PASSPHRASE" | python3 "$_SCRIPT_DIR/lib/transcript_seed.py" "$@"
}

_seed_verify_object() {
    python3 "$_SCRIPT_DIR/lib/transcript_archive.py" pool-verify "$1" --object-id "$2" --size "$3"
}

_seed_install_object() {
    local source="$1" remote="$2" object="$3" size="$4"
    # A private copy binds staging to the inventory if the capture changes.
    [ -f "$source" ] && [ ! -L "$source" ] &&
        cp --reflink=auto -- "$source" "$_work/seed-source" &&
        _seed_verify_object "$_work/seed-source" "$object" "$size" || return 1
    backend_put_atomic_new "$_work/seed-source" "$remote" "$_work" || true
    # Success and uncertain promotion both require evidence at the final name.
    backend_get_probe "$remote" "$_work/seed-final" &&
        _seed_verify_object "$_work/seed-final" "$object" "$size" &&
        backend_fence_file "$remote"
}

_run_seed_batch() {
    local action="$1" generation="$2" batch="$3" input="$4"
    shift 4
    local directory="$_family/$generation" fresh=false export_dir="" rc=0 incomplete=0
    local name object size row remote downloaded
    local -a chosen=() bind=()
    refuse_if_test_fenced_live "$input" || return 97

    if [ "$batch" = new ]; then
        fresh=true
        batch="$(python3 -c 'import secrets; print(secrets.token_hex(16))')" || return 1
    fi
    local inventory="$directory/seeds/$batch.json.gpg"
    bind=(--host "$_host" --generation "$generation" --batch "$batch")
    if [ "$action" = seed ]; then printf '%s\n' "$batch"; fi

    if $fresh; then
        for row in "$@"; do chosen+=("--name=$row"); done
        _seed_python write "$input" "$_work" --target "$_work/seed-inventory" \
            "${bind[@]}" "${chosen[@]}" >/dev/null || fail "seed inventory could not be built"
        ensure_directory "$directory/seeds" || fail "seed inventory directory unavailable"
        backend_check_atomic_new "$directory/seeds" "$_work" || fail "seed publication cannot prove create-only support"
        publish_record "$_work/seed-inventory" "$inventory" || fail "seed inventory publication unconfirmed"
    fi
    backend_get_probe "$inventory" "$_work/seed-inventory-download" || fail "seed inventory unavailable"
    if $fresh; then
        cmp -s -- "$_work/seed-inventory" "$_work/seed-inventory-download" \
            || fail "published seed inventory differs from the prepared inventory"
    fi
    _seed_python read "$_work/seed-inventory-download" "$_work" "${bind[@]}" > "$_work/seed-rows" \
        || fail "seed inventory could not be authenticated"
    if [ "$action" = seed ]; then
        backend_fence_file "$inventory" || fail "seed inventory could not be made durable"
    fi

    if [ "$action" = export ]; then
        export_dir="$(mktemp -d -p "$input" "seed-export-$batch.XXXXXXXX")" \
            || fail "private seed export directory could not be created"
        printf '%s\n' "$export_dir"
    fi
    local checked_objects=false all_rows_read=false
    while IFS=$'\t' read -r name object size; do
        if [ "$name" = . ]; then
            all_rows_read=true
            break
        fi
        remote="$directory/objects/$object"
        downloaded="$_work/seed-download"
        rc=0
        backend_get_probe "$remote" "$downloaded" || rc=$?
        if [ "$rc" -eq 0 ]; then
            if [ "$action" = export ]; then
                _seed_python export "$downloaded" "$_work" --target "$export_dir/$name" \
                    --object-id "$object" --size "$size" || rc=1
            else
                _seed_verify_object "$downloaded" "$object" "$size" &&
                    backend_fence_file "$remote" || rc=1
            fi
        # A retry needs frozen inputs only for confirmed missing objects.
        # The writer also calls _seed_install_object with live captures.
        elif [ "$rc" -eq 3 ] && [ "$action" = seed ] &&
            { $fresh || python3 "$_SCRIPT_DIR/lib/transcript_seed.py" check-frozen "$input/$name" "$_work"; }; then
            if ! $checked_objects; then
                backend_check_atomic_new "$directory/objects" "$_work" \
                    || fail "object publication cannot prove create-only support"
                checked_objects=true
            fi
            _seed_install_object "$input/$name" "$remote" "$object" "$size" && rc=0
        fi
        rm -f -- "$downloaded" "$_work/seed-source" "$_work/seed-final"
        if [ "$rc" -ne 0 ]; then
            printf 'transcript seed: unresolved %s\n' "$name" >&2
            incomplete=$((incomplete + 1))
        fi
    done < "$_work/seed-rows"
    $all_rows_read || fail "seed inventory row read was incomplete"
    [ "$incomplete" -eq 0 ]
}
