"""Supervise the complete lock-held seed or export operation."""

import os
import shutil
import signal
import subprocess
import sys
import time

_STOP_GRACE_SECONDS = 2


def group_timeout():
    # Match the backup backend's GNU requirement. On Ubuntu with uutils,
    # gnutimeout is the binary whose final signal reaches the whole group.
    for name in ("gnutimeout", "timeout"):
        candidate = shutil.which(name)
        if candidate is not None:
            version = subprocess.run(
                [candidate, "--version"], capture_output=True, timeout=2, check=False
            )
            if version.returncode == 0 and b"GNU coreutils" in version.stdout:
                return candidate
    sys.exit("transcript pool: GNU timeout is required for bounded migration")


def signal_group(worker, sig):
    try:
        os.killpg(worker.pid, sig)
    except ProcessLookupError:
        return False
    return True


def stop_worker(worker):
    signal_group(worker, signal.SIGTERM)
    until = time.monotonic() + _STOP_GRACE_SECONDS
    while time.monotonic() < until:
        worker.poll()
        if not signal_group(worker, 0):
            return
        time.sleep(0.05)
    signal_group(worker, signal.SIGKILL)
    worker.wait()


def main():
    script, action, batch, directory, budget, *captures = sys.argv[1:]
    deadline = time.monotonic() + int(budget)
    cancelled = None

    def note_cancel(sig, _frame):
        nonlocal cancelled
        cancelled = sig

    signal.signal(signal.SIGINT, note_cancel)
    signal.signal(signal.SIGTERM, note_cancel)
    timeout = group_timeout()
    if cancelled is not None:
        return 128 + cancelled
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        print("transcript pool: batch deadline expired", file=sys.stderr)
        return 124
    worker = subprocess.Popen(
        [
            # This group timer survives loss of the supervisor. Ordinarily the
            # supervisor sends TERM first so the worker can clean up privately.
            timeout, "--signal=KILL", str(remaining + _STOP_GRACE_SECONDS),
            "bash", "-c", 'source "$1" "${@:2}"', "transcript-pool-worker",
            script, action, batch, directory, budget, *captures,
        ],
        start_new_session=True,
    )
    while cancelled is None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            result = worker.wait(timeout=min(remaining, 0.2))
        except subprocess.TimeoutExpired:
            continue
        if 0 <= result < 128 and cancelled is None:
            return result
        stop_worker(worker)
        if cancelled is not None:
            return 128 + cancelled
        return 128 - result if result < 0 else result
    stop_worker(worker)
    if cancelled is not None:
        return 128 + cancelled
    print("transcript pool: batch deadline expired", file=sys.stderr)
    return 124


if __name__ == "__main__":
    sys.exit(main())
