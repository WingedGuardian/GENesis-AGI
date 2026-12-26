"""update.sh waits for the sessions genesis-server launched before stopping it (#2867).

Runs the shipped `session-wait` block of scripts/update.sh under bash with the
server's answers stubbed: `_refuse_if_sessions` (lib/server_session_refusal.sh)
returns a scripted sequence of results, and the process scan reads its rows from a
fixture file. Every cell the design names is driven: nothing running, sessions that
finish, sessions that outlast the bound, a server that cannot be asked (with and
without a readable process tree), --no-wait, the update's own session, and an
interrupt during the wait. The announcement at the stop is driven separately.
"""

import os
import re
import signal
import subprocess
import time
from pathlib import Path

import pytest

from tests.test_scripts._update_source import UPDATE_SH


def _section(name: str) -> str:
    m = re.search(rf"# BEGIN {name}[^\n]*\n(.*?)# END {name}\n", UPDATE_SH.read_text(), re.DOTALL)
    assert m, f"{name} block"
    return m.group(1)


def _block() -> str:
    """The refusal (run early, after the lock) and the wait (run before the stop)."""
    return _section("own-session-refusal") + _section("session-wait")


_STUBS = r"""
set -Eeuo pipefail
_positive_int() { [[ "$1" =~ ^[0-9]+$ ]] && [ "$((10#$1))" -gt 0 ]; }
_clear_deploy_state() { echo clear-state >> "$CALLS"; }
queue_alert() { echo "alert|$3|$4|$5" >> "$CALLS"; }
git() { echo "git $*" >> "$CALLS"; }
alert_stable_key() { printf '%s:key\n' "$1"; }
_SERVER_SESSIONS_PY='import os,sys; sys.stdout.write(open(os.environ["ROWS"]).read())'
systemctl() {
    case "$*" in
        *is-active*) [ "${SERVER_ACTIVE:-1}" = 1 ] ;;
        *MainPID*) echo 4242 ;;
        *) return 0 ;;
    esac
}
_refuse_if_sessions() {
    echo "poll ALLOW=$ALLOW_KILLING" >> "$CALLS"
    [ -z "${SLOW_POLL:-}" ] || sleep "$SLOW_POLL"
    local code
    code="$(head -n1 "$SEQ" 2>/dev/null || true)"
    sed -i 1d "$SEQ" 2>/dev/null || true
    case "${code:-0}" in
        0) echo "  Ending these sessions with the restart (--allow-killing $ALLOW_KILLING):"
           [ -z "${LISTING:-}" ] || printf '%s\n' "$LISTING" ;;
        1) { echo "ERROR: genesis-server is running Claude Code sessions it launched, and a restart ends them:"
             echo "    process 123@456, running $(grep -c '^poll' "$CALLS")m"
             echo "  Nothing changed. Wait for them to finish, or pass --allow-killing"; } >&2
           exit 1 ;;
        3) die "could not read the internal API token" ;;
        4) echo "  NOTE: genesis-server predates its in-flight report (HTTP 404), so only the Claude processes below it are checked." ;;
        5) { echo "  NOTE: genesis-server predates its in-flight report (HTTP 404), so only the Claude processes below it are checked."
             echo "ERROR: genesis-server is running Claude Code sessions it launched, and a restart ends them:"
             echo "    process 123@456, running 1m"; } >&2
           exit 1 ;;
    esac
}
"""


