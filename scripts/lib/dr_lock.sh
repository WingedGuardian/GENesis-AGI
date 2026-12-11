# shellcheck shell=bash
# (sourced fragment, not an executable script — no shebang)
#
# Shared backup↔restore mutual-exclusion lock constants + open helper (SF5).
# Single-sourced by scripts/backup.sh and scripts/restore.sh so the lock PATH
# and fd can never drift between them — if they named different files or fds,
# both would acquire "successfully" and run concurrently, silently
# reintroducing the exact hole SF5 closes (a 6h backup snapshotting a
# half-restored DB as the newest COMPLETE).
#
#   dr_lock_open   — mkdir the lock dir and open the lock file on DR_LOCK_FD in
#                    APPEND mode (never O_TRUNC: a losing contender must not
#                    truncate the winner's holder line). Does NOT acquire —
#                    the caller runs `flock -n`/`flock -w` per its own policy
#                    (backup skips, restore waits).
#   dr_lock_stamp <role> — after acquiring, record "<pid> <role> <iso8601>" so
#                    the other side's timeout/skip message can name the holder.
#   dr_lock_holder_role — the current holder's role, read twice if empty.
#   dr_lock_update_wait_s — the update-triggered backup's wait bound (also read
#                    by scripts/update.sh, which prints it before the backup).

DR_LOCK_DIR="${GENESIS_HOME:-$HOME/.genesis}/locks"
DR_LOCK_FILE="$DR_LOCK_DIR/backup-restore.lock"
DR_LOCK_FD=200

dr_lock_open() {
    mkdir -p "$DR_LOCK_DIR"
    # Open on the fixed fd in append mode (no truncate-on-open).
    eval "exec ${DR_LOCK_FD}>>\"\$DR_LOCK_FILE\""
}

dr_lock_stamp() {
    printf '%s %s %s\n' "$$" "$1" "$(date -Iseconds)" > "$DR_LOCK_FILE"
}

# dr_lock_holder_role — print the holder's role (field 2 of its line), or nothing.
# The winner truncates the file just before it writes its line (dr_lock_stamp's
# `>`), so an empty line is read a second time, a moment later, before it is
# judged.
dr_lock_holder_role() {
    local line
    line=$(cat "$DR_LOCK_FILE" 2>/dev/null) || line=""
    if [ -z "$line" ]; then
        sleep 0.2
        line=$(cat "$DR_LOCK_FILE" 2>/dev/null) || line=""
    fi
    local _pid role _rest
    read -r _pid role _rest <<<"$line" || true
    printf '%s' "${role:-}"
}

# dr_lock_update_wait_s — how long an update-triggered backup waits for a running
# scheduled backup: GENESIS_BACKUP_UPDATE_LOCK_WAIT_S when it is a plain positive
# integer, else 3600. Leading zeros are refused because bash arithmetic reads them
# as octal ("08" aborts under set -e); six digits bounds it far below overflow.
# 3600 is the owner's ruling (#5288): on the dashboard update path the watchdog
# defers server restarts for the whole update, the wait included.
dr_lock_update_wait_s() {
    local raw="${GENESIS_BACKUP_UPDATE_LOCK_WAIT_S:-}"
    if [[ "$raw" =~ ^[1-9][0-9]{0,5}$ ]]; then
        printf '%s' "$raw"
    else
        printf '3600'
    fi
}
