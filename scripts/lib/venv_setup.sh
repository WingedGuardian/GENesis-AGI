# shellcheck shell=bash
# (sourced fragment, not an executable script — no shebang)
# Genesis — shared venv/package-install helpers.
# Sourced by install.sh and bootstrap.sh; not executable on its own.

# editable_install_guarded <repo_dir> <venv_path> [extras]
#
# [extras] is an optional comma-separated extras list (e.g. "browser"); the
# install target becomes "<repo_dir>[extras]". Same guard, same contract. The
# import check below proves only the core package: callers verify an extra's own
# packages themselves (pip's status is masked, and a failed resolution leaves the
# previous packages importable).
#
# Installs the Genesis package into <venv_path> in editable mode, refusing
# to run when <repo_dir> is a linked git worktree: an editable install is
# system-wide state, so pointing it at a worktree redirects EVERY Genesis
# process (server, bridge, watchdog) to load the worktree's code. This
# caused an I/O death spiral and repeated crashes on 2026-03-16.
#
# Return codes (callers decide severity):
#   0 — installed and import-verified
#   1 — blocked: <repo_dir> is a git worktree, OR git could not tell us whether
#       it is one (message already printed)
#   2 — pip ran but the package is not importable
editable_install_guarded() {
    local repo_dir="$1"
    local venv_path="$2"
    local extras="${3:-}"
    local target="$repo_dir"
    if [ -n "$extras" ]; then
        target="${repo_dir}[${extras}]"
    fi

    # Canonical worktree detection: --git-common-dir differs from --git-dir
    # in a linked worktree. Checked against repo_dir explicitly (git -C), not
    # the caller's cwd — the installer may be invoked from anywhere.
    local git_common git_dir
    # Guarded: `git rev-parse` exits 128 when repo_dir is not a repo OR under
    # git's safe.directory "dubious ownership" refusal — realistic when the
    # installer runs as a different user than the repo owner. A bare assignment
    # would abort under the callers' `set -e`, returning 128 rather than this
    # function's documented 0/1/2 contract; both callers mis-map that to
    # "pip install completed but Genesis is not importable".
    git_common="$(git -C "$repo_dir" rev-parse --git-common-dir 2>/dev/null)" || git_common=""
    git_dir="$(git -C "$repo_dir" rev-parse --git-dir 2>/dev/null)" || git_dir=""

    # UNDETERMINABLE MUST BLOCK. Letting empty vars fall through to the
    # not-a-worktree path made the guard perform the exact install it exists to
    # prevent: an editable install is system-wide state, so pointing it at a
    # worktree redirects EVERY Genesis process to that worktree's code (the
    # 2026-03-16 I/O death spiral). "I could not determine whether this is a
    # worktree" is not evidence that it is not one — and the realistic cause is
    # git's safe.directory refusal, which fires precisely when the installer
    # runs as a different user than the repo owner.
    if [ -z "$git_common" ] || [ -z "$git_dir" ]; then
        echo "    BLOCKED: cannot determine whether $repo_dir is a git worktree."
        echo "    (git rev-parse failed — not a repository, or refused for dubious"
        echo "    ownership when the installer's user differs from the repo owner.)"
        echo "    Refusing a system-wide editable install on an unverified checkout."
        return 1
    fi

    if [ "$git_common" != "$git_dir" ]; then
        echo "    BLOCKED: pip install -e from a worktree redirects ALL system imports."
        echo "    Use PYTHONPATH=$repo_dir/src instead, or run from the main checkout."
        return 1
    fi

    "$venv_path/bin/pip" install -e "$target" --quiet 2>&1 | tail -1 || true
    reinstall_damaged_distributions "$repo_dir" "$venv_path"
    # Validate pip actually installed Genesis (|| true above masks pip failures).
    # genesis.mcp.health too: the server's dashboard and health routes import it,
    # and it pulls in the MCP stack the runtime alone never imports, so a broken
    # FastMCP once passed this check while the server could not serve.
    if "$venv_path/bin/python" -c "from genesis.runtime import GenesisRuntime; import genesis.mcp.health" 2>/dev/null; then
        return 0
    fi
    return 2
}

