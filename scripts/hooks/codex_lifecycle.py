"""Project context for direct managed Codex terminals. Never grant tool access."""

import json
import os
import re
import stat
import sys
from contextlib import ExitStack
from pathlib import Path

import antigravity_lifecycle as shared
from guard_contract import load_json
from lib.harness_align import NATIVE_CODEX_CONFIG, codex_pin, report_status

_START = "SessionStart"
_PROMPT = "UserPromptSubmit"
_LIMITS = {_START: 420_000, _PROMPT: 190_000}
_HEADER = 256 * 1024
_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def interactive(args, sid):
    """Accept only the managed prefix and unambiguous TUI argument shapes."""
    if args[:3] != ["--no-daemon", "-c", NATIVE_CODEX_CONFIG]:
        return False
    tail = args[3:]
    if tail[:2] == ["resume", sid]:
        tail = tail[2:]
    if not tail:
        return True
    if len(tail) == 2 and tail[0] == "--":
        return bool(tail[1].strip())
    # A single command word could be a subcommand or alias (including e).
    return len(tail) == 1 and not tail[0].startswith("-") and len(tail[0].split()) > 1


def user_thread(path, sid):
    """Only the first record. It describes the original thread, never the current launch."""
    try:
        root = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
        if not root.is_absolute() or ".." in root.parts:
            return False
        relative = path.relative_to(root / "sessions")
        if not re.fullmatch(r"\d{4}/\d\d/\d\d/rollout-\d{4}-\d\d-\d\dT\d\d-\d\d-\d\d-" + sid + r"\.jsonl",
                            str(relative)):
            return False
        with ExitStack() as stack:
            parent = None
            for part in path.parent.parts:
                parent = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY, dir_fd=parent)
                stack.callback(os.close, parent)
            fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
                return False
            with open(fd, "rb", closefd=False) as stream:
                line = stream.readline(_HEADER)
        if not line.endswith(b"\n"):
            return False
        record = load_json(line.decode())
        meta = record["payload"]
        return (record["type"] == "session_meta" and meta["thread_source"] == "user"
                and meta["id"] == meta["session_id"] == sid
                and (meta["source"], meta["originator"]) in (("cli", "codex-tui"), ("exec", "codex_exec")))
    except (OSError, KeyError, TypeError, ValueError, RecursionError):
        return False


def context(event, phase):
    if not isinstance(event, dict) or phase not in _LIMITS or event.get("hook_event_name") != phase:
        return ""
    if shared.is_unattended(os.environ) or os.getenv("GENESIS_BUILDER_KEY"):
        return ""
    sid, cwd, path = (event.get(k) for k in ("session_id", "cwd", "transcript_path"))
    if (not isinstance(sid, str) or not _ID.fullmatch(sid) or not isinstance(path, str)
            or not isinstance(cwd, str) or cwd != os.getcwd()):
        return ""
    payload = dict(hook_event_name=phase, cwd=cwd)
    if phase == _START:
        if event.get("source") not in ("startup", "resume", "clear", "fork", "compact"):
            return ""
        payload.update(source=event["source"], genesis_external=True)
    else:
        prompt = event.get("prompt")
        if (not isinstance(prompt, str) or not prompt.strip() or "\0" in prompt
                or len(prompt.encode()) > shared._MAX_INPUT):
            return ""
        payload.update(prompt=prompt)

    pin = codex_pin()
    if not shared.pinned_parent(pin, sid, interactive) or not user_thread(Path(path), sid):
        return ""
    if phase == _START:
        status = report_status(Path.home(), pin)
        label = f"Genesis guards configured for shell commands: {len(shared.SHELL_GUARDS)} named checks"
        parts = [f"{label}. Running {pin.version}. {status}.", *shared.startup(payload, charter=False, join_rules=True)]
    else:
        parts = shared.prompt_parts(payload)
    result = "\n".join(parts)
    return result if len(result.encode()) <= _LIMITS[phase] else ""


def main():
    try:
        shared.bind_secrets()
        phase = sys.argv[1]
        raw = sys.stdin.buffer.read(shared._MAX_INPUT + 1)
        if len(raw) > shared._MAX_INPUT:
            return
        text = context(load_json(raw.decode()), phase)
        if text:
            print(json.dumps({"hookSpecificOutput": {"hookEventName": phase, "additionalContext": text}}))
    except Exception:
        # An advisory hook cannot wedge the terminal or echo private input.
        return


if __name__ == "__main__":
    main()
