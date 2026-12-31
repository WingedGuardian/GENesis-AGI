#!/bin/sh
# The config wrapper owns the timeout and emits a denial if this script fails.
set -eu

git_checkout() {
    env -u GIT_DIR -u GIT_WORK_TREE -u GIT_COMMON_DIR -u GIT_CEILING_DIRECTORIES \
        -u GIT_DISCOVERY_ACROSS_FILESYSTEM git --no-optional-locks "$@"
}

common=$(git_checkout rev-parse --path-format=absolute --git-common-dir)
case "$common" in
    */.git) primary=${common%/.git} ;;
    *) exit 1 ;;
esac

phase=${1:-PreToolUse}
adapter=$primary/scripts/hooks/antigravity_guard.py
python=$primary/.venv/bin/python
case "$phase" in
    SessionStart)
        exec "$python" -E -B "$primary/scripts/hooks/antigravity_lifecycle.py" "$phase" ;;
    PreInvocation)
        payload=$(head -c 4194305)
        [ "$(printf %s "$payload" | wc -c)" -le 4194304 ] || exit 1
        cid=$(printf %s "$payload" | jq -er '
            select(.hookEventName == "PreInvocation" and (.invocationNum | type == "number"))
            | .conversationId | select(type == "string" and test("^[a-zA-Z0-9_-]+$"))')
        if printf %s "$payload" | jq -e '.invocationNum > 0' >/dev/null &&
           [ ! -s "$HOME/.gemini/antigravity-cli/brain/$cid/.genesis-notes.jsonl" ]; then
            echo '{}'
            exit 0
        fi
        # Primary installations with only tool guards still own their warning queue.
        if [ ! -f "$primary/scripts/hooks/antigravity_lifecycle.py" ]; then
            printf %s "$payload" | "$python" -E -B "$adapter" "$primary" "$phase"
            exit
        fi
        exec "$python" -E -B "$primary/scripts/hooks/antigravity_lifecycle.py" "$phase" <<EOF
$payload
EOF
        ;;
    PostToolUse)
        exec "$python" -E -B "$adapter" "$primary" "$phase" ;;
    PreToolUse) ;;
    *) exit 1 ;;
esac
output=$("$python" -E -B "$adapter" "$primary" "$phase")
printf '%s\n' "$output" | jq -ces '
    if length == 1 and (.[0] | keys == ["genesisGuardV1"])
      then .[0].genesisGuardV1 else error("Missing shared guard decision") end
    | if . == {"decision":"allow"} or
        (keys == ["decision", "reason"] and .decision == "deny"
         and (.reason | type == "string" and length > 0))
      then . else error("Invalid safety decision") end
'
