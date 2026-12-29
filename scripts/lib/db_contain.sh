#!/usr/bin/env bash
# Contain the long-lived writers of a quarantined Genesis database.
#
# Shared by the backup job (its source check every 6 h) and
# db_integrity_check.sh (the check a boot after a clean stop defers).
#
#   genesis_db_quarantined <python> <src-dir> <db-file>
#       0 when <db-file> carries the durable quarantine marker, 1 when not. A
#       failed check WITHOUT the marker is an identity race or an I/O error:
#       indeterminate evidence, so nothing is stopped.
#   genesis_db_stop_writers
#       Stops genesis-server and genesis-bridge; each stop is best-effort and
#       named when it fails (a WARNING line on stderr). Always returns 0, and
#       sets GENESIS_DB_STOP_FAILED to the space-separated units it could not
#       stop (empty when every stop succeeded). Their shared database
#       connection already refuses every statement once the marker exists
#       (db/connection.py), so a stop writes nothing to it.
#   genesis_db_contain <python> <src-dir> <db-file>
#       Both: 0 after stopping them when quarantined, 1 when not.
#   genesis_db_contain_unmarked <python> <src-dir>
#       The stops, with the clean-stop record removed (below).
genesis_db_quarantined() {
    PYTHONPATH="$2" "$1" -c '
import sys
from genesis.db.integrity import database_is_quarantined
raise SystemExit(0 if database_is_quarantined(sys.argv[1]) else 1)
' "$3"
}

_genesis_db_stop_one() {
    if ! systemctl --user stop "$1" 2>/dev/null; then
        echo "WARNING: could not stop $1 after DB quarantine" >&2
        GENESIS_DB_STOP_FAILED="${GENESIS_DB_STOP_FAILED:+$GENESIS_DB_STOP_FAILED }$1"
    fi
}

genesis_db_stop_writers() {
    GENESIS_DB_STOP_FAILED=""
    _genesis_db_stop_one genesis-server.service
    _genesis_db_stop_one genesis-bridge.service
    return 0
}

# Remove the clean-stop record through clean_stop.path() itself (the same
# GENESIS_HOME rules the server uses). 0 when it is absent afterwards.
_genesis_db_drop_clean_stop() {
    PYTHONPATH="$2" "$1" -c '
from genesis.db import clean_stop
record = clean_stop.path()
record.unlink(missing_ok=True)
raise SystemExit(1 if record.exists() else 0)
'
}

# 0 once the genesis-server invocation <id> has ended (inactive or failed, or a
# new invocation started, read positively), polling up to GENESIS_DB_STOP_WAIT_S seconds
# (default 120). 1 when it is still running at the end.
_genesis_db_old_server_gone() {
    local old="$1" i state now
    for ((i = 0; i < ${GENESIS_DB_STOP_WAIT_S:-120}; i++)); do
        # Only a positive reading ends the wait: an unreadable or empty answer
        # is unknown, never "gone".
        state="$(systemctl --user show -p ActiveState --value genesis-server.service 2>/dev/null)" || state=""
        now="$(systemctl --user show -p InvocationID --value genesis-server.service 2>/dev/null)" || now=""
        case "$state" in
            inactive | failed) return 0 ;;
        esac
        if [ -n "$state" ] && [ -n "$now" ] && [ "$now" != "$old" ]; then
            return 0
        fi
        sleep 1
    done
    return 1
}

# Corruption proven but no marker written (the integrity CLI's exit 3):
#   genesis_db_contain_unmarked <python> <src-dir>
# Stops the writers and removes the clean-stop record the stopped server wrote
# on its clean exit, so the next boot runs the blocking check, which refuses a
# corrupt database. Nothing durable keeps the server down otherwise. The record
# goes right after the server stop, before a watchdog or deploy restart could
# boot on it, and is checked again after the bridge stop. Sets
# GENESIS_DB_RECORD_GONE=1 only when it is confirmed absent and the server stop
# succeeded. Always returns 0.
genesis_db_contain_unmarked() {
    local lock="" lockfd="" old_server=""
    GENESIS_DB_STOP_FAILED=""
    GENESIS_DB_RECORD_GONE=""
    # Hold the quarantine mutation lock exclusively until the record is gone:
    # the stopping server writes no record and a racing boot accepts none
    # while it is held (genesis.db.clean_stop). Best effort: without it the
    # stops still run. 60 s bounds a hung holder; real holders keep it for
    # a marker write, milliseconds.
    lock="$(PYTHONPATH="$2" "$1" -c '
from genesis.db.integrity import quarantine_path
print(quarantine_path().with_suffix(".lock"))
' 2>/dev/null)" || lock=""
    if [ -n "$lock" ]; then
        [ -e "$lock" ] || { : >>"$lock"; } 2>/dev/null || true
        if { exec {lockfd}<"$lock"; } 2>/dev/null && flock -x -w 60 "$lockfd"; then
            :
        else
            echo "WARNING: could not hold $lock; a restart could race the containment" >&2
        fi
    fi
    old_server="$(systemctl --user show -p InvocationID --value genesis-server.service 2>/dev/null)" || old_server=""
    _genesis_db_stop_one genesis-server.service
    # A restart issued meanwhile (the watchdog, a deploy) cancels the stop: the
    # client returns at once while the old server is still shutting down, and
    # that server writes its record on the way out. Keep the lock until the old
    # invocation is gone, so it writes none. 120 s covers the unit's 90 s stop
    # timeout. A server that itself waits on this lock (a boot check marking or
    # clearing a quarantine) is killed at that timeout and writes no record.
    # With no invocation id to follow (systemctl unreadable), the stop's own
    # result stands.
    if [ -n "$old_server" ]; then
        if _genesis_db_old_server_gone "$old_server"; then
            GENESIS_DB_STOP_FAILED="${GENESIS_DB_STOP_FAILED//genesis-server.service/}"
            GENESIS_DB_STOP_FAILED="${GENESIS_DB_STOP_FAILED# }"
        else
            case " $GENESIS_DB_STOP_FAILED " in
                *" genesis-server.service "*) ;;
                *) GENESIS_DB_STOP_FAILED="${GENESIS_DB_STOP_FAILED:+$GENESIS_DB_STOP_FAILED }genesis-server.service" ;;
            esac
        fi
    fi
    _genesis_db_drop_clean_stop "$1" "$2" || true
    _genesis_db_stop_one genesis-bridge.service
    if _genesis_db_drop_clean_stop "$1" "$2"; then
        # shellcheck disable=SC2034  # GENESIS_DB_RECORD_GONE is read by the callers
        case " $GENESIS_DB_STOP_FAILED " in
            *" genesis-server.service "*) ;;
            *) GENESIS_DB_RECORD_GONE=1 ;;
        esac
    else
        echo "WARNING: could not remove the clean-stop record; the next boot may skip its check" >&2
    fi
    if [ -n "$lockfd" ]; then
        exec {lockfd}<&-
    fi
    return 0
}

genesis_db_contain() {
    genesis_db_quarantined "$@" || return 1
    genesis_db_stop_writers
    return 0
}
