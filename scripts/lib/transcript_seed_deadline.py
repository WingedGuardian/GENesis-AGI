"""Supervise the complete lock-held seed or export operation."""

import os
import shutil
import signal
import subprocess
import sys
import time

_STOP_GRACE_SECONDS = 2


def group_timeout(deadline):
    # Match the backup backend's GNU requirement. On Ubuntu with uutils,
    # gnutimeout is the binary whose final signal reaches the whole group.
    for name in ("gnutimeout", "timeout"):
        candidate = shutil.which(name)
        if candidate is not None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                version = subprocess.run(
                    [candidate, "--version"], capture_output=True,
                    timeout=min(2, remaining), check=False,
                )
            except subprocess.TimeoutExpired:
                break
            if version.returncode == 0 and b"GNU coreutils" in version.stdout:
                return candidate
    return None


def signal_group(worker, sig):
    if worker.pid is None or worker.pid <= 1:
        return False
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


def _wait_for_worker(worker, deadline, is_cancelled):
    while not is_cancelled():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            result = worker.wait(timeout=min(remaining, 0.2))
        except subprocess.TimeoutExpired:
            continue
        # An operation timer can report expiry just before wait() times out.
        if time.monotonic() < deadline:
            return result
        break
    return None


def main():
    script, action, batch, directory, budget, *captures = sys.argv[1:]
    deadline = time.monotonic() + int(budget)
    cancelled = None

    def note_cancel(sig, _frame):
        nonlocal cancelled
        cancelled = sig

    signal.signal(signal.SIGINT, note_cancel)
    signal.signal(signal.SIGTERM, note_cancel)
    timeout = group_timeout(deadline)
    if cancelled is not None:
        return 128 + cancelled
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        print("transcript pool: batch deadline expired", file=sys.stderr)
        return 124
    if timeout is None:
        sys.exit("transcript pool: GNU timeout is required for bounded migration")
    worker = subprocess.Popen(
        [
            # This group timer survives loss of the supervisor. Ordinarily the
            # supervisor sends TERM first so the worker can clean up privately.
            timeout, "--signal=KILL", str(remaining + _STOP_GRACE_SECONDS),
            "bash", "-c", 'readonly _SEED_DEADLINE="$1"; source "$2" "${@:3}"',
            "transcript-pool-worker", str(deadline),
            script, action, batch, directory, budget, *captures,
        ],
        start_new_session=True,
    )
    result = _wait_for_worker(worker, deadline, lambda: cancelled is not None)
    if result is not None and 0 <= result < 128 and cancelled is None:
        return result
    stop_worker(worker)
    if cancelled is not None:
        return 128 + cancelled
    if result is not None:
        return 128 - result if result < 0 else result
    print("transcript pool: batch deadline expired", file=sys.stderr)
    return 124


if __name__ == "__main__":
    sys.exit(main())
