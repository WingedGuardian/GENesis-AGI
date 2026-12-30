# shellcheck shell=bash
# shellcheck disable=SC2154  # _git_dir and _SERVING_COMMIT_PY are the caller's (below)
# deploy_status.sh — what genesis-server runs, read without changing anything.
#
# Sourced by scripts/deploy_code_only.sh, for its status mode (the validation
# bracket's reading) and for its deploy decisions. Every git call here passes
# --no-optional-locks: status runs beside other sessions' deploys and must not
# take the index lock a merge needs.
#
# The caller sets:
#   GENESIS_ROOT         the checkout
#   _git_dir             its git directory (the reflog is <that>/logs/HEAD)
#   _SERVING_COMMIT_PY   the source of scripts/lib/serving_commit.py, read at
#                        the caller's start so a merge cannot swap it mid-run
#   _server_outside_unit succeeds (setting _OUTSIDE_PID) when a server runs
#                        outside the unit; defined by deploy_code_only.sh
#
# The files under scripts/ the server itself consumes, in two kinds, each with
# the call site that consumes it. tests/test_scripts/
# test_deploy_status_runtime_scripts.py fails when src/genesis references a
# scripts/ file, in the shapes that test parses, that is neither listed here nor
# exempted there with a reason.
#
# Imported once and kept, so a new copy loads only with a restart:
_RUNTIME_RELOAD_SCRIPTS=(
    scripts/hooks/secret_scrub.py    # retained by transcript_analytics.scrub
    scripts/lib/index_marker.py      # imported by surplus/jobs/gitnexus.py (and disk_reclaim.py)
    scripts/lib/index_marker_cli.py  # retained queue CLI dispatch through the facade loader
    scripts/lib/index_marker_legacy.py # retained by index_marker's registered sibling loader
    scripts/lib/index_marker_legs.py # retained provider-leg transactions on that connection
    scripts/lib/index_marker_retry.py # retained supervised grant and settlement transactions
    scripts/lib/index_marker_recovery.py # retained provider safety and control-completion transactions
    scripts/lib/index_marker_execution.py # retained native journal transactions on that connection
    scripts/lib/code_intel_execution.py # retained report validator imported by the queue
    scripts/lib/code_intel_scope.py # retained original-lifetime collector loaded by queue gates
    scripts/lib/code_intel_cbm_admission.py # retained by that report validator as well as fresh managed calls
    scripts/hooks/worktree_claim.py  # loaded at import by observability/worktree_ownership_config.py
)
# Read or run afresh on every use, so a new copy is live at once, no restart:
_RUNTIME_FRESH_SCRIPTS=(
    scripts/lib/harness_align.py            # run by util/codex_cli.py on every managed dispatch
    scripts/ci/codex_qualification_pin.toml # read by that child before executing Codex
    scripts/disk_reclaim.py               # run by autonomy/remediation.py
    scripts/cc-slot.sh                    # run by board/launcher (a systemd-run unit per launch)
    scripts/premise_gate.py               # run by board/launcher/probes.py per Build move
    scripts/cc_exit_capture.sh            # run in every cc-slot.sh pane when claude exits
    scripts/slot_exec.sh                  # run by cc-slot.sh to give each claude its own scope
    scripts/hooks/plan_doc.py             # imported by premise_gate.py
    scripts/hooks/plan_premise_gate.py    # imported by premise_gate.py
    scripts/issue_labels.py               # imported by premise_gate.py
    scripts/lib/live_checkout.py          # run by dashboard/routes/updates.py before an update
    scripts/lib/managed_units.py          # run by dashboard/routes/updates.py for the update status card
    scripts/lib/update_state_guard.py     # loaded by dashboard/routes/updates.py for /apply and the progress poll, and by observability/snapshots/deploy_health.py
    scripts/lib/live_move_repair.py       # loaded afresh by observability/snapshots/deploy_health.py (its report loader) on every snapshot
    scripts/lib/live_repair_kit.py        # loaded afresh by observability/snapshots/deploy_health.py (the kit's status) on every snapshot
    scripts/hooks/bash_allowlist_guard.sh # run through .claude/hooks/genesis-hook by cc/invoker.py
    scripts/hooks/bash_allowlist_lib.sh   # sourced by bash_allowlist_guard.sh on every run
    scripts/lib/deploy_marker.sh          # sourced by observability/snapshots/deploy_health.py's main-checkout probe on every snapshot, and by update_state_guard.py
    scripts/lib/deploy_checkout.sh        # sourced by the same probe (its dirty-tree predicate), and by update_state_guard.py
    scripts/hooks/main_checkout_guard.py  # registered by cc/invoker.py for dispatched sessions
    scripts/hooks/hook_input.py           # imported by main_checkout_guard.py on every run
    scripts/hooks/hook_output.py          # imported by main_checkout_guard.py to emit a note
    scripts/hooks/turn_deadline_hook.py   # registered by cc/turn_deadline.py (through cc/invoker.py) for same-owner managed turns; run afresh on every tool call
    scripts/hooks/resume_mark_strip.py    # imported by cc/resume_marker/sweep.py in each morning sweep's child process
    scripts/lib/disk_guardian.sh          # sourced by util/disk_headroom.py on every free-space check
    scripts/tmp_watchgod.sh               # sourced by util/disk_headroom.py for the watchdog's tiers
    scripts/lib/serving_commit.py         # loaded afresh by memory/graph_census.py on every hourly census
    scripts/hooks/secret_values.py        # loaded afresh by memory/ruling_judge.py on every judge run
    scripts/codebase_managed.py           # run by infra_profile/codebase_mcp.py (`status`) on every profile refresh
    scripts/lib/codebase_managed_unit.py  # imported by codebase_managed.py on every run
    scripts/lib/code_intel_cbm_worker.py  # imported by codebase_managed.py (the pinned BUILD)
    scripts/lib/cbm_disable_file.sh       # run by infra_profile/codebase_mcp.py to resolve the opt-out path
    scripts/db_integrity_check.sh         # run by db/background_check.py (its own unit) after a boot that deferred its check
    # lib/ files the listed shell scripts above source on every run:
    scripts/lib/gnu_timeout.sh            # sourced by cc-slot.sh and slot_exec.sh
    scripts/lib/alert_queue.sh            # sourced by tmp_watchgod.sh and db_integrity_check.sh
    scripts/lib/tmp_liveness.sh           # sourced by tmp_watchgod.sh
    scripts/lib/watchgod_act.sh           # sourced by tmp_watchgod.sh
    scripts/lib/watchgod_oom.sh           # sourced by tmp_watchgod.sh
    scripts/lib/watchgod_records.sh       # sourced by tmp_watchgod.sh
    scripts/lib/watchgod_reserve.sh       # sourced by tmp_watchgod.sh
    scripts/lib/watchgod_runaway.sh       # sourced by tmp_watchgod.sh
    scripts/lib/wg_proc.py                # run by watchgod_runaway.sh (and watchgod_act.sh) to read /proc
    scripts/lib/watchgod_signal.sh        # sourced by tmp_watchgod.sh
    scripts/lib/db_contain.sh             # sourced by db_integrity_check.sh (its contain step)
    scripts/lib/telegram_direct.sh        # sourced by db_integrity_check.sh (its direct critical alert)
    scripts/lib/secrets_path.sh           # sourced by db_integrity_check.sh (the secrets file its alert reads)
    scripts/lib/load_secrets.sh           # sourced by db_integrity_check.sh (reads that file as data)
    # Not under scripts/, but the same kind: cc/invoker.py runs the allowlist
    # guard through this launcher in the server, and reads its exit code.
    .claude/hooks/genesis-hook
    # Same kind again: secret_values.py (fresh-listed above, for the ruling
    # judge) loads this plugin helper afresh by path on every run, so a pull
    # changing it voids validation just like a change to its loader (#5386).
    plugins/genesis-secret-redact/bin/known_values.py
)
# The paths the server LOADS: the editable install imports src/ from disk,
# startup reads config/, pyproject.toml is the install's own metadata, plus the
# scripts it keeps imported. This list decides the deploy's restart-skip
# (_runtime_held) and the pending report; adding a path can only make the
# deploy skip a restart LESS often.
_RUNTIME_PATHS=(src config pyproject.toml "${_RUNTIME_RELOAD_SCRIPTS[@]}")
# Everything a validation's result can depend on: what it loads, plus the
# scripts it runs afresh. runtime-edits, runtime-overrides and the bracket read
# this; nothing here asks for a restart.
_OBSERVED_PATHS=("${_RUNTIME_PATHS[@]}" "${_RUNTIME_FRESH_SCRIPTS[@]}")

