"""The Guardian on a `live` checkout: which candidate a code revert drops (#2978).

HOST-SIDE, and gated by ``recovery.live_engine`` (off by default: then nothing
here runs). On `live` a code revert never runs (it would commit onto the branch
the deploy engine rebuilds); REVERT_CODE there means dropping the newest
candidate with the engine's own guarded drop. This module reads the engine's
view from the container, picks that candidate, reads which commit
genesis-server booted from, and turns a diagnosis into what the owner approves
at Gate 2. recovery.py runs the approved drop as ONE engine call.

Everything read from the container is untrusted: the view is size-capped,
validated, and every string from it that reaches a message is cleaned and cut,
except the names Gate 2 approves, which must match _BRANCH_RE and are shown
in full.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import shlex
from dataclasses import replace
from html import escape

from genesis.guardian._subprocess import run_subprocess as _run_subprocess
from genesis.guardian.alert.base import Alert, AlertSeverity
from genesis.guardian.alert.telegram import _utf16_units
from genesis.guardian.diagnosis import DiagnosisResult, RecoveryAction
from genesis.util.proc_kill import reap_bounded

logger = logging.getLogger(__name__)

#: The engine's own view: what the manifest lists, what `live` holds, the
#: checkout it would move and every reason drop would refuse now. Lockless.
#: Capped in the container: the host buffers the whole output.
_VIEW_CAP = 1 << 20
_LIST_CMD = (
    "set -o pipefail; cd ~/genesis && scripts/deploy_candidates list --json --move-refusals"
    f" | head -c {_VIEW_CAP}"
)
_LIST_TIMEOUT_S = 60.0
#: The text form, for the diagnosis evidence: one line per candidate, in pin
#: order (newest last), with its added date and pinned head. Bounded by line,
#: keeping the newest end (CodeRabbit c4605811665): each line cut at 600 bytes,
#: then the last 40 lines, so a cut never removes the drop target and never
#: leaves a partial first line that could read as a row.
_EVIDENCE_ROWS = 20
_TEXT_CMD = (
    "set -o pipefail; cd ~/genesis && scripts/deploy_candidates list 2>/dev/null"
    " | cut -b 1-600 | tail -n 40"
)
#: Which commit genesis-server booted from, read the way deploy_code_only.sh
#: status reads it (scripts/lib/deploy_status.sh _read_serving): the unit's
#: ActiveEnterTimestamp against the checkout's HEAD reflog, through
#: scripts/lib/serving_commit.py, which a candidate may not change (admission).
#: Prints the unit's state, `live`'s tip and boot=<commit | unknown: why>.
_BOOT_PROBE = (
    "cd ~/genesis || exit 1; g='git --no-optional-locks'; "
    "systemctl --user show genesis-server -p ActiveState -p SubState -p InvocationID"
    " -p Result || exit 1; "
    'echo "live=$($g rev-parse -q --verify refs/heads/live)"; '
    "d=$(systemctl --user show genesis-server -p WorkingDirectory --value); "
    'if [ -z "$d" ] || [ "$(realpath -m "$d")" != "$(realpath -m .)" ]; then '
    'echo "boot=unknown: genesis-server runs in ${d:-an unreadable directory}"; exit 0; fi; '
    "b=$(systemctl --user show genesis-server -p ActiveEnterTimestamp --timestamp=unix --value); "
    "c=$($g config --type=expiry-date gc.reflogExpireUnreachable); r=$?; "
    'if [ "$r" = 1 ]; then c=$(( $(date +%s) - 2592000 )); elif [ "$r" != 0 ]; then c=; fi; '
    'echo "boot=$(python3 -I -S scripts/lib/serving_commit.py '
    '"$($g rev-parse --absolute-git-dir)/logs/HEAD" "${b#@}" "$($g rev-parse HEAD)" "$c")"; '
    'echo "after=$(systemctl --user show genesis-server -p InvocationID --value)"'
)
#: A branch name goes to the shell through shlex.quote; this only refuses what
#: git's own rules never let the engine list (control characters, spaces) and a
#: leading dash, which a command would read as an option.
_BRANCH_RE = re.compile(r"[^\x00-\x20\x7f-][^\x00-\x20\x7f]{0,249}")
_OID_RE = re.compile(r"[0-9a-f]{40}")
_SHOWN_CAP = 200
#: A name in Gate 2's identity section is never cut: _BRANCH_RE's maximum.
_NAME_CAP = 250
#: Gate 2's identity section, in UTF-16 units; the diagnosis gets what
#: remains of Telegram's 4,096. Over it, no drop is proposed.
_IDENTITY_CAP = 3000

#: DiagnosisResult.escalation: a drop saved the manifest and did not move `live`.
HALF_DONE_DROP = "half_done_drop"

# ── update.lock (B2, #4841 rework) ────────────────────────────────────────────

#: Every update.lock a deploy on this checkout can take. Each deploy script
#: takes `${GENESIS_HOME:-$HOME/.genesis}/locks/update.lock` from its OWN
#: environment (update.sh, deploy_code_only.sh, deploy_marker.sh; no shared
#: resolver), so this program, run in the container as `python3 -I -S -c`
#: (nothing is read from the checkout), reads every source: the login shell,
#: genesis-server's Environment= and the GENESIS_HOME line of each of its
#: EnvironmentFile= files (plain key=value, never evaluated). One rule for
#: every read: verified absence (ENOENT) is skipped, any other failure, or a
#: value it cannot parse safely (a quote, a space, a non-absolute path), exits
#: 74, unreadable. A user manager that does not answer, or a unit systemd does
#: not report loaded, is best effort (owner rulings 14abd7df, b5dff1b1): the
#: default and login-shell homes only, marked `unchecked=1` for the wait text.
#: An fd scan backs the resolver: every */locks/update.lock an open fd in
#: /proc/[0-9]*/fd points at is flock-tested too, whatever path it is at
#: (best effort: unreadable entries skipped, at most 20000 fds or 2 s).
#: /proc/locks and lslocks do NOT do this job: a deploy takes the lock with a
#: `flock FD` helper that exits, and the kernel hides a lock whose owner pid
#: is gone (MEASURED on a real deploy); the shell's open fd still shows it.
#: GENESIS_LOCK_SCAN_UNDER (unset in production) limits the scan to a path
#: prefix (and GENESIS_LOCK_SCAN_MAX its bound), so tests never see a real
#: deploy's lock; a scan cut short prints `partial=1`, said like an unread
#: unit. One file named twice (a trailing slash, a symlinked home) is locked
#: once, by (st_dev, st_ino). Time budget inside the 30 s exec it shares with
#: the queued restart: one `systemctl show` (3 s) plus the scan (2 s), so the
#: restart keeps more than 20 s. Exit 0
#: free (then the arguments, if any, run holding every lock it found: never
#: inherited by what they start), 75 held (its inode and the deploy marker's
#: pid printed), 74 unreadable. GENESIS_LOCK_HOLD=1 (hold() and the armed
#: cleanup, never the bare queued restart or the probe) makes an absent locks/
#: dir in an existing home and takes its lock; a run that finds no Genesis home
#: at all reads free, as the probe does. Residual: a deploy whose GENESIS_HOME
#: comes from none of these sources, with its lock not yet taken, is not seen.
_RESOLVER = r"""
import fcntl, os, re, subprocess, sys, time
failed = []
def absent(path):
    try:
        os.stat(path)
    except FileNotFoundError:
        return True
    except OSError as e:
        failed.append(f"{path}: {e.strerror}")
        return None
    return False
