"""Select a role for the workspace MCP entry before clearing dispatch context.

This distinguishes supported local CLI launches from multiplexed sessions.
It is not authentication against someone who can run code as this OS user.
"""

from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import codex_owner_mcp as launcher  # noqa: E402
from antigravity_json import settings_object  # noqa: E402

# Executable identities from the Linux x64 terminal qualification, independent
# of installation location or filename. Requalify the process shape on upgrade.
_QUALIFIED = {
    "93a2c733b736b700109b4efe9455e553fd97727d69f3dd3974cda0229b899a57",  # 1.6.1  # pragma: allowlist secret
    "d44ab3fb5911bb0d5cf11ec64b53c6bb5f53d2958b01431c99ab3c3750052fab",  # 1.6.2  # pragma: allowlist secret
}


def _local_defaults() -> bool:
    path = Path.home() / ".gemini/antigravity-cli/settings.json"
    try:
        settings = settings_object(path.read_bytes())
    except FileNotFoundError:
        return not path.is_symlink()
    except (ValueError, RecursionError):
        return False
    return (isinstance(settings, dict) and settings.get("sharedServer", "off") == "off"
            and settings.get("agentViewOnStart", False) is False)


def _dedicated(args: list[str], foreground: bool) -> bool:
    """Accept a small grammar. Never infer mode from text inside a prompt."""
    embedded = args[:1] == ["--no-server"]
    if embedded:
        args = args[1:]
    printing = False
    seen = set()
    while args:
        flag = args[0]
        if flag in seen or len(args) < 2 or not args[1] or args[1].startswith("-"):
            return False
        if flag in {"-p", "--print", "--prompt"} and not printing:
            printing = True
        elif flag not in {"--model", "--output-format", "--print-timeout"}:
            return False
        seen.add(flag)
        args = args[2:]
    # Nothing records how --no-server interacts with sharedServer or
    # agentViewOnStart, so every launch reads the local settings.
    if printing:
        return embedded and _local_defaults()
    return foreground and _local_defaults()


def _snapshot(parent: Path) -> tuple[str, bool, bytes, os.stat_result]:
    # proc_pid_stat(5) fields 5, 7, 8 and 22. comm can contain spaces and ')'.
    fields = (parent / "stat").read_text().rsplit(")", 1)[1].split()
    foreground = fields[4] != "0" and fields[2] == fields[5]
    return fields[19], foreground, (parent / "cmdline").read_bytes(), (parent / "exe").stat()


def dedicated_parent() -> bool:
    try:
        pid = os.getppid()
        parent = Path("/proc") / str(pid)
        if pid <= 1 or parent.stat().st_uid != os.getuid():
            return False
        before = _snapshot(parent)
        _, foreground, command, identity = before
        if not command.endswith(b"\0") or not command.split(b"\0", 1)[0]:
            return False
        if not _dedicated(command[:-1].decode().split("\0")[1:], foreground):
            return False
        with (parent / "exe").open("rb") as binary:
            if not os.path.samestat(identity, os.fstat(binary.fileno())):
                return False
            digest = hashlib.sha256()
            for block in iter(lambda: binary.read(1024 * 1024), b""):
                digest.update(block)
        return digest.hexdigest() in _QUALIFIED and before == _snapshot(parent) and pid == os.getppid()
    except (OSError, ValueError, IndexError, RecursionError, RuntimeError):
        return False


def main() -> None:
    server = launcher.server_name(sys.argv[1:])
    primary = launcher.runtime_root() / "scripts" / "antigravity_workspace.py"
    if primary != Path(__file__).resolve():
        # Resolve provenance with the deployed code. An older primary that
        # lacks this entry point must not receive an ordinary owner invocation.
        os.execv(sys.executable, [sys.executable, "-I", "-S", str(primary), "--server", server])  # noqa: S606
    if not launcher.is_unattended(os.environ) and not dedicated_parent():
        print("Genesis could not verify a dedicated Antigravity session. "
              "Using restricted health and memory tools.", file=sys.stderr)
        os.environ["GENESIS_CC_SESSION"] = "1"
    launcher.main(["--antigravity", "--server", server])


if __name__ == "__main__":
    main()