_git_ro() { git --no-optional-locks -C "$GENESIS_ROOT" "$@"; }

# Does genesis-server run in THIS checkout? The unit fixes its working directory
# (and the secrets.env beside it) separately from its python, so a unit left
# behind by a moved checkout can run this venv from another tree. Unreadable is
# "no". Sets _UNIT_DIR.
_unit_dir_is_ours() {
    _UNIT_DIR="$(systemctl --user show genesis-server -p WorkingDirectory --value 2>/dev/null || true)"
    [ -n "$_UNIT_DIR" ] && [ "$(realpath -m "$_UNIT_DIR")" = "$(realpath -m "$GENESIS_ROOT")" ]
}

# Sets SERVING to the commit the server booted from, or empty with SERVING_WHY
# saying why it is unknown, and SERVING_HELD to that commit and every commit HEAD
# has held since, one per line. It is read from HEAD's reflog at the unit's start
# time (ActiveState and the start come from `systemctl show`, never `is-active`,
# and no date is parsed: --timestamp=unix). It is the tree at boot, as far as
# git records it: an uncommitted edit present at boot and reverted since is
# invisible to it.
_read_serving() {
    local state boot cutoff out rc=0 crc=0
    SERVING=""
    SERVING_WHY=""
    SERVING_HELD=""
    state="$(systemctl --user show genesis-server -p ActiveState --value 2>/dev/null || true)"
    if [ "$state" != active ]; then
        SERVING_WHY="genesis-server is not running (${state:-state unreadable})"
        return 0
    fi
    # This checkout's reflog says what THIS checkout held; a unit running in
    # another directory booted from that one's.
    if ! _unit_dir_is_ours; then
        SERVING_WHY="genesis-server runs in ${_UNIT_DIR:-an unreadable working directory}, not $GENESIS_ROOT"
        return 0
    fi
    boot="$(systemctl --user show genesis-server -p ActiveEnterTimestamp --timestamp=unix --value 2>/dev/null || true)"
    boot="${boot#@}"
    case "$boot" in
        ''|*[!0-9]*)
            SERVING_WHY="cannot read genesis-server's start time in unix seconds (--timestamp=unix needs systemd 248 or newer)"
            return 0 ;;
    esac
    # Before this cutoff git may have expired unreachable reflog entries (a
    # detour, as a pair). git resolves the setting itself; unset means its
    # 30-day default (git exits 1), and a value it cannot read (git exits 128)
    # leaves the cutoff empty, which the reader answers as unknown.
    cutoff="$(_git_ro config --type=expiry-date gc.reflogExpireUnreachable 2>/dev/null)" || crc=$?
    case "$crc" in
        0) ;;
        1) cutoff=$(( $(date +%s) - 30 * 86400 )) ;;
        *) cutoff="" ;;
    esac
    # -I -S: the checkout this runs from can hold unmerged code (`live`), and a
    # PYTHONPATH or a venv .pth into its src/ would otherwise import from it.
    out="$(python3 -I -S -c "$_SERVING_COMMIT_PY" --held "$_git_dir/logs/HEAD" "$boot" \
        "$(_git_ro rev-parse HEAD)" "$cutoff" 2>/dev/null)" || rc=$?
    if [ "$rc" -eq 0 ] && [ -n "$out" ]; then
        SERVING="${out%%$'\n'*}"
        SERVING_HELD="$out"
    else
        SERVING_WHY="${out#unknown: }"
        [ -n "$SERVING_WHY" ] || SERVING_WHY="the reflog reader failed"
    fi
}

