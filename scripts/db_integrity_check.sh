#!/usr/bin/env bash
# The database check a boot after a clean stop deferred (genesis.db.clean_stop).
#
#   db_integrity_check.sh <python> <db-file>
#
# Run by genesis-server, after bootstrap, as the transient unit
# genesis-db-integrity-check (genesis.db.background_check). The same check the
# server's boot runs (the integrity CLI, a read-only quick_check, with
# --quarantine-on-failure), out of process and at normal priority:
#   ok             -> one log line with its duration; exit 0
#   quarantined    -> the shared contain step stops genesis-server and
#                     genesis-bridge (scripts/lib/db_contain.sh, as backup.sh
#                     does), one critical alert; exit 2. The watchdog keeps the
#                     server down while the marker stands.
#   indeterminate  -> (busy, I/O, the file changed identity mid-check) nothing
#                     is stopped, one warning alert; exit 1. backup.sh's check
#                     every 6 h, when its timer is on, tries again.
set -uo pipefail

_SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
_ROOT="$(cd "$_SELF_DIR/.." && pwd)"
if [ -f "$_SELF_DIR/lib/alert_queue.sh" ]; then
    # shellcheck source=scripts/lib/alert_queue.sh
    source "$_SELF_DIR/lib/alert_queue.sh"
else
    queue_alert() { :; }
fi
# shellcheck source=scripts/lib/db_contain.sh
source "$_SELF_DIR/lib/db_contain.sh"

if [ "$#" -ne 2 ]; then
    echo "usage: db_integrity_check.sh <python> <db-file>" >&2
    exit 64
fi
python="$1"
db="$2"

started=$(date +%s)
errfile=$(mktemp)
trap 'rm -f "$errfile"' EXIT
# The verdict is the CLI's stdout alone; a warning on stderr (a last-pass record
# it could not write, say) is logged, never read as a failed check.
out=$(PYTHONPATH="$_ROOT/src" "$python" -m genesis.db.integrity check "$db" \
    --source runtime-background --quarantine-on-failure 2>"$errfile")
rc=$?
took=$(( $(date +%s) - started ))
[ ! -s "$errfile" ] || sed 's/^/  stderr: /' "$errfile" >&2
# One line, printable, bounded: it goes into an alert body.
safe=$(printf '%s' "${out:-no output}" | LC_ALL=C tr -cd '[:print:]\n' | tr '\n' ';' | cut -c1-500)

if [ "$rc" -eq 0 ] && { [ "$out" = "OK" ] || [ "$out" = "NEW" ]; }; then
    echo "Background database integrity check took ${took}s: ${out}"
    exit 0
fi

if genesis_db_contain "$python" "$_ROOT/src" "$db"; then
    echo "Background database integrity check took ${took}s: QUARANTINED (${safe})" >&2
    queue_alert critical db-integrity \
        "Database quarantined: the background check found corruption" \
        "The check genesis-server deferred after a clean restart found the database damaged (${safe}). The database is quarantined, genesis-server and genesis-bridge were stopped, and the watchdog will not restart them while the marker stands. Nothing was repaired: recovery is a restore of a verified database." \
        "db-integrity:background-quarantine"
    exit 2
fi

echo "Background database integrity check took ${took}s: could not complete (${safe})" >&2
queue_alert warning db-integrity \
    "Background database check could not complete" \
    "The check genesis-server deferred after a clean restart did not reach a verdict (${safe}). Nothing was stopped. The backup job's check, every 6 h when its timer is on, runs the same check again." \
    "db-integrity:background-indeterminate"
exit 1