# reinstall_damaged_distributions <repo_dir> <venv_path> [lib_dir]
#
# Reinstalls, at the version already installed and with --no-deps, every
# distribution whose recorded files an upgrade deleted (lib/venv_missing_files.py
# names them). pip does this to a package whose modules moved into a second
# distribution: upgrading FastMCP 2 to 4 in place installs fastmcp-slim's files,
# then removes fastmcp 2's, which list the same paths, and the server can no
# longer import FastMCP. Best effort and silent when nothing is damaged; the
# import check after it is still the verdict.
reinstall_damaged_distributions() {
    local repo_dir="$1"
    local venv_path="$2"
    local lib_dir="${3:-$repo_dir/scripts/lib}"
    local spec notes
    # stdout names what to reinstall. A "NOT reinstalling" line on stderr is a
    # distribution refused because its files are also another one's: shown, so
    # the refusal is never silent.
    notes="$(mktemp)" || notes=/dev/null
    "$venv_path/bin/python" -P "$lib_dir/venv_missing_files.py" 2>"$notes" \
        | while IFS= read -r spec || [ -n "$spec" ]; do
            [ -n "$spec" ] || continue
            echo "    Reinstalling $spec: an upgrade deleted files it owns"
            "$venv_path/bin/pip" install --quiet --no-deps --force-reinstall "$spec" 2>&1 | tail -1 || true
        done || true
    if [ "$notes" != /dev/null ]; then
        sed -n 's/^NOT reinstalling/    WARNING: not reinstalling/p' "$notes" || true
        rm -f "$notes"
    fi
}

# with_browser_stack_lock <command> [args...]
#
# Runs the command under the browser-stack unit's own lock: pip replacing
# camoufox, playwright or patchright while a provisioning run uses them can mix
# pins mid-install. Waits up to GENESIS_BROWSER_STACK_WAIT_S (default 7200, the
# project's step floor) and returns 75 if the lock is still held. Without flock,
# or a lock directory it can create, it runs the command unlocked.
with_browser_stack_lock() {
    local lock_dir="${GENESIS_HOME:-$HOME/.genesis}/locks"
    local wait_s="${GENESIS_BROWSER_STACK_WAIT_S:-7200}"
    if mkdir -p "$lock_dir" 2>/dev/null && command -v flock >/dev/null 2>&1; then
        (
            flock -w "$wait_s" 9 || {
                echo "browser-stack: a provisioning run still holds its lock after ${wait_s}s; packages not changed" >&2
                exit 75
            }
            "$@"
        ) 9>"$lock_dir/browser-stack.lock"
    else
        "$@"
    fi
}

# capture_venv_state <repo_dir> <venv_path> <out_file>
#
# Records the venv's installed packages (lib/venv_state.py) so a rollback can put
# back exactly that set. Refuses (returns 1, nothing written) when the venv does
# not import Genesis and its MCP stack: a broken venv recorded as "pre-update"
# would be restored as if it worked. The two helpers the restore runs are copied
# beside the record (<out without .json>.lib/): by the time a rollback restores,
# the checkout is back at the old tag, which may predate them.
capture_venv_state() {
    local repo_dir="$1" venv_path="$2" out="$3" lib="${3%.json}.lib"
    if ! "$venv_path/bin/python" -c "from genesis.runtime import GenesisRuntime; import genesis.mcp.health" 2>/dev/null; then
        echo "  The installed packages do not import Genesis; they are not recorded for a rollback."
        return 1
    fi
    if ! { mkdir -p -m 700 "$(dirname "$out")" && rm -rf "$lib" && mkdir -m 700 "$lib" \
        && cp "$repo_dir/scripts/lib/venv_state.py" "$repo_dir/scripts/lib/venv_missing_files.py" "$lib/" \
        && "$venv_path/bin/python" -P "$lib/venv_state.py" capture "$out"; }; then
        rm -rf "$out" "$lib"
        return 1
    fi
}

# restore_venv_state <repo_dir> <venv_path> <record>
#
# Puts the venv back to the recorded package set, never to whatever the
# checkout's version ranges resolve to today. Order, as measured on the
# FastMCP 2 -> 4 split: fetch the recorded versions not installed as recorded,
# remove what the update added (fastmcp-slim among it), install what was fetched
# with --no-deps, then reinstall any distribution whose files the removals
# deleted, then re-point the checkout's editable install. Under the browser-stack
# lock (it can replace browser packages). Returns 0 only when the installed set
# equals the record, no distribution is missing files, AND Genesis and its MCP
# stack import; anything else is 1, with what differs printed. Editables other
# than the checkout are never touched. Versions no longer installed need the
# package index or pip's cache: when they cannot be fetched that is reported as a
# failure with nothing changed. A repair that cannot fetch a package whose version
# did not change is still reported after the fact (#3841).
restore_venv_state() {
    with_browser_stack_lock _restore_venv_state_unlocked "$@"
}