# _runtime_same <a> <b>: do two commits hold the same files under what the
# server loads? Exit 0 same, 1 different, 2 cannot tell. A commit that changes
# only docs, or hooks and scripts the server does not keep imported, needs no
# restart (the bracket still sees one the server runs afresh).
_runtime_same() {
    local rc=0
    _git_ro diff --quiet "$1" "$2" -- "${_RUNTIME_PATHS[@]}" 2>/dev/null || rc=$?
    case "$rc" in
        0) return 0 ;;
        1) return 1 ;;
        *) return 2 ;;
    esac
}

# _runtime_held <commit>: are the files the server loads still the ones it booted
# from, at <commit> AND at every commit HEAD has held since the boot? The server
# imports src/ lazily, so a module can load from any tree HEAD held, and a later
# commit that restores the boot's files does not unload it: the two ends alone
# cannot say. Exit 0 yes, 1 no (_HELD_OTHER names the commit that differs, and
# _HELD_DETOUR is set when it is one HEAD held on the way, not <commit>), 2 cannot
# tell. Expects _read_serving to have found SERVING.
_runtime_held() {
    local c rc unsure=""
    _HELD_OTHER=""
    _HELD_DETOUR=""
    rc=0
    _runtime_same "$SERVING" "$1" || rc=$?
    case "$rc" in
        0) ;;
        1) _HELD_OTHER="$1"; return 1 ;;
        *) unsure=1 ;;
    esac
    while IFS= read -r c; do
        [ -n "$c" ] || continue
        rc=0
        _runtime_same "$SERVING" "$c" || rc=$?
        case "$rc" in
            0) ;;
            1) _HELD_OTHER="$c"; _HELD_DETOUR=1; return 1 ;;
            *) unsure=1 ;;
        esac
    done <<< "$SERVING_HELD"
    [ -z "$unsure" ] || return 2
}