def clean(v, where):
    v = v.strip()
    if len(v) > 1 and v[0] == v[-1] and v[0] in "\"'":
        v = v[1:-1]
    if not v.startswith("/") or re.search(r"[\s\"'\\$`]", v):
        failed.append("cannot parse GENESIS_HOME in " + where)
        return None
    return v
home = os.environ["HOME"]
login = os.environ.get("GENESIS_HOME")
homes = [clean(login, "the login shell") if login else home + "/.genesis", home + "/.genesis"]
props = {}
try:
    r = subprocess.run(["systemctl", "--user", "show", "genesis-server", "-p", "LoadState",
                        "-p", "Environment", "-p", "EnvironmentFiles"],
                       capture_output=True, text=True, timeout=3)
    if r.returncode == 0:
        for ln in r.stdout.splitlines():
            k, _, v = ln.partition("=")
            props.setdefault(k, []).append(v.strip())
except (OSError, subprocess.SubprocessError):
    pass
if props.get("LoadState") != ["loaded"]:
    print("unchecked=1")
    props = {}
hits = [t for t in " ".join(props.get("Environment", [])).split()
        if t.lstrip("\"'").startswith("GENESIS_HOME=")]
if hits and not hits[-1].startswith("GENESIS_HOME="):
    failed.append("cannot parse GENESIS_HOME in the unit Environment")
elif hits:
    homes.append(clean(hits[-1][13:], "the unit Environment"))
files = " ".join(props.get("EnvironmentFiles", []))
if not re.fullmatch(r"(?:\S+ \(ignore_errors=(?:yes|no)\)\s*)*", files):
    failed.append("cannot parse the unit EnvironmentFiles")
    files = ""
for path in re.findall(r"(\S+) \(ignore_errors=(?:yes|no)\)", files):
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    except FileNotFoundError:
        continue
    except (OSError, ValueError) as e:
        failed.append(f"{path}: {e}")
        continue
    vals = []
    for ln in text.splitlines():
        k, sep, v = ln.strip().partition("=")
        k = k.strip()
        if k.startswith("export "):
            k = k[7:].strip()
        if sep and k == "GENESIS_HOME":
            vals.append(v)
    if vals:
        homes.append(clean(vals[-1], path))