_restore_venv_state_unlocked() {
    local repo_dir="$1" venv_path="$2" record="$3"
    local lib="${3%.json}.lib" py="$venv_path/bin/python" helper extras diff
    # The copy taken with the record; the checkout's own only for a record from
    # before the copy existed.
    [ -f "$lib/venv_state.py" ] || lib="$repo_dir/scripts/lib"
    helper="$lib/venv_state.py"
    extras="$("$py" -P "$helper" extras "$record")" || { echo "  Could not read the package record $record."; return 1; }
    # Fetch what the record needs BEFORE removing anything: removing the update's
    # packages first and then failing to fetch the old ones (index unreachable)
    # would leave neither set installed. A failed fetch changes nothing. The
    # download sits under ~/tmp, which prune_tmp sweeps, so a killed restore
    # cannot strand wheels where nothing looks.
    local missing dl="" fetch
    missing="$(mktemp -p "$(dirname "$record")")" || return 1
    if ! "$py" -P "$helper" missing "$record" > "$missing"; then
        rm -f "$missing"
        echo "  Could not read the package record $record."
        return 1
    fi
    if [ -s "$missing" ]; then
        mkdir -p "$HOME/tmp" && dl="$(mktemp -d -p "$HOME/tmp" genesis-restore.XXXXXX)" || { rm -f "$missing"; return 1; }
        if ! fetch="$("$venv_path/bin/pip" download --quiet --no-deps --dest "$dl" -r "$missing" 2>&1)"; then
            echo "  The recorded packages could not be fetched, so nothing was changed:"
            printf '%s\n' "$fetch" | tail -3 | sed 's/^/    /'
            rm -rf "$missing" "$dl"
            return 1
        fi
    fi
    if [ -n "$extras" ]; then
        echo "    Removing packages this update added: $(printf '%s ' $extras)"
        # shellcheck disable=SC2086  # one distribution name per word
        "$venv_path/bin/pip" uninstall --quiet -y $extras 2>&1 | tail -1 || true
    fi
    # Only what was just fetched, from that download: a recorded direct-URL entry
    # that already matches is not re-fetched after the removals above. All or
    # nothing, and verify below names what is missing; pip's reason is printed here.
    if [ -n "$dl" ]; then
        "$venv_path/bin/pip" install --quiet --no-deps --find-links "$dl" -r "$missing" 2>&1 | tail -3 || true
    fi
    rm -rf "$missing" ${dl:+"$dl"}
    reinstall_damaged_distributions "$repo_dir" "$venv_path" "$lib"
    # The repair is best effort and verify reads metadata, so a package the import
    # below never touches could keep matching metadata with its files gone. Report
    # that as an incomplete restore, keeping the record, rather than as a success.
    # stdout only: a refusal note on stderr is not damage left behind.
    local damaged damaged_err
    damaged_err="$(mktemp)" || damaged_err=/dev/null
    if ! damaged="$("$py" -P "$lib/venv_missing_files.py" 2>"$damaged_err")"; then
        echo "  Could not check the restored packages for missing files:"
        tail -3 "$damaged_err" 2>/dev/null | sed 's/^/    /'
        [ "$damaged_err" = /dev/null ] || rm -f "$damaged_err"
        return 1
    fi
    [ "$damaged_err" = /dev/null ] || rm -f "$damaged_err"
    if [ -n "$damaged" ]; then
        echo "  Packages still have missing files after the repair:"
        printf '%s\n' "$damaged" | head -20 | sed 's/^/    /'
        return 1
    fi
    # Re-point the checkout's own editable install so its metadata (version,
    # entry points) is the rolled-back checkout's. Build isolation stays on, as in
    # bootstrap: the venv need not carry setuptools. A failure leaves the previous
    # editable install in place (pip builds before it uninstalls), and the code is
    # still imported from the checkout, so it is reported, not fatal.
    local repoint
    if ! repoint="$("$venv_path/bin/pip" install --quiet --no-deps -e "$repo_dir" 2>&1)"; then
        echo "  WARNING: the checkout's install metadata was not refreshed (its version may read as the update's):"
        printf '%s\n' "$repoint" | tail -3 | sed 's/^/    /'
    fi
    if ! diff="$("$py" -P "$helper" verify "$record")"; then
        echo "  The packages do not match the pre-update record:"
        printf '%s\n' "$diff" | head -20 | sed 's/^/    /'
        return 1
    fi
    if ! "$py" -c "from genesis.runtime import GenesisRuntime; import genesis.mcp.health" 2>/dev/null; then
        echo "  The packages match the pre-update record, but Genesis does not import."
        return 1
    fi
    return 0
}

