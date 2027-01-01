"""Attended lifecycle bookkeeping and context. Never authorize a tool call."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from antigravity_guard import _MAX_INPUT, load_json, notes, reply
from guard_dispatch import SHELL_GUARDS

SCRIPTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPTS.parent / "src"))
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


def bind_secrets():
    """The parent and every renderer must screen against the same primary file."""
    override = os.environ.get("SECRETS_PATH")
    # The canonical resolver expands tilde paths itself. Leave malformed
    # ones for strict screening to reject without disrupting guard notes.
    if override and not override.startswith("~"):
        os.environ["SECRETS_PATH"] = str(SCRIPTS.parent / override)


def checked(text, *, clipped=False):
    """Withhold a whole part on credential matches or scanner failure."""
    try:
        from secret_values import redact

        from genesis.security.output_scanner import (
            LOCATION_FINDINGS,
            redact_credentials,
            scan_outbound_normalised,
        )

        if (redact(text, strict=True, partial=clipped) != text or redact_credentials(text)[1]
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
            return checked(text, clipped=True) if text.strip() else ""
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return f"Genesis context unavailable for {' '.join(argv)}."


def startup(payload, *, charter=True, join_rules=False):
    try:
        chunks = rules((SCRIPTS.parent / "CLAUDE.md").read_bytes())
    except (OSError, ValueError):
        chunks = ("Genesis withheld the project rules. Stop and tell the owner before acting.",)
    if join_rules:
        chunks = ("".join(chunks),)
    with ThreadPoolExecutor(max_workers=3) as pool:
        parts = list(pool.map(lambda argv: run(argv, payload), _PARTS if charter else _PARTS[1:]))
    return [*chunks, *filter(None, parts)]


def interactive(args, cid=None):
    """The qualified local terminal grammar excludes print, daemon and attach."""
    if args[:1] == ["--no-server"]:
        args = args[1:]
    if args[:1] == ["--conversation"]:
        if args != ["--conversation", cid] or not cid or not re.fullmatch(
            r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", cid
        ):
            return False
    elif args not in ([], ["-c"], ["--continue"]) and not (
        len(args) == 2 and args[0] in {"--model", "-i", "--prompt-interactive"}
        and args[1].strip() and not args[1].startswith("-")
    ):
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
    return (fields[19], fields[2], fields[4]), foreground, (proc / "cmdline").read_bytes(), (proc / "exe").stat()


def attended(pin, cid=None):
    return pinned_parent(pin, cid, interactive)


def pinned_parent(pin, cid, accepts):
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
        if not accepts(cmd[:-1].decode().split("\0")[1:], cid):
            return False
        with (proc / "exe").open("rb") as binary:
            if not os.path.samestat(identity, os.fstat(binary.fileno())):
                return False
            digest = hashlib.file_digest(binary, "sha256").hexdigest()
        return digest == pin.binaries[pin.executable] and before == _snapshot(proc) and pid == os.getppid()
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
    return attended(pin, cid)


def session_tag(event) -> tuple[str, Path | None]:
    """Return screened context and the database of a confirmed registration."""
    unavailable = "Genesis registration unavailable. Protected calls remain denied."
    confirmed_path = None
    try:
        from ledger_inventory import inventory

        from genesis.db.admission import database_is_fenced
        from genesis.db.crud.terminal_registration import ensure_terminal_session_and_charter_sync
        from genesis.db.integrity import ro_uri
        from genesis.env import genesis_db_path

        sid = event["conversationId"]
        path = genesis_db_path()
        if not path.is_absolute():
            return unavailable, None
        path = path.resolve(strict=True)
        status = ensure_terminal_session_and_charter_sync(
            path, sid, client="antigravity", model=event.get("modelName"),
        )
        if status not in {"created", "active"} or database_is_fenced(path):
            return unavailable, None
        # Pin the read snapshot before rendering. A changed owner or missing
        # charter between commit and read must not disclose another session.
        with closing(sqlite3.connect(ro_uri(path), uri=True, timeout=0.3)) as conn:
            conn.execute("BEGIN")
            if not conn.execute(
                "SELECT 1 FROM cc_sessions WHERE id=? AND cc_session_id=id "
                "AND client='antigravity' AND session_type='foreground' AND source_tag='foreground' "
                "AND status='active' AND pid IS NULL "
                "AND NOT EXISTS (SELECT 1 FROM cc_sessions WHERE cc_session_id=? AND id IS NOT ?)",
                (sid, sid, sid),
            ).fetchone():
                return unavailable, None
            confirmed_path = path
            ledger = inventory(conn, sid, screen=checked)
        if not ledger or len(ledger.encode()) > 2200 or "\0" in ledger:
            return unavailable, confirmed_path
        tag = checked(f"Genesis Antigravity session {sid}. Protected calls remain denied.\n{ledger}")
        return tag, confirmed_path
    except Exception:
        # A database, import, decoding or screening failure cannot suppress
        # guard advisories. The next eligible user turn retries independently.
        return unavailable, confirmed_path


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
    if not isinstance(event.get("cwd"), str) or not Path(event["cwd"]).is_absolute():
        return []
    tag, _ = session_tag(event)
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

    if not Path(event["cwd"]).is_absolute():
        return []
    tag, heartbeat_path = session_tag(event)
    payload = dict(hook_event_name="UserPromptSubmit", cwd=event["cwd"], prompt=prompt)

    return [tag, *prompt_parts(payload, "antigravity", event["conversationId"], heartbeat_path)]


def prompt_parts(payload, client=None, sid=None, heartbeat_path=None):
    def run_part(argv):
        if argv[0] == "proactive_memory_hook.py" and heartbeat_path is not None:
            return run(argv, dict(payload, external_client=client, session_id=sid,
                                  heartbeat_db_path=str(heartbeat_path)))
        return run(argv, payload)

    with ThreadPoolExecutor(max_workers=len(_TURN)) as pool:
        parts = pool.map(run_part, _TURN)
        return list(filter(None, parts))


def main():
    bind_secrets()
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