# The server-loaded changes the running server has not loaded, between the
# commit it booted from and HEAD. When that commit is unknown, <fallback-from>
# (this run's pull range) is used instead, and said so. Addressed to the session
# that ran the command: it names the next step and pages nobody. The step is a
# restart unless the caller sets _PENDING_NEXT (a restart that would refuse).
# shellcheck disable=SC2120  # the fallback is optional: status passes none
_report_pending() {
    local fallback_from="${1:-}" head from changed
    head="$(_git_ro rev-parse HEAD)"
    _read_serving
    if [ -n "$SERVING" ]; then
        echo "  The server booted from $SERVING; the tree is at $head."
        from="$SERVING"
    else
        echo "  The commit the server booted from is unknown: $SERVING_WHY."
        if [ -n "$fallback_from" ] && [ "$fallback_from" != "$head" ]; then
            echo "  Showing what this pull changed instead ($fallback_from..$head)."
            from="$fallback_from"
        else
            return 0
        fi
    fi
    changed="$(_git_ro diff --no-renames --name-only "$from" "$head" -- "${_RUNTIME_PATHS[@]}")" \
        || { echo "  NOTE: cannot list the changes since $from."; return 0; }
    if [ -z "$changed" ]; then
        if [ -n "$SERVING" ]; then
            local rc=0
            _runtime_held "$head" || rc=$?
            if [ "$rc" -eq 1 ]; then
                echo "  The files the server loads match its boot commit again, but since the boot"
                echo "  HEAD has held other runtime files (at ${_HELD_OTHER:0:12}). The server imports src/"
                echo "  lazily, so it may run some of them until it restarts."
                echo "  Next step, once no validation holds the lock: ${_PENDING_NEXT:-scripts/deploy_code_only.sh restart}"
                return 0
            elif [ "$rc" -ne 0 ]; then
                echo "  NOTE: cannot compare every commit HEAD has held since the boot with the boot commit."
                return 0
            fi
        fi
        echo "  Nothing the server loads (src/, config/, pyproject.toml, the scripts it keeps imported) has changed since then."
        return 0
    fi
    echo "  PENDING: the running server has not loaded these changes. It imports src/ lazily,"
    echo "  so until it restarts it can run a mix of old and new code:"
    echo "$changed" | sed 's/^/          /'
    echo "  Next step, once no validation holds the lock: ${_PENDING_NEXT:-scripts/deploy_code_only.sh restart}"
    echo "  (launch it detached; the header of the script has the command)."
}

# Uncommitted edits to what the server loads or runs: a tracked edit or an
# untracked module there runs without moving HEAD. Prints "none", the first
# paths, or "unreadable".
_runtime_edits() {
    local st
    st="$(_git_ro status --porcelain --no-renames --untracked-files=all \
        -- "${_OBSERVED_PATHS[@]}" 2>/dev/null)" || { echo unreadable; return 0; }
    if [ -z "$st" ]; then
        echo none
    else
        printf '%s paths: %s\n' "$(printf '%s\n' "$st" | wc -l)" \
            "$(printf '%s\n' "$st" | cut -c4- | head -n 5 | paste -sd ' ' -)"
    fi
}