class Run:
    def __init__(self, tmp: Path, seq=(), rows="", env=None, tail="echo PROCEEDED"):
        self.tmp = tmp
        tmp.mkdir(parents=True, exist_ok=True)
        self.calls = tmp / "calls"
        self.calls.touch()
        seq_file = tmp / "seq"
        seq_file.write_text("".join(f"{c}\n" for c in seq))
        rows_file = tmp / "rows"
        if rows is not None:
            rows_file.write_text(rows)
        script = tmp / "run.sh"
        script.write_text(
            _STUBS
            + 'POST_MERGE="${POST_MERGE:-true}"\nGENESIS_ROOT="$PWD"\nROLLBACK_TAG=t\n'
            + '_ROLLBACK_TAG_CREATED="${TAG_CREATED:-false}"\n'
            + 'NO_SESSION_WAIT="${NO_SESSION_WAIT:-false}"\n'
            + _block()
            + tail
            + "\n"
        )
        self.env = {
            **os.environ,
            "CALLS": str(self.calls),
            "SEQ": str(seq_file),
            "ROWS": str(rows_file),
            "GENESIS_UPDATE_SESSION_WAIT_S": "2",
            "GENESIS_UPDATE_SESSION_POLL_S": "1",
            **(env or {}),
        }
        self.env.pop("GENESIS_UPDATE_TIER", None)
        if env and "GENESIS_UPDATE_TIER" in env:
            self.env["GENESIS_UPDATE_TIER"] = env["GENESIS_UPDATE_TIER"]
        self.script = script

    def go(self, timeout=30):
        return subprocess.run(
            ["bash", str(self.script)],
            cwd=self.tmp,
            env=self.env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def lines(self):
        return self.calls.read_text().splitlines()

    def polls(self):
        return [ln for ln in self.lines() if ln.startswith("poll ")]


def test_nothing_running_proceeds_at_once(tmp_path):
    run = Run(tmp_path, seq=[0])
    r = run.go()
    assert r.returncode == 0, r.stderr
    assert "PROCEEDED" in r.stdout and "Waiting" not in r.stdout
    assert len(run.polls()) == 1


def test_waits_while_sessions_run_then_proceeds_when_they_finish(tmp_path):
    run = Run(tmp_path, seq=[1, 1, 0])
    r = run.go()
    assert r.returncode == 0, r.stderr
    assert len(run.polls()) == 3
    # The listing is printed once while it does not change, not on every poll.
    assert r.stdout.count("process 123@456") == 1
    assert "finished after 2s" in r.stdout and "PROCEEDED" in r.stdout


def test_stops_waiting_at_the_bound_and_says_so(tmp_path):
    run = Run(tmp_path, seq=[1] * 10)
    r = run.go()
    assert r.returncode == 0, r.stderr
    assert "stopping genesis-server anyway" in r.stdout and "PROCEEDED" in r.stdout
    assert len(run.polls()) == 3  # 0 s, 1 s, 2 s: the 2 s bound is reached on the third


def test_a_server_that_cannot_be_asked_falls_back_to_its_process_tree(tmp_path):
    # Server unreachable, but a Claude process below it (not this update) is alive:
    # that counts as busy, so the update waits for it instead of proceeding.
    rows = "777\t60\t-\t-\t999\n"
    run = Run(tmp_path, seq=[3, 3, 3, 3], rows=rows)
    r = run.go()
    assert r.returncode == 0, r.stderr
    assert "could not be asked" in r.stdout and "stopping genesis-server anyway" in r.stdout


def test_neither_server_nor_process_tree_readable_proceeds_and_says_so(tmp_path):
    run = Run(tmp_path, seq=[3], rows=None)  # no rows file: the scan fails
    r = run.go()
    assert r.returncode == 0, r.stderr
    assert "not waiting" in r.stdout and "could not ask" in r.stdout and "PROCEEDED" in r.stdout


def test_no_wait_skips_the_wait(tmp_path):
    run = Run(tmp_path, seq=[1, 1, 1], env={"NO_SESSION_WAIT": "true"})
    r = run.go()
    assert r.returncode == 0, r.stderr
    assert "--no-wait" in r.stdout and run.polls() == []


def test_server_down_waits_for_nothing(tmp_path):
    run = Run(tmp_path, seq=[1], env={"SERVER_ACTIVE": "0"})
    r = run.go()
    assert r.returncode == 0 and run.polls() == [] and "PROCEEDED" in r.stdout


def test_refuses_when_run_inside_a_session_the_server_launched(tmp_path):
    rows = "555\t30\t-\tself\t888\n"
    run = Run(tmp_path, seq=[0], rows=rows)
    r = run.go()
    # Its own exit code, before the wait and with nothing to undo: the refusal
    # runs right after the lock, ahead of the backup, the tag and the fetch.
    assert r.returncode == 6
    assert "REFUSED" in r.stdout and "PROCEEDED" not in r.stdout
    assert run.polls() == [] and "clear-state" not in run.lines()


def test_supervised_update_is_not_waited_for_and_not_refused(tmp_path):
    # The dashboard's supervised tier (GENESIS_UPDATE_TIER=1) is a server
    # descendant by design: it is excused from the wait by name.
    rows = "555\t30\t-\tself\t888\n"
    run = Run(tmp_path, seq=[0], rows=rows, env={"GENESIS_UPDATE_TIER": "1"})
    r = run.go()
    assert r.returncode == 0, r.stderr
    assert run.polls() == ["poll ALLOW=555@888"]


@pytest.mark.parametrize("created", [True, False], ids=["tag-made-here", "tag-reused"])
def test_an_interrupt_during_the_wait_changes_nothing(tmp_path, created):
    run = Run(
        tmp_path,
        seq=[1] * 50,
        env={"GENESIS_UPDATE_SESSION_WAIT_S": "60", "TAG_CREATED": "true" if created else "false"},
    )
    proc = subprocess.Popen(
        ["bash", str(run.script)],
        cwd=tmp_path,
        env=run.env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.time() + 10
    while time.time() < deadline and not run.polls():
        time.sleep(0.1)
    assert run.polls(), "the wait never started"
    proc.send_signal(signal.SIGTERM)
    out, _ = proc.communicate(timeout=10)
    assert proc.returncode == 1
    assert "nothing was stopped or changed" in out and "PROCEEDED" not in out
    assert "clear-state" in run.lines()
    # Only a rollback tag this run made is removed; --post-merge's reused one stays.
    assert ("git -C" in "".join(run.lines()) and "tag -d t" in "".join(run.lines())) == created


def test_the_stop_announces_what_it_ends_and_alerts_once(tmp_path):
    listing = "    process 123@456, running 3m\n    process 555@888, running 1m  <- the session running this command"
    run = Run(
        tmp_path,
        seq=[0, 0],
        env={"LISTING": listing},
        tail="_announce_ended_sessions\necho PROCEEDED",
    )
    r = run.go()
    assert r.returncode == 0, r.stderr
    assert "This restart ends 1 session(s)" in r.stdout
    alerts = [ln for ln in run.lines() if ln.startswith("alert|")]
    assert len(alerts) == 1 and "ended 1 server session(s)" in alerts[0]
    assert "555@888" not in alerts[0]  # this update's own session is not reported as ended


def test_nothing_to_announce_sends_no_alert(tmp_path):
    run = Run(tmp_path, seq=[0, 0], tail="_announce_ended_sessions\necho PROCEEDED")
    r = run.go()
    assert r.returncode == 0, r.stderr
    assert not [ln for ln in run.lines() if ln.startswith("alert|")]


def test_the_bound_is_wall_clock_however_slow_each_poll_is(tmp_path):
    # Each poll takes 1.5 s (the library's curl may take up to 15 s): a bound
    # counted in sleeps alone would poll a third time; the wall clock stops at 2.
    run = Run(tmp_path, seq=[1] * 10, env={"SLOW_POLL": "1.5"})
    t0 = time.monotonic()
    r = run.go()
    assert r.returncode == 0, r.stderr
    assert "stopping genesis-server anyway" in r.stdout
    assert len(run.polls()) == 2
    assert time.monotonic() - t0 < 6


def test_a_listing_whose_ages_tick_is_printed_once(tmp_path):
    # The stub's "running Nm" grows with every poll; only a change in WHICH
    # sessions run prints the listing again.
    run = Run(tmp_path, seq=[1, 1, 1, 0], env={"GENESIS_UPDATE_SESSION_WAIT_S": "10"})
    r = run.go()
    assert r.returncode == 0, r.stderr
    assert r.stdout.count("Waiting up to") == 1
    assert "running 1m" in r.stdout and "running 3m" not in r.stdout


# ── the real library, not a stub ─────────────────────────────────────────────

_REAL_PREAMBLE = r"""
set -Eeuo pipefail
_positive_int() { [[ "$1" =~ ^[0-9]+$ ]] && [ "$((10#$1))" -gt 0 ]; }
_PORT_PROBE_PY='import sys; sys.exit(0)'
_clear_deploy_state() { echo clear-state >> "$CALLS"; }
queue_alert() { echo "alert|$3|$4|$5" >> "$CALLS"; }
alert_stable_key() { printf '%s:key\n' "$1"; }
systemctl() {
    case "$*" in
        *is-active*) return 0 ;;
        *MainPID*) echo 4242 ;;
        *) return 0 ;;
    esac
}
curl() {  # the server's /api/genesis/inflight: one scripted answer per call
    cat > /dev/null
    local n
    n="$(grep -c '^curl' "$CALLS" || true)"
    echo curl >> "$CALLS"
    cat "$RESP_DIR/$n.json" 2>/dev/null || cat "$RESP_DIR/last.json"
    printf '\n200'
}
"""


def test_the_real_session_check_is_what_the_wait_reads(tmp_path):
    """lib/server_session_refusal.sh itself, with only systemctl, the port probe
    and curl stubbed: a dispatched session the server reports keeps the update
    waiting, listed as the library prints it, until the report is empty."""
    lib = UPDATE_SH.parent / "lib" / "server_session_refusal.sh"
    home = tmp_path / "home"
    home.mkdir()
    (home / "internal_api_token").write_text("tok\n")
    proc = tmp_path / "proc"
    (proc / "4242").mkdir(parents=True)
    (proc / "4242" / "environ").write_bytes(f"GENESIS_HOME={home}\0HOME={home}\0".encode())
    resp = tmp_path / "resp"
    resp.mkdir()
    busy = (
        '{"items": [{"id": "ds-abc123", "kind": "direct_session", '
        f'"label": "Peer research", "started_at": {time.time() - 180}}}]}}'
    )
    (resp / "0.json").write_text(busy)
    (resp / "1.json").write_text(busy)
    (resp / "last.json").write_text('{"items": []}')
    calls = tmp_path / "calls"
    calls.touch()
    script = tmp_path / "run.sh"
    script.write_text(
        _REAL_PREAMBLE
        + f". {lib}\n"
        + 'POST_MERGE=false\nGENESIS_ROOT="$PWD"\nROLLBACK_TAG=t\n_ROLLBACK_TAG_CREATED=false\n'
        + "NO_SESSION_WAIT=false\n"
        + _block()
        + "echo PROCEEDED\n"
    )
    env = {
        **os.environ,
        "CALLS": str(calls),
        "RESP_DIR": str(resp),
        "GENESIS_DEPLOY_PROC_ROOT": str(proc),
        "GENESIS_UPDATE_SESSION_WAIT_S": "20",
        "GENESIS_UPDATE_SESSION_POLL_S": "1",
    }
    env.pop("GENESIS_UPDATE_TIER", None)
    r = subprocess.run(
        ["bash", str(script)], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Waiting up to 20s" in r.stdout
    assert "direct_session ds-abc123  Peer research, running 3m" in r.stdout
    assert "finished after" in r.stdout and "PROCEEDED" in r.stdout
    assert calls.read_text().count("curl") == 3


def test_a_bound_with_a_leading_zero_is_read_in_base_ten(tmp_path):
    # "08" is not octal (an error under set -e) and "02" is 2 s, not a crash.
    for value in ("08", "02"):
        run = Run(tmp_path / value, seq=[1] * 20, env={"GENESIS_UPDATE_SESSION_WAIT_S": value})
        r = run.go()
        assert r.returncode == 0, (value, r.stderr)
        assert f"Waiting up to {int(value)}s" in r.stdout, value


@pytest.mark.parametrize(
    ("seq", "waits"), [([4], False), ([5, 5, 4], True)], ids=["nothing-running", "while-waiting"]
)
def test_an_old_servers_404_note_is_logged_once(tmp_path, seq, waits):
    # A server too old for its in-flight report: the log records, once, that
    # only the process tree was checked, whether or not the update waits.
    run = Run(tmp_path, seq=seq, env={"GENESIS_UPDATE_SESSION_WAIT_S": "10"})
    r = run.go()
    assert r.returncode == 0, r.stderr
    assert r.stdout.count("predates its in-flight report (HTTP 404)") == 1
    assert ("Waiting up to" in r.stdout) == waits
    assert "PROCEEDED" in r.stdout


def test_an_unaskable_server_with_nothing_below_it_proceeds_and_says_so(tmp_path):
    # The process tree is readable and empty: nothing to wait for, but the log
    # must still record that the server's own report could not be read.
    run = Run(tmp_path, seq=[3], rows="")
    r = run.go()
    assert r.returncode == 0, r.stderr
    assert "could not be asked, and no Claude process it launched is running" in r.stdout
    assert "could not ask: could not read the internal API token" in r.stdout
    assert "PROCEEDED" in r.stdout and "Waiting" not in r.stdout