# install_browser_extra <repo_dir> <venv_path>
#
# The `browser` extra (camoufox, playwright, patchright), installed AFTER the core
# packages and as its own call, never in place of them: a browser package that
# fails to resolve fails the whole pip run, and folded into the core call it would
# leave the core packages stale behind the masked pip status. Callers treat a
# failure as non-fatal. The engine and Chromium these packages pin are downloaded
# later, by scripts/install_browser_stack.sh.
#
# Returns 0 when the browser packages are installed as the extra intends, 1
# otherwise (each problem printed); also 1 when the guard refused the install.
install_browser_extra() {
    local repo_dir="$1"
    local venv_path="$2"
    # Before pip: once camoufox 0.5 is installed, a manual `camoufox fetch` deletes a
    # cache holding a pre-0.5 engine unless the cache carries .0.5_FLAG (the
    # browser-stack unit marks it itself). Best effort: a fresh install has no cache.
    "$venv_path/bin/python" -m genesis.browser.provision mark-legacy 2>/dev/null || true
    # Under the browser-stack unit's own lock: pip replacing camoufox, playwright or
    # patchright while a provisioning run uses them can mix pins mid-install. Waits
    # up to GENESIS_BROWSER_STACK_WAIT_S (default 7200, the project's step floor).
    with_browser_stack_lock editable_install_guarded "$repo_dir" "$venv_path" browser || return 1
    # The checkout's ranges, not the installed metadata a failed pip left behind.
    "$venv_path/bin/python" -m genesis.browser.provision check-packages --pyproject "$repo_dir/pyproject.toml"
}

# install_runtime_extras <repo_dir> <venv_path>
#
# The optional groups every install uses (INSTALL_EXTRAS in
# lib/venv_matches_pyproject.py, the one list: `test` so an install can run its
# own suite, `payments` for the card vault), installed AFTER the core packages
# and as their own call, for the reason install_browser_extra gives. Callers
# treat a failure as non-fatal. A failure is also written to
# GENESIS_DEPLOY_SUMMARY when it is set: update.sh shows only bootstrap's last
# lines, but prints that summary on every path.
#
# Returns 0 when every package of those groups is installed at a version the
# checkout accepts, 1 otherwise (each problem printed); also 1 when the guard
# refused the install or the list cannot be read.
install_runtime_extras() {
    local repo_dir="$1"
    local venv_path="$2"
    local gate="$repo_dir/scripts/lib/venv_matches_pyproject.py"
    local extras rc=0 out
    extras="$("$venv_path/bin/python" -P "$gate" --install-extras 2>/dev/null)" || extras=""
    if [ -z "$extras" ]; then
        echo "runtime extras: cannot read the list from $gate" >&2
        rc=1
    else
        editable_install_guarded "$repo_dir" "$venv_path" "$extras" || rc=1
        # The checkout's ranges, not the installed metadata a failed pip left behind.
        out="$("$venv_path/bin/python" -P "$gate" --extras "$extras" < "$repo_dir/pyproject.toml" 2>&1)" || rc=1
        if [ -n "$out" ]; then echo "$out"; fi
    fi
    if [ "$rc" -ne 0 ] && [ -n "${GENESIS_DEPLOY_SUMMARY:-}" ]; then
        printf '%s\n' "warning: runtime extras [${extras:-unknown}] incomplete (non-fatal); install them with scripts/update.sh --post-merge" \
            >> "$GENESIS_DEPLOY_SUMMARY" 2>/dev/null || true
    fi
    return "$rc"
}