# The IGNORED files under what the server loads — a config/*.local.yaml override,
# a local module — which git status never lists, so runtime-edits cannot see an
# edit to one. Prints "none", "<n> files, <fingerprint of paths and contents>", or
# "unreadable". Left out: bytecode, and the files the running server rewrites on
# its own schedule (.gitignore marks them generated: the procedure trigger cache
# hourly, the two identity syntheses, the generated MCP configs). With them in,
# every validation longer than an hour would read as changed. A file the server
# starts rewriting later fails safe: validations read invalid, never valid.
# Also in: the user-directory overlays (<name>.local.yaml under ~/.genesis/config),
# which the loaders PREFER to the checkout's (src/genesis/_config_overlay.py,
# _resolve_overlay_path), where the dashboard's settings writes land, and which
# some consumers reread live. Only those: other files the server reads from that
# directory (a user outreach.yaml, genesis.yaml, modules/) are NOT fingerprinted,
# and the header of deploy_code_only.sh lists them among what the bracket cannot
# see. A dangling overlay link is skipped, as the loader's is_file() skips it.
_RUNTIME_OVERRIDES_SKIP='(^|/)__pycache__/|\.py[co]$|^config/\.generated/|^config/procedure_triggers\.(yaml|json)$|^src/genesis/identity/(USER_KNOWLEDGE|TRIAGE_CALIBRATION)\.md$'
_USER_OVERLAY_DIR="$HOME/.genesis/config"
_runtime_overrides() {
    local raw list hashes overlays=""
    raw="$(_git_ro ls-files -z --others --ignored --exclude-standard \
        -- "${_OBSERVED_PATHS[@]}" 2>/dev/null | tr '\0' '\n')" || { echo unreadable; return 0; }
    if [ -d "$_USER_OVERLAY_DIR" ]; then
        overlays="$(find -L "$_USER_OVERLAY_DIR" -maxdepth 1 -name '*.local.yaml' -type f \
            2>/dev/null)" || { echo unreadable; return 0; }
    fi
    list="$( { printf '%s\n' "$raw" | grep -vE "$_RUNTIME_OVERRIDES_SKIP"; printf '%s\n' "$overlays"; } \
        | grep -v '^$' | LC_ALL=C sort || true)"
    if [ -z "$list" ]; then
        echo none
        return 0
    fi
    hashes="$(printf '%s\n' "$list" | _git_ro hash-object --stdin-paths 2>/dev/null)" \
        || { echo unreadable; return 0; }
    printf '%s files, %s\n' "$(printf '%s\n' "$list" | wc -l)" \
        "$(paste -d ' ' <(printf '%s\n' "$hashes") <(printf '%s\n' "$list") | sha256sum | cut -c1-16)"
}