def scanned():
    under = os.environ.get("GENESIS_LOCK_SCAN_UNDER", "/")
    most = int(os.environ.get("GENESIS_LOCK_SCAN_MAX", "20000"))
    out, n, end = [], 0, time.monotonic() + 2
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            fds = os.listdir(f"/proc/{pid}/fd")
        except OSError:
            continue
        for fd in fds:
            n += 1
            if n > most or time.monotonic() > end:
                print("partial=1")
                return out
            try:
                t = os.readlink(f"/proc/{pid}/fd/{fd}")
            except OSError:
                continue
            if t.startswith(under) and t.endswith("/locks/update.lock"):
                out.append(t[: -len("/locks/update.lock")])
    return out
homes += scanned()
def held(path):
    try:
        print(f"inode={os.stat(path).st_ino}")
        with open(path.rsplit("/locks/", 1)[0] + "/update_in_progress.pid", "rb") as fh:
            print("pid=" + fh.read(64).decode(errors="replace").strip())
    except OSError:
        pass
    sys.exit(75)
hold = os.environ.pop("GENESIS_LOCK_HOLD", "") == "1"
fds, seen = [], set()
for g in dict.fromkeys(h for h in homes if h):
    gone = absent(g + "/locks")
    if gone and hold and absent(g) is False:
        try:
            os.mkdir(g + "/locks", 0o755)
        except FileExistsError:
            pass
        except OSError as e:
            failed.append(f"{g}/locks: {e.strerror}")
            continue
    elif gone is not False:
        continue
    path = g + "/locks/update.lock"
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CREAT, 0o644)
    except OSError as e:
        failed.append(f"{path}: {e.strerror}")
        continue
    st = os.fstat(fd)
    if (st.st_dev, st.st_ino) in seen:  # one file named twice: locked already
        os.close(fd)
        continue
    seen.add((st.st_dev, st.st_ino))
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        held(path)
    except OSError as e:
        failed.append(f"{path}: {e.strerror}")
        os.close(fd)
        continue
    fds.append(fd)
if failed:
    print("unreadable=" + "; ".join(failed).replace("\n", " "))
    sys.exit(74)
sys.exit(subprocess.run(sys.argv[1:]).returncode if sys.argv[1:] else 0)
"""


def under_lock(cmd: str, *, hold: bool = False) -> str:
    """``cmd`` (shell words) run holding every update.lock _RESOLVER finds;
    exit 75 when one is held, 74 when a lookup failed: never without its lock.
    ``hold``: a Genesis home with no locks/ dir gets one and its lock is
    taken, so a deploy cannot create it after the scan; no home at all
    reads free, as the probe does."""
    run = f"exec python3 -I -S -c {shlex.quote(_RESOLVER)} {cmd}"
    return "GENESIS_LOCK_HOLD=1 " + run if hold else run


#: The lock probe: exit 0 free, 75 held, anything else (74: a failed lookup;
#: -1: no answer) unreadable.
_LOCK_PROBE = under_lock("")
_LOCK_HELD = 75
#: What the probe says when genesis-server's unit could not be read.
_UNCHECKED = (
    "the relocated update.lock path could not be checked (genesis-server's unit "
    "could not be read); the default and login-shell paths were"
)
_PARTIAL = (
    "some update.lock paths could not be checked (the open-file scan that "
    "finds them was cut short)"
)
FREE, HELD, UNREADABLE = "free", "held", "unreadable"
#: Re-alert this often while waiting: the deploy scripts' own lock-wait ceiling
#: (GENESIS_DEPLOY_LOCK_WAIT, 7200 s), past which the holder is likely hung.
WAIT_REALERT_S = 7200
WAITING_ON_LOCK = "update_lock_held"
WAITING_ON_UNREADABLE_LOCK = "update_lock_unreadable"
WAITS = (WAITING_ON_LOCK, WAITING_ON_UNREADABLE_LOCK)
_HINT_TIMEOUT_S = 2.0


def shown(value: object, cap: int = _SHOWN_CAP) -> str:
    """A container string fit for a message: control characters and line
    breaks collapsed to spaces, cut at ``cap`` with a marker."""
    text = " ".join(re.sub(r"[\x00-\x1f\x7f\u0085  ]", " ", str(value)).split())
    return text if len(text) <= cap else text[:cap] + " (cut)"


async def _in_container(container: str, cmd: str, timeout: float = 30.0) -> tuple[int, list[str]]:
    rc, stdout, _ = await _run_subprocess(
        "incus",
        "exec",
        container,
        "--",
        "su",
        "-",
        "ubuntu",
        "-c",
        cmd,
        timeout=timeout,
    )
    # On "\n" only: splitlines() also breaks on U+2028 and the like, which would
    # cut a container line in two. A login shell may print lines first.
    return rc, [ln for ln in stdout.strip().split("\n")]


def _valid_view(data: object) -> bool:
    """The keys this module reads, with the types the engine writes."""
    if not isinstance(data, dict) or data.get("version") != 1:
        return False
    listed, live = data.get("listed"), data.get("live")
    refusals, checkout = data.get("move_refusals"), data.get("checkout")
    if not isinstance(listed, list) or not isinstance(live, dict):
        return False
    # An unread manifest lists nothing: held candidates would read as dropped.
    manifest = data.get("manifest")
    if not isinstance(manifest, dict) or manifest.get("state") not in ("ok", "absent"):
        return False
    if not all(
        isinstance(r, dict) and isinstance(r.get("branch"), str) and isinstance(r.get("head"), str)
        for r in listed
    ):
        return False
    holds = live.get("holds")
    if holds is not None and not (
        isinstance(holds, list)
        and all(
            isinstance(h, dict)
            and isinstance(h.get("branch"), str)
            and isinstance(h.get("head"), str)
            for h in holds
        )
    ):
        return False
    if live.get("tip") is not None and not isinstance(live.get("tip"), str):
        return False
    if not isinstance(refusals, list) or not all(isinstance(r, str) for r in refusals):
        return False
    return checkout is None or isinstance(checkout, dict)


async def live_candidates(container: str) -> dict | None:
    """The engine's `list --json --move-refusals` from the container, or None
    when it cannot be read or does not have the shape this module reads."""
    rc, lines = await _in_container(container, _LIST_CMD, timeout=_LIST_TIMEOUT_S)
    lines = [ln for ln in lines if ln.strip()]
    if rc != 0 or not lines:
        return None
    try:
        data = json.loads(lines[-1])  # the last line: a login shell may print first
    except (ValueError, RecursionError):  # RecursionError: deeply nested input
        return None
    return data if _valid_view(data) else None


def drop_target(data: dict) -> tuple[tuple[str, str, str, str] | None, str]:
    """(branch, head the manifest pins, head `live` holds for it, `live` tip) of
    the newest candidate a drop would take out, or (None, why not). The newest
    is the last one `live` holds that the manifest still lists: holds come in
    manifest order, which is pin order (a re-pin goes last). The pinned head is
    what the engine's --expect-candidate checks."""
    refusals = data["move_refusals"]
    if refusals:
        return None, f"a drop would refuse: {shown(refusals[0])}"
    live = data["live"]
    tip, holds = live.get("tip"), live.get("holds")
    if tip is None or holds is None:
        return (
            None,
            f"what `live` holds could not be read ({shown(live.get('reason') or 'no `live`')})",
        )
    if not settled(data):
        return None, "the checkout is not on `live` at its tip"
    pins = {r["branch"]: r["head"] for r in data["listed"]}
    unlisted = [h["branch"] for h in holds if h["branch"] not in pins]
    if unlisted:
        return None, half_done_reason(unlisted)
    held = [h for h in holds if h["branch"] in pins]
    if not held:
        return None, "`live` holds no candidate"
    branch, head = held[-1]["branch"], held[-1]["head"]
    pinned = pins[branch]
    if not (
        _BRANCH_RE.fullmatch(branch) and all(_OID_RE.fullmatch(c) for c in (pinned, head, tip))
    ):
        return None, "the engine named a branch or commit this Guardian does not accept"
    return (branch, pinned, head, tip), ""


