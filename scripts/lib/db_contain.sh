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
#       named when it fails. Their shared database connection already refuses
#       every statement once the marker exists (db/connection.py), so a stop
#       writes nothing to it.
#   genesis_db_contain <python> <src-dir> <db-file>
#       Both: 0 after stopping them when quarantined, 1 when not.
genesis_db_quarantined() {
    PYTHONPATH="$2" "$1" -c '
import sys
from genesis.db.integrity import database_is_quarantined
raise SystemExit(0 if database_is_quarantined(sys.argv[1]) else 1)
' "$3"
}

genesis_db_stop_writers() {
    local svc
    for svc in genesis-server.service genesis-bridge.service; do
        systemctl --user stop "$svc" 2>/dev/null \
            || echo "WARNING: could not stop $svc after DB quarantine" >&2
    done
}

genesis_db_contain() {
    genesis_db_quarantined "$@" || return 1
    genesis_db_stop_writers
    return 0
}