# ── The validation bracket ────────────────────────────────────────────
# A validation against the live server takes a token from `status` at its start
# and runs `status --verify <token>` at its end. The token names what the server
# runs, and exists only when a validation can run against it: the server is up,
# its boot commit is known, HEAD's runtime files are the ones it booted from (and
# were at every commit HEAD held since the boot: the server imports lazily, so a
# detour's modules can still be loaded after a commit restores the files), no
# uncommitted edit sits under what it loads, and every field is readable.
# Otherwise it is "unknown (<why>)", which no token equals. The same token at the
# end means nothing the server runs changed: no restart (boot commit, MainPID,
# systemd invocation, which a reused pid cannot fake), no change to the runtime
# files (HEAD may move over docs, or hooks the server never runs), no change at
# HEAD to a script the
# server runs afresh (_RUNTIME_FRESH_SCRIPTS: a pull of one voids the token but
# needs no restart), no edit to an ignored override or a user overlay. A
# TRIPWIRE, not a certificate: a fresh script changed and restored within the
# validation reads valid, and so does what the header of
# deploy_code_only.sh lists as unseen (the venv's packages, the non-overlay
# files in ~/.genesis/config, an edit undone without moving HEAD, a rewritten or
# backdated reflog) reads valid.
# Sets BRACKET, or empty with BRACKET_WHY. Expects _read_serving to have run.
# Status passes its captured MainPID, invocation, edits and overrides so the
# token describes the fields it prints. Omitted arguments retain direct-call
# reads; explicitly empty arguments must not cause a second read.
_bracket() {
    local mainpid inv edits overrides fresh rc=0
    BRACKET=""
    BRACKET_WHY=""
    if [ -z "$SERVING" ]; then
        BRACKET_WHY="the boot commit is unknown: $SERVING_WHY"
        return 0
    fi
    mainpid="${1-$(systemctl --user show genesis-server -p MainPID --value 2>/dev/null || true)}"
    inv="${2-$(systemctl --user show genesis-server -p InvocationID --value 2>/dev/null || true)}"
    case "$mainpid" in ''|0|*[!0-9]*) BRACKET_WHY="the server's MainPID is unreadable"; return 0 ;; esac
    [ -n "$inv" ] || { BRACKET_WHY="the server's invocation id is unreadable"; return 0; }
    edits="${3-$(_runtime_edits)}"
    [ "$edits" = none ] || { BRACKET_WHY="uncommitted runtime edits: $edits"; return 0; }
    overrides="${4-$(_runtime_overrides)}"
    [ "$overrides" != unreadable ] || { BRACKET_WHY="the ignored runtime overrides are unreadable"; return 0; }
    # The scripts run afresh count as they stand at HEAD, not as at the boot.
    fresh="$(_git_ro ls-tree -r HEAD -- "${_RUNTIME_FRESH_SCRIPTS[@]}" 2>/dev/null)" \
        || { BRACKET_WHY="the scripts the server runs cannot be read at HEAD"; return 0; }
    _runtime_held HEAD || rc=$?
    case "$rc" in
        0) ;;
        1)
            if [ -n "$_HELD_DETOUR" ]; then
                BRACKET_WHY="since the boot, HEAD has held other runtime files (at ${_HELD_OTHER:0:12}), which the server imports lazily and may run (restart first)"
            else
                BRACKET_WHY="HEAD's runtime files differ from the ones the server booted from (restart first)"
            fi
            return 0 ;;
        *) BRACKET_WHY="cannot compare the runtime files HEAD has held since the boot with the boot commit's"; return 0 ;;
    esac
    BRACKET="b1-$(printf '%s\n' "$SERVING" "$mainpid" "$inv" "$overrides" "$fresh" | sha256sum | cut -c1-24)"
}

# ActiveState of one user unit, or "unknown" when systemd does not say.
_unit_active_state() {
    local s
    s="$(systemctl --user show "$1" -p ActiveState --value 2>/dev/null || true)"
    printf '%s' "${s:-unknown}"
}

# `status [--verify <token>]`. Prints the fields a human reads and the bracket;
# with --verify, exits 0 when the token still holds and 1 when it does not.
_status_main() {
    local verify="$1" mainpid inv edits overrides
    _read_serving
    echo "serving: ${SERVING:-unknown ($SERVING_WHY)}"
    # For scripts/deploy_candidates: with nothing running Genesis's code (the
    # server, and the bridge that runs the full stack while the server is down),
    # readiness judges the code the next start runs instead. A server outside the
    # unit (update.sh's degraded fallback) runs while both units read stopped: it
    # adds a third word, and a line of any other length never reads as stopped.
    local outside=""
    if _server_outside_unit; then
        outside=" outside:$_OUTSIDE_PID"
    fi
    echo "server-state: $(_unit_active_state genesis-server) $(_unit_active_state genesis-bridge)$outside"
    echo "head: $(_git_ro rev-parse HEAD)"
    mainpid="$(systemctl --user show genesis-server -p MainPID --value 2>/dev/null || echo unknown)"
    inv="$(systemctl --user show genesis-server -p InvocationID --value 2>/dev/null || true)"
    edits="$(_runtime_edits)"
    overrides="$(_runtime_overrides)"
    echo "mainpid: $mainpid"
    echo "invocation: ${inv:-unknown}"
    echo "runtime-edits: $edits"
    echo "runtime-overrides: $overrides"
    _bracket "$mainpid" "$inv" "$edits" "$overrides"
    if [ -z "$verify" ]; then
        echo "bracket: ${BRACKET:-unknown ($BRACKET_WHY)}"
        _report_pending
        return 0
    fi
    if [ -z "$BRACKET" ]; then
        echo "bracket: INVALID — now $BRACKET_WHY"
        return 1
    fi
    if [ "$BRACKET" != "$verify" ]; then
        echo "bracket: INVALID — since that token the server restarted, or what it runs changed (now $BRACKET)"
        return 1
    fi
    echo "bracket: valid — nothing the server runs changed since the token"
}