def settled(data: dict) -> bool:
    """Whether the checkout is on `live` at its tip: no move is half-way."""
    checkout = data.get("checkout") or {}
    tip = data["live"].get("tip")
    on_live = checkout.get("branch_ref") == "refs/heads/live"
    return tip is not None and on_live and checkout.get("head") == tip


def half_done_reason(unlisted: list[str]) -> str:
    return (
        f"`live` still runs {shown(', '.join(unlisted))}, which the manifest no longer lists (a "
        "drop that saved the manifest but did not move the checkout); "
        "`scripts/deploy_candidates rebuild` finishes it"
    )


def half_done(data: dict | None) -> str:
    """Why `live` is half-done, or "": a drop saved the manifest and could not
    move, so `live` holds a branch the manifest no longer lists. Finishing it
    is a rebuild, never the next drop."""
    if data is None or data["live"].get("holds") is None:
        return ""
    listed = {r["branch"] for r in data["listed"]}
    unlisted = [h["branch"] for h in data["live"]["holds"] if h["branch"] not in listed]
    return half_done_reason(unlisted) if unlisted else ""


def gone(data: dict, branch: str) -> bool:
    """Whether ``branch`` is out of the manifest and out of `live`."""
    holds = data["live"].get("holds")
    return (
        holds is not None
        and all(r["branch"] != branch for r in data["listed"])
        and all(h["branch"] != branch for h in holds)
    )


async def server_boot(container: str) -> dict[str, str] | None:
    """genesis-server's ActiveState, SubState, InvocationID and Result, `live`'s
    tip (``live``) and the commit it booted from (``boot``: a commit, or
    ``unknown: <why>``), or None when the unit cannot be read."""
    rc, lines = await _in_container(container, _BOOT_PROBE)
    if rc != 0:
        return None
    vals = dict(ln.split("=", 1) for ln in lines if "=" in ln)
    if "ActiveState" not in vals:
        return None
    after = vals.pop("after", None)
    if _OID_RE.fullmatch(vals.get("boot", "")) and after != vals.get("InvocationID"):
        # A restart between the reads would pair one run's state with the
        # next run's boot commit.
        vals["boot"] = "unknown: genesis-server restarted during the probe"
    return vals


