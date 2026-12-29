# shellcheck shell=bash
# Send one Telegram message straight to the Bot API. Sourced, not executed.
#
# genesis_telegram_send <text> [parse_mode]
#   0  sent
#   1  not configured (TELEGRAM_BOT_TOKEN or TELEGRAM_FORUM_CHAT_ID empty)
#   2  the send failed (network, token, a rejected message)
#
# For scripts whose alert must reach the owner while the server is down: the
# container alert queue is drained only by the server runtime. Callers keep
# their own fallback (queue_alert) for a non-zero result. Shared by backup.sh
# and db_integrity_check.sh. parse_mode is sent only when given.
genesis_telegram_send() {
    local text="$1" parse_mode="${2:-}" encoded body
    [ -n "${TELEGRAM_BOT_TOKEN:-}" ] || return 1
    [ -n "${TELEGRAM_FORUM_CHAT_ID:-}" ] || return 1
    encoded="$(printf '%s' "$text" | python3 -c 'import sys,json; print(json.dumps(sys.stdin.read()))')" \
        || return 2
    body="{\"chat_id\":\"${TELEGRAM_FORUM_CHAT_ID}\",\"text\":${encoded}"
    [ -z "$parse_mode" ] || body="${body},\"parse_mode\":\"${parse_mode}\""
    body="${body}}"
    # Bounded: a stalled send must not hold back the caller's queue fallback.
    curl -sf --connect-timeout 10 --max-time 30 -X POST \
        "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" \
        -H "Content-Type: application/json" \
        -d "$body" \
        > /dev/null 2>&1 || return 2
    return 0
}
