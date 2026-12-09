"""Entry point the Claude SDK invokes to own a window's Linux process group."""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

ENV_KEYS = "GENESIS_EGO_LAUNCH_ENV_KEYS"
SCOPE = "GENESIS_EGO_LAUNCH_SCOPE"
_SDK_ENV = {
    "CLAUDE_AGENT_SDK_VERSION",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_EMIT_SESSION_STATE_EVENTS",
    "CLAUDE_CODE_SDK_READS_SESSION_STATE",
}


def process_start_ticks(pid: int) -> int:
    stat = Path(f"/proc/{pid}/stat").read_text()
    return int(stat.rsplit(")", 1)[1].split()[19])


def main() -> None:
    claude, scratch, parent, *args = sys.argv[1:]
    if args == ["-v"]:
        # The SDK's version probe runs outside its configured child environment.
        os.execv(claude, [claude, *args])  # noqa: S606 - installer-pinned executable

    directory = Path(scratch)
    env_keys = set(json.loads(os.environ[ENV_KEYS])) | _SDK_ENV
    child_env = {key: value for key, value in os.environ.items() if key in env_keys}
    scope = json.loads(os.environ[SCOPE])
    os.setsid()
    pid = os.getpid()
    start_ticks = process_start_ticks(pid)
    receipt = directory / "process.tmp"
    try:
        receipt.write_text(json.dumps({"pid": pid, "start_ticks": start_ticks}))
        receipt.replace(directory / "process.json")
    except BaseException:
        receipt.unlink(missing_ok=True)
        raise

    # An SDK process start alone is not authority to begin thinking. The
    # parent must persist this receipt and acknowledge it before the exec.
    while os.getppid() == int(parent) and directory.is_dir():
        if (directory / "approved").is_file():
            command = [*scope, claude, *args]
            os.execvpe(command[0], command, child_env)  # noqa: S606 - Genesis-prepared argv
        time.sleep(0.02)
    raise SystemExit("window launcher lost its parent before acknowledgement")


if __name__ == "__main__":
    main()