def booted_from(unit: dict[str, str] | None) -> str:
    """The commit a RUNNING genesis-server booted from, or "" when it is not
    running or that cannot be said."""
    boot = (unit or {}).get("boot", "")
    return boot if unit and unit.get("ActiveState") == "active" and _OID_RE.fullmatch(boot) else ""


async def candidates_evidence(container: str) -> str:
    """The manifest's candidates as the engine lists them (pin order, added
    date, pinned head), for the diagnosis; "" when there are none or the list
    cannot be read. Every line is untrusted and cleaned."""
    rc, lines = await _in_container(container, _TEXT_CMD, timeout=_LIST_TIMEOUT_S)
    if rc != 0:
        return ""
    rows = [shown(ln, 300) for ln in lines if re.match(r"\s*\d+\. ", ln)][-_EVIDENCE_ROWS:]
    if not rows:
        return ""
    first = int(re.match(r"\s*(\d+)\. ", rows[0]).group(1))
    if first > 1:
        rows.insert(0, f"({first - 1} older candidate(s) not shown; pin order, newest last)")
    return "\n".join(rows)


def attempt_line(attempt: dict | None) -> str:
    """The Guardian's last drop this episode, for the diagnosis; "" for none."""
    if not attempt:
        return ""
    return (
        f"The Guardian's last drop this episode: {shown(attempt['branch'])} (pinned at "
        f"{attempt['pinned_head'][:12]}), attempted at {shown(attempt['at'], 40)}, when `live` "
        f"was at {attempt['tip'][:12]}"
    )


async def lock_state(container: str) -> tuple[str, str, str]:
    """(FREE | HELD | UNREADABLE, who holds it, update.lock's inode), read
    fresh in ONE exec: the holder is the one at the path the probe resolved.
    ``who`` also says when genesis-server's unit could not be read."""
    rc, lines = await _in_container(container, _LOCK_PROBE)
    vals = dict(ln.split("=", 1) for ln in lines if "=" in ln)
    note = "; ".join(
        text for key, text in (("unchecked", _UNCHECKED), ("partial", _PARTIAL))
        if vals.get(key) == "1"
    )
    if rc != _LOCK_HELD:
        if rc == 0 and note:
            logger.warning("update.lock read free, best effort: %s", note)
        elif rc != 0:
            logger.warning("update.lock unreadable: %s", shown(vals.get("unreadable", rc)))
        return (FREE if rc == 0 else UNREADABLE), note, ""
    pid, inode = vals.get("pid", "").strip(), vals.get("inode", "").strip()
    who = f"the deploy marker names pid {pid}" if pid.isascii() and pid.isdigit() else ""
    who = "; ".join(t for t in (who, note) if t)
    return HELD, who, (inode if inode.isascii() and inode.isdigit() else "")


async def container_status(container: str) -> str:
    """What incus reports (lower case: "stopped", "frozen", "running"), or ""
    when `incus info` fails or times out. Read fresh, never cached: only
    "stopped" means nothing in the container can hold update.lock."""
    rc, stdout, _ = await _run_subprocess("incus", "info", container, timeout=30.0)
    found = re.search(r"(?mi)^status:\s*(\w+)\s*$", stdout) if rc == 0 else None
    return found.group(1).lower() if found else ""


async def lock_blocks(config, *, owner_approved_unreadable: bool = False) -> tuple[str, str]:
    """(WAITING_ON_LOCK | WAITING_ON_UNREADABLE_LOCK, why) when no recovery may
    run now, else ("", ""): update.lock held on `live`, or unreadable there
    while incus does not report the container stopped (unless the owner
    approved the frozen gate). Only with recovery.live_engine on; the branch
    is read only when the lock blocks."""
    if not config.recovery.live_engine:
        return "", ""
    from genesis.guardian.recovery import container_on_live

    container = config.container_name
    state, who, _inode = await lock_state(container)
    if state == FREE or (
        state == UNREADABLE
        and (owner_approved_unreadable or await container_status(container) == "stopped")
    ):
        return "", ""
    if not await container_on_live(container):
        return "", ""
    return _blocking(state, who)


def _blocking(state: str, who: str) -> tuple[str, str]:
    """lock_blocks' verdict for a HELD or UNREADABLE lock that blocks."""
    if state == HELD:
        return WAITING_ON_LOCK, "update.lock is held" + (f" ({who})" if who else "") + (
            ": a deploy, rebuild, drop or validation hold is running"
        )
    return WAITING_ON_UNREADABLE_LOCK, (
        "update.lock cannot be read and incus does not report the container stopped: "
        "a deploy, rebuild, drop or validation hold may be running" + (f" ({who})" if who else "")
    )


# ── update.lock held across an action (#5058) ─────────────────────────────────

#: The holder, run by _RESOLVER holding every update.lock it found: it says so,
#: then waits on its stdin, which the host closes to release it (MEASURED: an
#: `incus exec` client streams this line live, and closing its stdin gives the
#: container command EOF), for at most max_s (the host side may die first).
_HANDSHAKE = "GENESIS_HOLD"
_HOLDER = "sh -c 'echo " + _HANDSHAKE + "; exec timeout {max_s} head -c 1 >/dev/null'"
_HANDSHAKE_S = 30.0
_RELEASE_S = 10.0
#: The holder's client; tests run it locally, never incus.
_spawn = asyncio.create_subprocess_exec


