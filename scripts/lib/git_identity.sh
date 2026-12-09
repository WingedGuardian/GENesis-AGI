#!/usr/bin/env bash
# git_identity.sh — the git identity a fresh install commits under.
#
# genesis_default_git_identity prints "<name>\t<email>". When the GitHub CLI is
# signed in, that is the account's own name and its noreply address
# (<id>+<login>@users.noreply.github.com). A squash merge then has no commit
# author other than the merging account, so GitHub adds no Co-authored-by
# trailer, and no personal address or machine name reaches a public commit.
# Without a signed-in gh (or when GitHub does not answer within 15 s) it falls
# back to "Genesis <genesis@localhost>", which never names the host.
#
# genesis_ensure_git_identity <repo> fills in whichever of user.name and
# user.email the repo does not already resolve, and leaves a set one alone.

genesis_default_git_identity() {
    local account id login name
    # A letter-like character: anything but whitespace, control characters and
    # the punctuation git strips from author names. A name with none is no name
    # ("<>" is refused by git outright), so the login stands in for it.
    local kept=$'[^[:space:][:cntrl:].,:;<>"\\\']'
    # The fields are joined by hand, not with jq's @tsv, which would turn a
    # backslash or tab in the display name into a literal escape sequence.
    # The noreply address is a GitHub.com one, so the account is GitHub.com's
    # even when GH_HOST points gh at another server.
    if command -v gh >/dev/null 2>&1 \
        && account=$(timeout 15 gh api user --hostname github.com \
            --jq '"\(.id)\t\(.login)\t\(.name // "")"' 2>/dev/null) \
        && [ -n "$account" ]; then
        IFS=$'\t' read -r id login name <<<"$account"
        # A tab or control character inside the name would split or corrupt it.
        name=${name//[$'\t\r\n']/ }
        [[ "$name" =~ $kept ]] || name=""
        if [[ "$id" =~ ^[0-9]+$ ]] && [[ "$login" =~ ^[A-Za-z0-9-]+$ ]]; then
            printf '%s\t%s\n' "${name:-$login}" "${id}+${login}@users.noreply.github.com"
            return 0
        fi
    fi
    printf '%s\t%s\n' "Genesis" "genesis@localhost"
}

genesis_ensure_git_identity() {
    local repo=$1 have_name have_email name email
    have_name=$(git -C "$repo" config user.name 2>/dev/null) || have_name=""
    have_email=$(git -C "$repo" config user.email 2>/dev/null) || have_email=""
    if [ -n "$have_name" ] && [ -n "$have_email" ]; then
        echo "  Git identity: $have_name <$have_email>"
        return 0
    fi
    IFS=$'\t' read -r name email <<<"$(genesis_default_git_identity)"
    [ -n "$have_name" ] || git -C "$repo" config user.name "$name"
    [ -n "$have_email" ] || git -C "$repo" config user.email "$email"
    echo "  Git identity set to $(git -C "$repo" config user.name) <$(git -C "$repo" config user.email)>"
}
