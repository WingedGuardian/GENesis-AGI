# shellcheck shell=bash
# scope_tasks_pin.sh — pin every running transient scope whose TasksMax is a
# percentage to an absolute NUMBER, before something reloads the user manager.
#
# systemd v244 through v259 writes a percent TasksMax into a transient unit's
# file as a tenth of itself: `TasksMax=15%` is stored as `TasksMax=1.5%`
# (systemd issue 41009, fixed in v260). The live limit is right until the next
# `systemctl --user daemon-reload`, which re-reads the file and cuts the scope to
# that tenth (MEASURED 2026-12-29: a session went from 599 tasks to 60 and could
# no longer start a process). Genesis launched its session scopes with
# `TasksMax=15%` from #5992 until the fix that sets none; scopes started in
# between keep the bad value for as long as they run.
#
# `systemctl --user set-property --runtime <unit> TasksMax=<n>` writes an
# absolute drop-in that a reload keeps (MEASURED on the same install). A scope is
# pinned at its current number, except a Genesis session scope (unit name
# `genesis-*`, or a description starting "Genesis "): one a reload already cut
# is restored to the user manager's DefaultTasksMax, the limit a new session
# gets, whenever that is larger.
#
# Run before every user-manager reload by bootstrap.sh (which update.sh runs after
# its merge, so the update that ships the fix is covered), update.sh and the
# update rollback, each in a subshell. Delete this file and its calls once every
# install has taken one full update with it: after that no session started
# before the fix can still be running unpinned.
#
# Best effort: it never fails its caller. A scope it cannot read or pin is left
# as it was. Each pin writes one journal line (`journalctl -t genesis-scope-pin`).
# GENESIS_SCOPE_PIN_TRANSIENT_DIR is a test seam.

scope_tasks_pin() {
    # bootstrap.sh pins before it exports this; without it `systemctl --user`
    # cannot reach the user manager.
    local -x XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
    local dir unit cur def target f pinned=0
    dir="${GENESIS_SCOPE_PIN_TRANSIENT_DIR:-$XDG_RUNTIME_DIR/systemd/transient}"
    [ -d "$dir" ] || return 0
    def="$(systemctl --user show -p DefaultTasksMax --value 2>/dev/null)" || def=""
    for f in "$dir"/*.scope; do
        [ -f "$f" ] || continue
        grep -qE '^TasksMax=[0-9.]+%[[:space:]]*$' "$f" 2>/dev/null || continue
        unit="${f##*/}"
        # A unit that no longer runs reads the default limit, not its own.
        [ "$(systemctl --user show -p ActiveState --value "$unit" 2>/dev/null)" = active ] || continue
        cur="$(systemctl --user show -p TasksMax --value "$unit" 2>/dev/null)" || continue
        [[ "$cur" =~ ^[0-9]+$ ]] || continue
        target="$cur"
        if [[ "$unit" == genesis-* ]] || grep -q '^Description=Genesis ' "$f" 2>/dev/null; then
            if [ "$def" = infinity ]; then
                target=infinity
            elif [[ "$def" =~ ^[0-9]+$ ]] && [ "$def" -gt "$cur" ]; then
                target="$def"
            fi
        fi
        # Already pinned at the target (by this helper or by hand): nothing to do.
        grep -qsxE "TasksMax=$target[[:space:]]*" "$f.d/50-TasksMax.conf" && continue
        if systemctl --user set-property --runtime "$unit" "TasksMax=$target" 2>/dev/null; then
            pinned=$((pinned + 1))
            # The journal keeps the record: update.sh shows only bootstrap's last
            # lines, so the summary below is lost on the update that ships the fix.
            logger -t genesis-scope-pin "pinned $unit TasksMax $cur -> $target" 2>/dev/null || true
        fi
    done
    [ "$pinned" -eq 0 ] || echo "  Pinned the task limit of $pinned running scope(s) before systemd reloads."
    return 0
}
