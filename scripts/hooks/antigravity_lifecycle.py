"""Read-only lifecycle context. Attendance is a disclosure check, never write approval."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from antigravity_guard import _MAX_INPUT, load_json, notes, reply
from guard_dispatch import SHELL_GUARDS

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS))
from codex_owner_mcp import is_unattended  # noqa: E402
from lib.harness_align import antigravity_pin, report_status  # noqa: E402

_TURN = (
    ("genesis_urgent_alerts.py", "--external-context"),
    ("proactive_memory_hook.py", "--recall-only"),
    ("hooks/skill_injection_hook.py", "--external-context"),
    ("review_enforcement_prompt.py",),
)
_LIMIT = 45_000
_CONTEXT = "genesis_session_context.py"
_PARTS = (
    (_CONTEXT, "--part", "charter"),
    (_CONTEXT, "--part", "identity-core", "--only", "soul"),
    (_CONTEXT, "--part", "identity-core", "--only", "steering"),
    ("learned_rules_context.py",),
    (_CONTEXT, "--part", "identity-user"),
    (_CONTEXT, "--part", "knowledge"),
    ("surface_handoffs.py",),
)


def checked(text):
    """Withhold a whole part on credential matches or scanner failure."""
    try:
        from secret_values import redact

        from genesis.security.output_scanner import (
            LOCATION_FINDINGS,
            redact_credentials,
            scan_outbound_normalised,
        )

        if (redact(text, strict=True) != text or redact_credentials(text)[1]
                or scan_outbound_normalised(text) - LOCATION_FINDINGS):
            raise ValueError("sensitive context")
    except Exception as exc:
        raise ValueError("unverified context") from exc
    return text


def rules(data: bytes) -> tuple[str, str]:
    """Split without normalizing line endings or cutting a UTF-8 character."""
    checked(data.decode())
    cuts = (m.start() for m in re.finditer(rb"(?m)^## ", data))
    index = min((i for i in cuts if 0 < i < _LIMIT and len(data) - i < _LIMIT),
                key=lambda i: abs(len(data) - 2 * i))
    return data[:index].decode(), data[index:].decode()


def run(argv, payload):
    """No shell, no inherited import path, no stderr in the model request."""
    try:
        flags = ["--external-context"] if argv[0] == _CONTEXT else []
        # Only the review reminder needs the actual worktree. Select its
        # script and interpreter from the primary just like the other parts.
        review = argv[0] == "review_enforcement_prompt.py"
        cwd = Path(payload["cwd"]) if review else SCRIPTS.parent
        if not cwd.is_absolute():
            raise ValueError("relative working directory")
        result = subprocess.run(
            [sys.executable, "-E", "-B", str(SCRIPTS / argv[0]), *flags, *argv[1:]],
            input=b"" if review else json.dumps(payload).encode(), cwd=cwd,
            capture_output=True, check=True, timeout=12,
        )
        text = result.stdout.decode()
        if "\0" not in text and len(result.stdout) < _LIMIT:
            return checked(text) if text.strip() else ""
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return f"Genesis context unavailable for {' '.join(argv)}."


def startup(payload):
    try:
        chunks = rules((SCRIPTS.parent / "CLAUDE.md").read_bytes())
    except (OSError, ValueError):
        chunks = ("Genesis withheld the project rules. Stop and tell the owner before acting.",)
    with ThreadPoolExecutor(max_workers=3) as pool:
        parts = list(pool.map(lambda argv: run(argv, payload), _PARTS))
    return [*chunks, *filter(None, parts)]


def interactive(args):
    """The qualified local terminal grammar excludes print, daemon and attach."""
    if args[:1] == ["--no-server"]:
        args = args[1:]
    if args and not (len(args) == 2 and args[0] == "--model" and args[1].strip() and not args[1].startswith("-")):
        return False
    path = Path.home() / ".gemini/antigravity-cli/settings.json"
    try:
        settings = load_json(path.read_bytes().decode())
    except FileNotFoundError:
        return not path.is_symlink()
    except (OSError, ValueError, RecursionError):
        return False
    return (isinstance(settings, dict) and settings.get("sharedServer", "off") == "off"
            and settings.get("agentViewOnStart", False) is False)


def _snapshot(proc):
    # proc_pid_stat(5) fields 5, 7, 8 and 22. comm can itself include ')'.
    fields = (proc / "stat").read_text().rsplit(")", 1)[1].split()
    foreground = fields[4] != "0" and fields[2] == fields[5]
    return fields[19], foreground, (proc / "cmdline").read_bytes(), (proc / "exe").stat()


def attended(pin):
    """Only the direct, stable pinned process. Both shells exec their successor."""
    try:
        pid = os.getppid()
        proc = Path("/proc") / str(pid)
        if pid <= 1 or proc.stat().st_uid != os.getuid():
            return False
        before = _snapshot(proc)
        _, foreground, cmd, identity = before
        if not foreground or not cmd.endswith(b"\0") or not cmd.split(b"\0", 1)[0]:
            return False
        if not interactive(cmd[:-1].decode().split("\0")[1:]):
            return False
        with (proc / "exe").open("rb") as binary:
            if not os.path.samestat(identity, os.fstat(binary.fileno())):
                return False
            digest = hashlib.file_digest(binary, "sha256").hexdigest()
        return digest == pin.binaries["antigravity"] and before == _snapshot(proc) and pid == os.getppid()
    except (OSError, ValueError, IndexError, RuntimeError):
        return False


def eligible(event, pin):
    cid = event.get("conversationId")
    if not isinstance(cid, str) or not re.fullmatch("[a-zA-Z0-9_-]{1,128}", cid):
        return False
    if event.get("rootConversationId") != cid or is_unattended(os.environ) or os.getenv("GENESIS_BUILDER_KEY"):
        return False
    if event.get("artifactDirectoryPath") != str(Path.home() / ".gemini/antigravity-cli/brain" / cid):
        return False
    return attended(pin)


def start(event):
    if event.get("rootConversationId") != event.get("conversationId"):
        return []
    label = f"Genesis guards configured for shell commands: {len(SHELL_GUARDS)} named checks"
    try:
        pin = antigravity_pin()
        status = report_status(Path.home(), pin)
    except (OSError, KeyError, ValueError, TypeError, RuntimeError):
        return [f"{label}. Pin status unavailable. Private startup context withheld."]
    if not eligible(event, pin):
        return [f"{label}. {status}. Unverified terminal or version. Private startup context withheld."]
    tag = (f"Antigravity conversation {event['conversationId']}. No Genesis session or ledger is registered. "
           "Use only tools actually available here. Protected calls remain denied.")
    payload = dict(hook_event_name="SessionStart", cwd=event["cwd"], source="startup",
                   genesis_external=True, external_tag=tag)
    return [f"{label}. Running {pin.version}. {status}.", *startup(payload)]


def turn(event):
    number = event.get("invocationNum")
    if type(number) is not int or number != 0:
        return []
    prompt = event.get("lastUserInput")
    if not isinstance(prompt, str) or not prompt.strip() or not isinstance(event.get("cwd"), str):
        return []
    try:
        if not eligible(event, antigravity_pin()):
            return []
    except (OSError, KeyError, ValueError, TypeError, RuntimeError):
        return []

    # Registration and ledger reads belong to the session lifecycle stage.
    # Never pass the native id to a Claude session reader or writer.
    tag = f"Antigravity conversation {event['conversationId']}. Genesis ledger unavailable until registration."
    payload = dict(hook_event_name="UserPromptSubmit", cwd=event["cwd"], prompt=prompt)
    with ThreadPoolExecutor(max_workers=len(_TURN)) as pool:
        parts = pool.map(lambda argv: run(argv, payload), _TURN)
        return [tag, *filter(None, parts)]


def main():
    phase = sys.argv[1]
    raw = sys.stdin.buffer.read(_MAX_INPUT + 1)
    if len(raw) > _MAX_INPUT:
        raise ValueError("Oversized event")
    event = load_json(raw)
    if event["hookEventName"] != phase:
        raise ValueError("Unexpected event")
    if phase == "SessionStart":
        reply(phase, messages=start(event))
    elif phase == "PreInvocation":
        messages = turn(event)
        with notes.drain(event) as batch:
            reply(phase, messages=[*batch, *messages])


if __name__ == "__main__":
    main()