transcript_analytics_selection() {
    "$@" -c '
import json
from genesis.transcript_analytics.config import load

cfg = load(ignore_kill=True)
if cfg.enabled:
    projects = cfg.projects_dir.absolute()
    try:
        resolved = projects.resolve(strict=True)
        if resolved.is_dir():
            projects = resolved
    except (OSError, RuntimeError, UnicodeEncodeError):
        # Without an existing directory, compare the configured paths.
        pass
    # Ingest resolves the source root but validates the store path as configured.
    print("on:" + json.dumps([str(projects), str(cfg.data_dir.absolute())]))
else:
    print("off")
' 2>/dev/null
}

transcript_analytics_imports_ready() {
    "$1/bin/python" -c 'import duckdb; import pyarrow' >/dev/null 2>&1
}

install_transcript_analytics_extra() {
    local repo_dir="$1" venv_path="$2" selection
    if selection=$(transcript_analytics_selection "$venv_path/bin/python") && [[ "$selection" == on:* ]]; then
        # The version check last: the guard masks a failed pip, and an older release still imports.
        editable_install_guarded "$repo_dir" "$venv_path" transcript-analytics &&
            transcript_analytics_imports_ready "$venv_path" &&
            "$venv_path/bin/python" -P "$repo_dir/scripts/lib/venv_matches_pyproject.py" \
                --extras transcript-analytics < "$repo_dir/pyproject.toml" &&
            return 0
        # update.sh shows only bootstrap's last lines, but prints this summary on every path.
        if [ -n "${GENESIS_DEPLOY_SUMMARY:-}" ]; then
            printf '%s\n' "warning: transcript analytics packages missing or outdated (non-fatal); install them with scripts/update.sh --post-merge" \
                >> "$GENESIS_DEPLOY_SUMMARY" 2>/dev/null || true
        fi
        return 1
    fi
}

# 0: ready; 1: off; 2: config unavailable; 3: extra missing;
# 4: scheduler config unavailable; 5: scheduler config differs.
transcript_analytics_ready() {
    local venv_path="$1" repo_dir="$2" selection scheduled
    selection=$(transcript_analytics_selection "$venv_path/bin/python") || return 2
    case "$selection" in
        on:*) ;;
        off) return 1 ;;
        *) return 2 ;;
    esac
    transcript_analytics_imports_ready "$venv_path" || return 3

    # A transient service inherits the same manager defaults as the timer's
    # service. Read only config and keep paths out of the installation logs.
    scheduled=$(transcript_analytics_selection systemd-run --user --quiet --pipe --wait --collect \
        --property=RuntimeMaxSec=15s --working-directory="$repo_dir" -- "$venv_path/bin/python" </dev/null) ||
        return 4
    case "$scheduled" in
        off|on:*) ;;
        *) return 4 ;;
    esac
    [[ "$selection" == "$scheduled" ]] || return 5
}

transcript_analytics_apply_timer() {
    local timer=genesis-transcript-analytics.timer ready_rc=0 job_failed=0 status action
    if genesis_timer_opted_out "$timer"; then
        action=disable
        status="disabled and stopped (listed in config/disabled_timers)"
    else
        transcript_analytics_ready "$1" "$2" || ready_rc=$?
        case "$ready_rc" in
            0) action=enable; status="enabled + started" ;;
            1) action=disable; status="not enabled in config (disabled and stopped)" ;;
            2)
                # The service re-reads config on each tick before collecting.
                # An existing schedule can retry, and a fresh timer stays off.
                status="configuration unavailable; timer state left as-is"
                ;;
            3) action=disable; status="disabled and stopped (DuckDB or PyArrow unavailable)" ;;
            4) status="scheduler configuration could not be checked; timer state left as-is" ;;
            5)
                action=disable
                status="disabled and stopped (scheduler sees different analytics configuration; save projects_dir and data_dir and rerun provisioning)"
                ;;
        esac
    fi
    # systemctl's enable/disable --now can return success even if its job failed.
    case "${action:-}" in
        enable)
            systemctl --user enable "$timer" && systemctl --user start "$timer" || job_failed=1
            ;;
        disable)
            systemctl --user disable "$timer" || job_failed=1
            systemctl --user disable --runtime "$timer" || job_failed=1
            systemctl --user stop "$timer" || job_failed=1
            ;;
    esac
    if [ "$job_failed" -ne 0 ]; then
        status="could not $action and change the active state; check systemctl --user status $timer"
    fi
    echo "  $timer: $status"
    genesis_mu_summary "$timer: $status"
}
