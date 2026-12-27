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
    GENESIS_DB_STOP_FAILED=""
    GENESIS_DB_RECORD_GONE=""
    _genesis_db_stop_one genesis-server.service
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
    return 0
}

genesis_db_contain() {
    genesis_db_quarantined "$@" || return 1
    genesis_db_stop_writers
    return 0
}
