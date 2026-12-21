#!/usr/bin/env python3
"""Codex review adapter: allow recognized actions or stop for user handoff.

Internal dependencies on the Claude guards are intentional: they own command
resolution, PR scope, counting and exemptions. The default launcher uses only
the budget checks. The opt-in launcher also qualifies the target worktree.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from collections.abc import Callable
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SCRIPTS / "hooks"))

import git_push_guard as requests  # noqa: E402
import review_enforcement_commit as commits  # noqa: E402
import review_state as state  # noqa: E402
from git_repo_selection import REPO_VARS  # noqa: E402
from review_deadline import Deadline  # noqa: E402
from shell_parse import (  # noqa: E402
    _GH_ALL_VALUE_FLAGS,
    _GH_FLAG_TABLE,
    _argv,
    _gh_option,
    analyze_checked,
    gh_command,
    gh_pr_subcommand,
    git_subcommand,
    git_subcommand_index,
    mentions,
    words_with_quoting,
)


class Fixable(str):
    """A denial the agent can clear by rewriting the command and running it again.

    Every other denial is a STOP for the user: a review-budget or approval
    boundary, or evidence the adapter cannot read. Telling an agent to stop on a
    reason it could fix by itself stalls the work; telling it to retry a budget
    stop would invite it to route around the boundary. The command is still
    re-checked in full when it is run again.
    """


def _non_mutating(seg) -> bool:
    """Prove help/dry-run from option positions, never from message/path text."""
    argv = seg.argv
    if git_subcommand(argv) == "commit":
        i = git_subcommand_index(argv) + 1
        dry_run = False
        while i < len(argv):
            tok = argv[i]
            if tok == "--":
                break
            if tok in {"--help", "-h"}:
                return True
            if tok in {"--dry-run", "--no-dry-run"}:
                dry_run = tok == "--dry-run"
            elif tok.startswith("--"):
                name = tok.split("=", 1)[0]
                if name == "--gpg-sign":
                    # Git's optional key is attached, never the next token.
                    # Do not hide a following --no-dry-run behind this option.
                    i += 1
                    continue
                if name in commits._COMMIT_VALUE_LONG:
                    i += 1 if "=" in tok else 2
                    continue
                # Unknown option arity cannot establish a read-only mode.
                return False
            elif tok.startswith("-"):
                consumes_next = False
                for j, ch in enumerate(tok[1:], 1):
                    if ch in commits._COMMIT_ARG_SHORT:
                        consumes_next = j == len(tok) - 1
                        break
                    if ch == "S":  # optional attached signing key
                        break
                    if ch == "h":
                        return True
                    if ch not in "aienopqsvuz":
                        return False
                i += 2 if consumes_next else 1
                continue
            i += 1
        return dry_run
    if gh_pr_subcommand(argv) == "comment":
        invocation = gh_command(argv)
        if invocation is None or invocation.unmodelled:
            return False
        i = 1
        while i < len(argv):
            if argv[i] == "--":
                break
            flags = _GH_ALL_VALUE_FLAGS if i < invocation.path_end else _GH_FLAG_TABLE[("pr", "comment")][0]
            name, glued = _gh_option(argv[i], flags)
            if name in flags:
                i += 1 if glued is not None else 2
                continue
            if argv[i] in {"--help", "-h"}:
                return True
            i += 1
    return False


def _commit_cwd(seg) -> str | None:
    """Require one absolute, canonical literal -C, independent of native hook cwd.

    Native0.166.0 supplies execution cwd in the qualified fixture; older client
    observations omitted overrides. Explicit targeting binds the budget lookup
    to the command's repository without relying on either metadata behavior.

    Canonical means the spelling already equals its realpath: no symlink, no `..`,
    and no process-relative procfs link such as /proc/self/cwd, which the hook and
    the command would resolve in different processes.
    """
    index = git_subcommand_index(seg.argv)
    options = seg.argv[1:index]
    if len(options) == 2 and options[0] == "-C":
        target = options[1]
    else:
        return None
    if not os.path.isabs(target) or any(ch in target for ch in "$`\\*?[]{}()<>\n"):
        return None
    # "/" is refused too: its realpath "/" never equals the stripped "".
    if not Path(target).is_dir() or os.path.realpath(target) != target.rstrip("/"):
        return None
    return target.rstrip("/")


def _request_identity_reason(argv: list[str]) -> Fixable | None:
    """Admit only identities the shared hostless budget lookup resolves correctly.

    The shared boundary refuses mixed selectors and unsupported explicit hosts.
    The host must be WRITTEN: a bare OWNER/REPO resolves against gh's configured
    default host, which may be an enterprise host the budget lookup never sees.
    """
    token, _ = requests._comment_positional(argv)
    repo = requests._comment_repo_value(argv)
    if requests._unresolvable_identity(argv) is None and token is not None:
        if re.fullmatch(r"[0-9]+", token) and repo is not None:
            if re.fullmatch(r"github\.com/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", repo):
                return None
        elif (repo is None and token.startswith(("https://github.com/", "http://github.com/"))
              and requests._LITERAL_URL_RE.fullmatch(token)):
            return None
    return Fixable(
        "Use one literal PR number with --repo github.com/OWNER/REPO, or one "
        "literal github.com PR URL without --repo. Branches, implicit targets, "
        "expansions, mixed URL/repository selectors and other hosts are unsupported."
    )


def _literal_commit(seg) -> bool:
    """A message expansion can inject a path or consume an apparent dry-run flag."""
    words = words_with_quoting(seg.raw)
    return words is not None and [word for word, _ in words] == seg.argv and all(
        "$" not in word and "`" not in word
        and (quoted or not any(ch in word for ch in "*?[{}"))
        for word, quoted in words
    )


def _index_only(args: list[str]) -> bool:
    """Accept only exact metadata options. Git accepts abbreviated selectors."""
    values = {"--message", "--file", "--author", "--date", "--template",
              "--reuse-message", "--reedit-message", "--cleanup", "--squash"}
    switches = {"--amend", "--no-edit", "--edit", "--signoff", "--reset-author",
                "--quiet", "--verbose", "--allow-empty", "--allow-empty-message",
                "--no-gpg-sign", "--no-verify", "--verify", "--no-dry-run"}
    rest = iter(args)
    for arg in rest:
        name, eq, _ = arg.partition("=")
        if arg in switches or name == "--gpg-sign" or (name == "--trailer" and eq):
            continue
        if name in values:
            if not eq and next(rest, None) is None:
                return False
            continue
        # -S takes only an attached key. Message/file options take the
        # remaining cluster or the next word, even if it resembles a flag.
        match = re.fullmatch(r"-[eqsv]*(?:([mFCctS])(.*))?", arg, re.DOTALL)
        if not match or arg == "-":
            return False
        if match[1] and match[1] != "S" and not match[2] and next(rest, None) is None:
            return False
    return True


def decide(
    payload: object, *, check_commit: Callable[[dict, str], str | None] | None = None,
    staged_only: bool = False,
) -> str | None:
    """None permits execution; a reason requires denial, never a native ask."""
    if not isinstance(payload, dict) or payload.get("tool_name") != "Bash":
        return "Unreadable Codex shell-hook payload."
    tool_input = payload.get("tool_input")
    command = tool_input.get("command") if isinstance(tool_input, dict) else None
    cwd = payload.get("cwd")
    if not isinstance(command, str) or not isinstance(cwd, str) or not Path(cwd).is_dir():
        return "Cannot resolve this shell action and its working directory."

    segs, blind = analyze_checked(command)
    if blind is not None:
        if mentions(command, re.compile(r"\b(?:git|gh)\b")):
            return Fixable(f"Cannot classify this shell action: {blind.cause}. {blind.hint}")
        return None
    if staged_only and any(git_subcommand(seg.argv) == "commit" and not _literal_commit(seg) for seg in segs):
        return Fixable("Use literal staged-only commit arguments. Put complex messages in a file with -F.")
    actions = [
        seg for seg in segs if not _non_mutating(seg) and (
            git_subcommand(seg.argv) == "commit" or (
                gh_pr_subcommand(seg.argv) == "comment"
                and requests._comment_review_request(seg.argv)[2] is not False
            )
        )
    ]
    if not actions:
        return None
    # Exact raw/resolved argv agreement excludes stripped env assignments and
    # wrappers. Single top-level commands exclude prior/conditional shell state.
    if len(segs) != 1 or actions[0].depth or _argv(actions[0].raw) != actions[0].argv:
        return Fixable("Run the action as one standalone, unwrapped git/gh command.")
    if any(os.environ.get(name) for name in (*REPO_VARS, "GH_REPO")):
        return "Inherited repository-selection overrides cannot be resolved."
    if os.environ.get("GH_HOST", "github.com") not in {"", "github.com"}:
        return "Inherited GH_HOST must select github.com for the shared budget lookup."
    seg = actions[0]
    if git_subcommand(seg.argv) == "commit":
        effective_cwd = _commit_cwd(seg)
        if effective_cwd is None:
            return Fixable(
                "Use git -C followed by one literal absolute directory that is already "
                "its own real path (no symlink, no .., no /proc/self link; check it with "
                "realpath); other global options are unsupported."
            )
        # The shared checker must independently take its content-bound path.
        # Its fallback trusts marker age for forms it regards as selecting paths.
        if staged_only and (
            not _index_only(seg.argv[git_subcommand_index(seg.argv) + 1:])
            or commits._commit_can_select_content(seg.argv)
        ):
            return Fixable(
                "Use a staged-only commit. Stage the intended changes separately, review and mark "
                "that index, then run git -C /absolute/worktree commit -m 'message' without paths."
            )
        if check_commit is not None:
            return check_commit(payload, effective_cwd)
        deadline = Deadline.after(commits._COMMIT_HOOK_REGISTERED_TIMEOUT - 0.5)
        branch = state.get_current_branch(cwd=effective_cwd, deadline=deadline.expires_at)
        result = commits._branch_review_budget(
            effective_cwd, branch, deadline=deadline, segs=segs, command=command
        )
        deadline.timeout(0.001)
        if result is not None and (
            result.get("status") != "ok" or result.get("commit_approval_required") is not False
        ):
            return commits._commit_budget_reason(result)
    else:
        identity_reason = _request_identity_reason(seg.argv)
        if identity_reason is not None:
            return identity_reason

    decision, reason = requests._check_codex_round_escalation(segs, command, payload)
    if decision != "allow":
        return reason or "The shared review-request policy did not permit this action."
    return None


def main() -> int:
    try:
        reason = decide(json.load(sys.stdin))
    except Exception:  # Unreadable evidence or a broken dependency must not allow.
        reason = "The review-budget evaluator could not produce a reliable decision."
    if reason is None:
        print("allow")
        return 0
    # "deny" on stdout tells the launcher this denial was explained here. An
    # interpreter that never ran this file (a missing or unreadable script also
    # exits 2) prints nothing to stdout, so it cannot be mistaken for one.
    print("deny")
    if isinstance(reason, Fixable):
        print(
            f"BLOCKED: {reason}\nThis is not an approval stop. Rewrite the command "
            "as described and run it again; the rewritten command is checked in full.",
            file=sys.stderr,
        )
        return 2
    print(
        f"BLOCKED: {reason}\nSTOP and handoff to the user. This Codex CLI adapter "
        "cannot obtain fresh native approval. Do not retry, add an override, "
        "or treat earlier approval as permission for this action.",
        file=sys.stderr,
    )
    return 2


def _activation_error(cwd: str) -> str | None:
    """Verify Git's selection for the literal -C target, not the hook's cwd."""
    from review_commit_epoch import current_epoch, read_regular, verified_post_commit

    if os.environ.get("GENESIS_CODEX_COMMIT_REVIEW") != "1":
        return "Invalid GENESIS_CODEX_COMMIT_REVIEW setting. Use 1 or unset it at launch."
    if os.environ.get("GENESIS_CC_SESSION") == "1" or os.environ.get("GENESIS_BUILDER_KEY"):
        return "Commit-review activation requires an ordinary owner-attended Codex session."
    env = state.git_env()
    if current_epoch(cwd, env=env, timeout=3) is None:
        return "Commit review requires a usable worktree HEAD reflog."

    trusted = SCRIPTS / "hooks"
    managed = hashlib.sha256((trusted / "post-commit").read_bytes()).hexdigest()
    path = os.environ.get("GENESIS_CODEX_POST_COMMIT_PATH")
    pin = os.environ.get("GENESIS_CODEX_POST_COMMIT_SHA256")
    if (pin is None) != (path is None):
        return "Custom post-commit review requires both the verified absolute path and SHA-256."
    hook = verified_post_commit(cwd, managed if pin is None else pin, env=env, timeout=3)
    if hook is None or (path is not None and path != str(hook)):
        return "Cannot verify the selected post-commit hook. Check hook sync or the owner-verified pin."
    # A pin for the managed script must still qualify its installed helper.
    if pin is None or pin == managed:
        helper = "review_marker_storage.py"
        try:
            installed = read_regular(hook.resolve(strict=True).with_name(helper), 1024 * 1024)
        except OSError:
            installed = None
        if installed is None or installed[0] != (trusted / helper).read_bytes():
            return "Cannot verify the post-commit cleanup helper. Check hook sync."
    return None


def shared_commit_main(*, active: bool = False) -> int:
    """Run the shared checker with native refusals and advisory output."""
    import asyncio

    try:
        from codex_shared_guards import MAX_PAYLOAD_BYTES, Refused, load_json, run_guard
        from hook_output import print_json_bounded
    except Exception:
        print("BLOCKED: Shared commit-review adapter could not load.", file=sys.stderr)
        return 2

    notes = ""

    def check_commit(payload: dict, cwd: str) -> str | None:
        nonlocal notes
        # The runner scrubs these variables. Refuse instead of inspecting a
        # different index or repository from the one the command would use.
        if any(os.environ.get(key) for key in state.GIT_ENV_UNSET):
            return Fixable("Run Git without inherited Git selection overrides.")
        if active:
            reason = _activation_error(cwd)
            if reason:
                return reason
        argv = [sys.executable, str(SCRIPTS / "review_enforcement_commit.py")]
        if active:
            argv.append("--codex-commit-review")
        notes = asyncio.run(run_guard(
            argv, payload, commits._COMMIT_HOOK_REGISTERED_TIMEOUT + 1, require_allow=active,
        ))
        return None

    try:
        raw = sys.stdin.buffer.read(MAX_PAYLOAD_BYTES + 1)
        if len(raw) > MAX_PAYLOAD_BYTES:
            raise Refused("Codex hook input exceeds its size limit.")
        payload = load_json(raw)
        if not isinstance(payload, dict) or payload.get("hook_event_name") != "PreToolUse":
            raise Refused("Unreadable Codex PreToolUse event.")
        cwd = payload.get("cwd")
        tool_input = payload.get("tool_input")
        command = tool_input.get("command") if isinstance(tool_input, dict) else None
        if not isinstance(cwd, str) or not Path(cwd).is_absolute() or not Path(cwd).is_dir():
            raise Refused("Could not establish the Codex tool's working directory.")
        if not isinstance(command, str) or not command.strip():
            raise Refused("Could not read the Codex tool action.")
        reason = decide(payload, check_commit=check_commit, staged_only=active)
        if reason is not None:
            print(f"BLOCKED: {reason}", file=sys.stderr)
            if not isinstance(reason, Fixable):
                print("Stop and raise this with the owner.", file=sys.stderr)
            return 2
        if notes:
            print_json_bounded(
                {"hookSpecificOutput": {"hookEventName": "PreToolUse", "additionalContext": notes}},
                text_keys=("hookSpecificOutput.additionalContext",),
            )
    except Refused as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except Exception:
        print("BLOCKED: Shared commit-review adapter did not complete.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ["--active-commit-review"]:
        os.environ["GENESIS_REQUIRE_REVIEW_EPOCH"] = "1"
        status = shared_commit_main(active=True)
        if status == 0:
            # Consumed by the project launcher before forwarding any advisory.
            print("GENESIS_COMMIT_REVIEW_OK")
        sys.exit(status)
    if sys.argv[1:] == ["--shared-commit-review"]:
        sys.exit(shared_commit_main())
    if len(sys.argv) != 1:
        print("BLOCKED: Unknown Codex review adapter mode.", file=sys.stderr)
        sys.exit(2)
    sys.exit(main())