class Hold:
    """What hold() yields: ``kind``/``why`` as lock_blocks returns them (a
    blocking verdict: nothing may run), and still_held(). ``armed``: hold()
    tried to take the lock, so with no holder of ours (``end`` 0) nothing is
    held; unarmed, nothing was meant to be."""

    def __init__(
        self, kind: str = "", why: str = "", client=None, end: float = 0.0, armed: bool = False,
    ) -> None:
        self.kind, self.why, self._armed = kind, why, armed
        self._client, self._end = client, end

    def still_held(self) -> bool:
        """False once a hold we took ended (its client gone, or past max_s),
        and armed with no holder of ours (a caller then asks the container)."""
        if not self._end:
            return not self._armed
        return self._client.returncode is None and asyncio.get_running_loop().time() < self._end


async def _stop(client, wait_s: float) -> None:
    """Close the client's stdin (the release), wait, then kill and reap it."""
    with contextlib.suppress(OSError, RuntimeError):
        client.stdin.close()
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(client.wait(), wait_s)
    if client.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            client.kill()
        await reap_bounded(client, timeout_s=5.0)


@contextlib.asynccontextmanager
async def hold(config, *, approved: bool, max_s: float):
    """update.lock held by the Guardian for the body, on `live` with
    recovery.live_engine on (otherwise nothing starts: no block). One `incus
    exec` runs the holder under _RESOLVER; its handshake line, within
    _HANDSHAKE_S, means held by us. Exit 75 is a held lock; any other end
    without the handshake is unreadable, which blocks unless ``approved``
    (the owner approved the frozen gate) or incus reports the container
    stopped. Released on exit by closing the client's stdin."""
    from genesis.guardian.recovery import container_on_live

    container = config.container_name
    if not config.recovery.live_engine or not await container_on_live(container):
        yield Hold()
        return
    cmd = under_lock(_HOLDER.format(max_s=max(1, int(max_s))), hold=True)
    try:
        client = await _spawn(
            "incus", "exec", container, "--", "su", "-", "ubuntu", "-c", cmd,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
    except OSError as exc:
        logger.warning("update.lock hold could not start: %s", exc)
        client = None
    try:
        lines, end = [], asyncio.get_running_loop().time() + max_s
        try:
            async with asyncio.timeout(_HANDSHAKE_S):
                while client is not None and (ln := await client.stdout.readline()):
                    lines.append(ln.decode(errors="replace").strip())
                    if lines[-1] == _HANDSHAKE:
                        break
        except TimeoutError:
            pass
        if lines[-1:] == [_HANDSHAKE]:
            yield Hold(client=client, end=end)
            return
        rc = -1
        if client is not None:  # ended, or never answered: reaped either way
            await _stop(client, 2.0)
            rc = client.returncode
        vals = dict(ln.split("=", 1) for ln in lines if "=" in ln)
        if rc == _LOCK_HELD:
            pid = vals.get("pid", "").strip()
            who = f"the deploy marker names pid {pid}" if pid.isascii() and pid.isdigit() else ""
            yield Hold(*_blocking(HELD, who), armed=True)
            return
        logger.warning("update.lock hold unreadable: %s", shown(vals.get("unreadable", rc)))
        if approved or await container_status(container) == "stopped":
            # Owner-approved: acted on without the lock, as before (unarmed);
            # stopped: no holder of ours, so a retry asks the container again.
            yield Hold(client=client, armed=not approved)
        else:
            yield Hold(*_blocking(UNREADABLE, ""), client=client, armed=True)
    finally:
        if client is not None and client.returncode is None:
            if asyncio.current_task().cancelling():
                # stdin first: killing the client alone leaves the container
                # side holding the lock until max_s (MEASURED: incus exec keeps
                # running a command whose client is killed).
                with contextlib.suppress(OSError, RuntimeError):
                    client.stdin.close()
                with contextlib.suppress(ProcessLookupError):
                    client.kill()
                await reap_bounded(client, timeout_s=5.0)
            else:
                await _stop(client, _RELEASE_S)


async def hold_for_lock(config, diagnosis: DiagnosisResult) -> DiagnosisResult:
    """C1/C2: any proposal (ESCALATE included) becomes the ESCALATE that waits
    while lock_blocks says so; unchanged otherwise."""
    kind, why = await lock_blocks(config)
    if not kind:
        return diagnosis
    logger.warning("update.lock blocks on `live`: ESCALATE instead of %s", diagnosis.recommended_action)
    return _escalation(
        diagnosis, kind, f"the checkout is on `live` and {why}, and any recovery now would cut "
        "into it. Nothing was touched; the Guardian diagnoses again once the lock is free",
    )


def wait_alert(why: str, ran: str = "") -> tuple[str, str]:
    """The first alert of a wait on a HELD lock (an unreadable one's is the
    frozen gate): its title and body. ``ran``: the approved step that already
    ran before its restart was held (SF1)."""
    done = (
        f"{ran} ran; only the genesis-server restart is held."
        if ran
        else "Nothing was restarted or dropped."
    )
    return "Genesis down — waiting for a deploy to finish", (
        f"{why}\n{done} The Guardian reads update.lock every tick and diagnoses again once "
        "it is free (or incus reports the container stopped), asking your approval for what "
        "it then proposes. While it waits you hear again every 2 h."
    )


async def send_wait_alert(
    sm, dispatcher, title: str, body: str, *, gate=None, plain="", frozen=False
):
    """The ONE writer of a wait alert: send it, then stamp and save. With
    ``plain`` it is an approval prompt, with buttons, to the Telegram channel ``gate``
    (returning its message id); with no channel, or a failed send, ``plain``
    (asking nothing) goes through send_or_queue instead. ``frozen``: it stands
    for this wait's frozen gate. A gate or stand-in sent or durably queued is
    stamped as the gate (the next in 2 h); one neither sent nor queued is
    stamped as a failed gate attempt, so it retries after
    StateMachine.gate_due's bound, never every tick; any other alert is
    stamped only once delivered."""
    frozen = frozen or bool(plain)
    if plain and gate is not None:
        sent = await gate.send_gate(f"<b>{escape(title)}</b>\n{escape(body)}")
        if sent is not None:
            sm.stamp_alert(gate=True)
            sm.persist()
            return sent
    alert = Alert(severity=AlertSeverity.EMERGENCY, title=title, body=plain or body)
    delivered = await dispatcher.send_or_queue(alert)
    if delivered:
        sm.stamp_alert(gate=frozen)
    elif frozen:
        sm.stamp_gate_attempt()
    else:
        return None
    sm.persist()
    return None


async def host_hint(container: str, inode: str = "") -> str:
    """What the host sees of update.lock's holder (cgroup_ops.lock_holders), as
    alert text; "cannot tell" when the host could not look, never "none seen".
    A hint only: never a rule."""
    from genesis.guardian import cgroup_ops

    try:
        found = await asyncio.wait_for(
            asyncio.to_thread(cgroup_ops.lock_holders, container, inode), _HINT_TIMEOUT_S
        )
    except (OSError, ValueError, TimeoutError):
        return "Seen from the host: cannot tell (it could not read the container's processes)."
    if not found:
        return "Seen from the host: none seen (a hint, not proof)."
    named = "; ".join(f"pid {pid} ({shown(cmd, 120)})" for pid, cmd in found[:3])
    return f"Seen from the host: {named} (a hint, not proof)."


# ── what the owner approves at Gate 2 ────────────────────────────────────────


def _escalation(diagnosis: DiagnosisResult, kind: str, why: str) -> DiagnosisResult:
    return replace(
        diagnosis,
        recommended_action=RecoveryAction.ESCALATE,
        drop_candidate=None,
        escalation=kind,
        likely_cause=diagnosis.likely_cause + " — " + why,
    )


def _leaving(data: dict, branch: str) -> tuple[tuple[str, ...] | None, str]:
    """The other candidates the engine's own plan of this drop takes out of
    `live` (its drop_preview), or (None, why) when they are not known in full:
    no drop is proposed then, never one with a partial list."""
    preview = data.get("drop_preview")
    leaving = preview.get("leaving") if isinstance(preview, dict) else None
    if not (
        isinstance(leaving, list)
        and all(isinstance(b, str) and _BRANCH_RE.fullmatch(b) for b in leaving)
    ):
        return None, f"the engine could not plan which candidates leave `live` with {branch}"
    if preview.get("branch") != branch:
        was = shown(preview.get("branch"), _NAME_CAP)
        return None, f"the engine planned the drop of {was}, not of {branch}"
    return tuple(leaving), ""


def _identity(target: tuple[str, str, str, str], leaving: tuple[str, ...], note: str) -> str:
    """Gate 2's section that is never cut: every name and commit the approval acts on."""
    branch, pinned, head, tip = target
    code = f"its code at {head}" + (f", pinned at {pinned}" if pinned != head else "")
    others = (
        f"Also leaving `live` with it: {', '.join(leaving)}."
        if leaving
        else "No other candidate leaves `live` with it."
    )
    return (
        f"Drops {branch} ({code}) from the deploy manifest and rebuilds `live` without it "
        f"(`live` runs {tip} now), re-syncs the git hooks, then restarts genesis-server. "
        f"{others} `scripts/deploy_candidates add {branch} --owner <who>` puts it back{note}."
    )


def _since(attempt: dict | None, target: tuple[str, str, str, str]) -> str:
    """What the proposal says about the last drop, when there was one."""
    if not attempt:
        return ""
    branch, pinned = target[0], target[1]
    was, at = shown(attempt["branch"], _NAME_CAP), shown(attempt["at"], 40)
    if branch == attempt["branch"] and pinned == attempt["pinned_head"]:
        return f". This re-runs the drop attempted at {at}, whose outcome was not seen"
    if branch == attempt["branch"]:
        return f". {was} was re-pinned at {pinned} since the drop attempted at {at}"
    return f". The drop of {was} attempted at {at}: {was} is no longer the newest candidate"


async def live_revert_proposal(
    container: str,
    diagnosis: DiagnosisResult,
    attempt: dict | None = None,
) -> DiagnosisResult:
    """REVERT_CODE on `live`: the drop of the newest candidate when the engine
    says a drop can run and Gate 2 can name everything it removes; ESCALATE
    after a drop that did not finish; else the container restart. Decided
    BEFORE Gate 2, so the owner approves exactly what runs. ``attempt`` is the
    state's record of the last drop this episode: while the checkout has not
    settled since, nothing is proposed (that drop may still be running), and
    once it finished, a server that has not booted from `live`'s tip gets a
    restart before any further drop."""
    data = await live_candidates(container)
    unfinished = half_done(data)
    if unfinished:
        if attempt:  # between its manifest save and its move, a running drop reads the same
            unfinished += (
                f". The drop of {shown(attempt['branch'])} attempted at "
                f"{shown(attempt['at'], 40)} may still be running: rebuild only once "
                "update.lock is free"
            )
        return _escalation(diagnosis, HALF_DONE_DROP, unfinished)
    note = ""
    if attempt and data is not None:
        was = shown(attempt["branch"], _NAME_CAP)
        if not settled(data):
            return _escalation(
                diagnosis,
                "",
                f"the checkout is not on `live` at its tip since the drop of {was} attempted at "
                f"{shown(attempt['at'], 40)}, which may still be running. Nothing is proposed "
                "now; the Guardian asks again only if this episode auto-resets",
            )
        if gone(data, attempt["branch"]):
            unit = await server_boot(container)
            # The LAST boot, running or not: a server crash-looping on the new
            # tip took the drop, and the next candidate is the suspect.
            if (unit or {}).get("boot", "") != data["live"]["tip"]:
                logger.warning("the drop of %s finished; proposing RESTART_SERVICES", was)
                boot = shown((unit or {}).get("boot") or "unreadable", 120)
                return replace(
                    diagnosis,
                    recommended_action=RecoveryAction.RESTART_SERVICES,
                    likely_cause=(
                        diagnosis.likely_cause + f" — the drop of {was} finished; the server may "
                        f"not have restarted onto it (it booted from {boot}, `live` is at "
                        f"{data['live']['tip'][:12]}). Proposing a genesis-server restart"
                    ),
                )
            note = (
                f". The drop of {was} attempted at {shown(attempt['at'], 40)} finished and the "
                "server booted from `live` since"
            )
    target, why = (
        drop_target(data)
        if data is not None
        else (
            None,
            "the engine's candidate list could not be read",
        )
    )
    if target is not None:
        leaving, why = _leaving(data, target[0])
        note = note or _since(attempt, target)
        identity = "" if leaving is None else _identity(target, leaving, note)
        if identity and _utf16_units(identity) > _IDENTITY_CAP:
            why = (
                f"the {len(leaving)} candidates leaving `live` with {target[0]} are too many "
                "to list in one approval"
            )
        elif identity:
            logger.warning("REVERT_CODE proposed on `live` — proposing the drop of %s", target[0])
            return replace(
                diagnosis,
                drop_candidate=(*target, leaving),
                gate2_identity=identity,
                likely_cause=diagnosis.likely_cause
                + f" — on `live`, REVERT_CODE drops the newest candidate "
                f"{shown(target[0], _NAME_CAP)}; the approval lists everything it removes",
            )
    logger.warning("REVERT_CODE proposed on `live` — proposing RESTART_CONTAINER (%s)", why)
    return replace(
        diagnosis,
        recommended_action=RecoveryAction.RESTART_CONTAINER,
        likely_cause=(
            diagnosis.likely_cause
            + " — the checkout is on `live` (or could not be shown not to be), where "
            f"a code revert never runs, and no candidate can be dropped now ({why}). "
            "Proposing a container restart: it lets a boot repair run where one is "
            "installed. A bad candidate is removed with "
            "`scripts/deploy_candidates drop <branch>`"
        ),
    )


async def interrupt_warning(
    container: str, diagnosis: DiagnosisResult, attempt: dict | None
) -> DiagnosisResult:
    """A container restart or rollback while the last drop may still be moving
    `live`: Gate 2 says the action would interrupt it. A warning, not a block:
    the boot repair exists for an interrupted move, and B2 owns the wait."""
    if not attempt or diagnosis.recommended_action not in (
        RecoveryAction.RESTART_CONTAINER,
        RecoveryAction.SNAPSHOT_ROLLBACK,
    ):
        return diagnosis
    view = await live_candidates(container)
    if view is not None and settled(view):
        return diagnosis
    warn = (
        f"Warning: a drop attempted at {shown(attempt['at'], 40)} may still be running; "
        "this action would interrupt it."
    )
    return replace(
        diagnosis, gate2_identity=" ".join(t for t in (diagnosis.gate2_identity, warn) if t)
    )
