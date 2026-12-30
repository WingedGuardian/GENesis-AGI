#!/usr/bin/env bash
# The database check a boot after a clean stop deferred (genesis.db.clean_stop).
#
#   db_integrity_check.sh <python> <db-file> [<st_dev>:<st_ino>]
#
# The third argument is the file the path named when the server launched the
# check: a verdict on any other file there (or none) is "could not complete",
# never OK or NEW.
#
# Run by genesis-server, after bootstrap, as the transient unit
# genesis-db-integrity-check (genesis.db.background_check). The same check the
# server's boot runs (the integrity CLI, a read-only quick_check, with
# --quarantine-on-failure), out of process and at normal priority:
#   ok               -> one log line with its duration; exit 0
#   quarantined      -> the shared contain step stops genesis-server and
#                       genesis-bridge (scripts/lib/db_contain.sh, as backup.sh
#                       does), one critical alert; exit 2. The watchdog keeps
#                       the server down while the marker stands.
#   corrupt-unmarked -> (CLI exit 3: corruption proven, but the quarantine
#                       marker could not be written) the same stops, then the
#                       clean-stop record is removed, one critical alert; exit
#                       2. Nothing durable keeps the server down, so the next
#                       boot must run the blocking check, which refuses a
#                       corrupt database.
#   indeterminate    -> (busy, I/O, the file changed identity mid-check, a
#                       crash) nothing is stopped, one warning alert; exit 1.
#                       backup.sh's check every 6 h, when its timer is on,
#                       tries again.
#   usage error      -> exit 64.
#
# Both critical alerts go straight to Telegram (scripts/lib/telegram_direct.sh,
# with the secrets file read only then), and into the alert queue only when
# that send fails or is not configured. The warning goes to the queue only.
set -uo pipefail

# HOME may be unset in a stripped environment; the clean-stop record and the
# secrets lookup below read it under set -u. Resolve it from the passwd entry.
if [ -z "${HOME:-}" ]; then
    HOME="$(getent passwd "$(id -u)" 2>/dev/null | cut -d: -f6)" || HOME=""
    export HOME
fi

_SELF_DIR="$(unset CDPATH; cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
_ROOT="$(unset CDPATH; cd -- "$_SELF_DIR/.." && pwd)"
# The queue the server drains: genesis-server passes it (absolute); run by
# hand with only GENESIS_HOME set, it is that home's queue, as the server's
# genesis.env.alert_queue_root(), never alert_queue.sh's $HOME default.
if [ -z "${GENESIS_ALERT_QUEUE_ROOT:-}" ] && [ -n "${GENESIS_HOME:-}" ]; then
    GENESIS_ALERT_QUEUE_ROOT="$GENESIS_HOME/alerts/queue"
fi
if [ -f "$_SELF_DIR/lib/alert_queue.sh" ]; then
    # shellcheck source=scripts/lib/alert_queue.sh
    source "$_SELF_DIR/lib/alert_queue.sh"
else
    queue_alert() { :; }
fi
# shellcheck source=scripts/lib/db_contain.sh
source "$_SELF_DIR/lib/db_contain.sh"
# shellcheck source=scripts/lib/telegram_direct.sh
source "$_SELF_DIR/lib/telegram_direct.sh"
# shellcheck source=scripts/lib/secrets_path.sh
source "$_SELF_DIR/lib/secrets_path.sh"
# shellcheck source=scripts/lib/load_secrets.sh
source "$_SELF_DIR/lib/load_secrets.sh"

if [ "$#" -ne 2 ] && [ "$#" -ne 3 ]; then
    echo "usage: db_integrity_check.sh <python> <db-file> [<st_dev>:<st_ino>]" >&2
    exit 64
fi
python="$1"
db="$2"
expect=()
# Given, even empty, it binds the verdict (the CLI refuses a malformed value).
[ "$#" -ne 3 ] || expect=(--expect-identity "$3")

# A critical alert: sent straight to Telegram, queued only when that fails.
# Not queue-first: the container queue is drained only by the server runtime
# (src/genesis/runtime/init/alert_drain.py), and both critical branches have
# just stopped the server, so a queued alert would wait for a start the
# watchdog may never make. backup.sh sends its alerts direct the same way.
_critical_alert() {
    local title="$1" body="$2" key="$3" secrets
    # The secrets are read only here: the healthy path never loads them.
    if secrets="$(genesis_secrets_path "$_ROOT")"; then
        load_secrets_file "$secrets" \
            || echo "WARNING: could not read the secrets file; the alert is queued" >&2
    fi
    if genesis_telegram_send "${title}

${body}"; then
        echo "Critical alert sent to Telegram: ${title}" >&2
        return 0
    fi
    echo "Telegram send not configured or failed; the alert is queued" >&2
    queue_alert critical db-integrity "$title" "$body" "$key"
}

# What the stops really did, for an alert body (GENESIS_DB_STOP_FAILED is set
# by genesis_db_stop_writers).
_stops_text() {
    if [ -z "${GENESIS_DB_STOP_FAILED:-}" ]; then
        echo "genesis-server and genesis-bridge were stopped"
    else
        echo "stopping genesis-server and genesis-bridge was attempted, but these could not be stopped: ${GENESIS_DB_STOP_FAILED}"
    fi
}

# Whether the next boot is forced to check first (GENESIS_DB_RECORD_GONE is set
# by genesis_db_contain_unmarked).
_record_text() {
    if [ -n "${GENESIS_DB_RECORD_GONE:-}" ]; then
        echo "The clean-stop record was removed, so the next start runs the blocking check, which refuses a corrupt database."
    else
        echo "The clean-stop record could not be confirmed removed with the server stopped, so the next start may skip its blocking check."
    fi
}

started=$(date +%s)
errfile=$(mktemp)
trap 'rm -f "$errfile"' EXIT
# The verdict is the CLI's stdout alone; a warning on stderr (a last-pass record
# it could not write, say) is logged, never read as a failed check.
out=$(PYTHONPATH="$_ROOT/src" "$python" -m genesis.db.integrity check "$db" \
    --source runtime-background --quarantine-on-failure ${expect[@]+"${expect[@]}"} 2>"$errfile")
rc=$?
took=$(( $(date +%s) - started ))
[ ! -s "$errfile" ] || sed 's/^/  stderr: /' "$errfile" >&2
# The detail is stdout, or when that is empty (a crash) the end of stderr, so
# a traceback reaches the alert. One line, printable, bounded: it goes into an
# alert body.
detail="$out"
[ -n "$detail" ] || detail="$(tail -n 5 "$errfile")"
safe=$(printf '%s' "${detail:-no output}" | LC_ALL=C tr -cd '[:print:]\n' | tr '\n' ';' | cut -c1-500)

if [ "$rc" -eq 0 ] && { [ "$out" = "OK" ] || [ "$out" = "NEW" ]; }; then
    echo "Background database integrity check took ${took}s: ${out}"
    exit 0
fi

if genesis_db_contain "$python" "$_ROOT/src" "$db"; then
    echo "Background database integrity check took ${took}s: QUARANTINED (${safe})" >&2
    _critical_alert \
        "Database quarantined: the background check found corruption" \
        "The check genesis-server deferred after a clean restart found the database damaged (${safe}). The database is quarantined, $(_stops_text), and the watchdog will not restart them while the marker stands. Nothing was repaired: recovery is a restore of a verified database." \
        "db-integrity:background-quarantine"
    exit 2
fi

if [ "$rc" -eq 3 ]; then
    echo "Background database integrity check took ${took}s: CORRUPT, quarantine marker not written (${safe})" >&2
    # The stops, then the clean-stop record the stopped server wrote is removed,
    # so the next boot runs the blocking check (scripts/lib/db_contain.sh).
    genesis_db_contain_unmarked "$python" "$_ROOT/src"
    _critical_alert \
        "Database corrupt: the background check could not quarantine it" \
        "The check genesis-server deferred after a clean restart found the database damaged (${safe}), but the quarantine marker could not be written, so nothing durable keeps the database closed. $(_stops_text). $(_record_text) Nothing was repaired: recovery is a restore of a verified database, and the marker directory needs to be writable again." \
        "db-integrity:background-corrupt-unmarked"
    exit 2
fi

echo "Background database integrity check took ${took}s: could not complete (${safe})" >&2
queue_alert warning db-integrity \
    "Background database check could not complete" \
    "The check genesis-server deferred after a clean restart did not reach a verdict (${safe}). Nothing was stopped. The backup job's check, every 6 h when its timer is on, runs the same check again." \
    "db-integrity:background-indeterminate"
exit 1
