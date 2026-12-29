"""deploy_code_only.sh and update.sh: a restarted server still advancing its startup
is waited for (#5988).

The house pattern for these health loops: EXTRACT the real functions from the
shipped script and run that text under bash with a stubbed clock and systemctl,
so the test exercises the script's own text rather than a retyped copy. The
progress record is written by the real module and read by the script through
the same module text it loads at startup.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from genesis.util import startup_progress

pytestmark = pytest.mark.skipif(sys.platform.startswith("win"), reason="bash-only")

REPO = Path(__file__).resolve().parents[2]
SCRIPTS = REPO / "scripts"

# Each script's names for the same pieces: the reader and extender functions,
# the clock, the window start, the deadline, the attempt counter, the progress
# tick counter and its bound, and the last phase seen.
_NAMES = {
    "deploy_code_only.sh": dict(
        read="_startup_progress",
        extend="_progress_extends_deadline",
        now="_now",
        start="_start",
        deadline="_deadline",
        attempt="_attempt",
        ticks="_progress_ticks",
        max_ticks="_progress_max_ticks",
        last="_last_progress",
        poll="_poll",
        state="_state",
        case='    case "$_state" in',
        esac="    esac",
    ),
    "update.sh": dict(
        read="_health_startup_progress",
        extend="_health_progress_extends",
        now="_health_now",
        start="HEALTH_START",
        deadline="HEALTH_DEADLINE",
        attempt="attempt",
        ticks="HEALTH_PROGRESS_TICKS",
        max_ticks="HEALTH_PROGRESS_MAX_TICKS",
        last="HEALTH_LAST_PHASE",
        poll=None,
        state="HEALTH_UNIT_STATE",
        case='        case "$HEALTH_UNIT_STATE" in',
        esac="        esac",
    ),
}
SCRIPT_NAMES = sorted(_NAMES)


def _function(text: str, name: str) -> str:
    """The function *name* as the script defines it, at any indentation."""
    lines = text.splitlines()
    start = next(i for i, ln in enumerate(lines) if ln.strip().startswith(f"{name}() {{"))
    indent = lines[start][: len(lines[start]) - len(lines[start].lstrip())]
    end = next(i for i in range(start, len(lines)) if lines[i] == f"{indent}}}")
    return "\n".join(ln[len(indent) :] for ln in lines[start : end + 1])


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("GENESIS_HOME", str(tmp_path))
    monkeypatch.setenv("INVOCATION_ID", "inv-now")
    monkeypatch.setattr(startup_progress, "_retired", False)


def _assignment(text: str, var: str) -> str:
    """The script's own `VAR=...` line (one, at any indentation)."""
    found = [ln.strip() for ln in text.splitlines() if ln.strip().startswith(f"{var}=")]
    assert len(found) == 1, found
    return found[0]


def _bound(script: str) -> int:
    """The progress-tick bound, computed by the script's own assignment."""
    n = _NAMES[script]
    line = _assignment((SCRIPTS / script).read_text(), n["max_ticks"])
    poll = f"{n['poll']}=15\n" if n["poll"] else ""
    r = subprocess.run(
        [
            "bash",
            "-c",
            f"HEALTH_WINDOW_SECS=900\nHEALTH_WINDOW_MAX=2700\n{poll}{line}\n"
            f'echo "${n["max_ticks"]}"',
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    return int(r.stdout.strip())


def _tick(
    script: str,
    now: int,
    *,
    restarts: str = "0",
    main_pid: int | None = None,
    deadline: int = 1900,
    ticks: int = 0,
    calls: Path | None = None,
) -> tuple[int, str]:
    """One loop tick at clock *now*: (deadline after it, negative when not
    extended; the printed line)."""
    n = _NAMES[script]
    text = (SCRIPTS / script).read_text()
    functions = _function(text, n["read"]) + "\n" + _function(text, n["extend"])
    pid = os.getpid() if main_pid is None else main_pid
    log = calls or Path(os.devnull)
    # One `show` answers every property asked for, as systemd prints them.
    harness = f"""
set -Eeuo pipefail
_STARTUP_PROGRESS_PY="$(cat "{startup_progress.__file__}")"
systemctl() {{
    echo "$*" >> "{log}"
    printf 'NRestarts=%s\\nInvocationID=inv-now\\nMainPID=%s\\n' "{restarts}" "{pid}"
}}
{n["now"]}() {{ echo {now}; }}
{n["start"]}=1000
HEALTH_WINDOW_SECS=900
HEALTH_WINDOW_MAX=2700
{n["deadline"]}={deadline}
{n["attempt"]}=3
{n["ticks"]}={ticks}
{n["max_ticks"]}={_bound(script)}
{n["last"]}=""
{functions}
if {n["extend"]}; then echo "EXT ${n["deadline"]} ${n["attempt"]}"
else echo "NOEXT ${n["deadline"]} ${n["attempt"]}"; fi
"""
    r = subprocess.run(["bash", "-c", harness], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    *printed, last = r.stdout.strip().splitlines()
    verdict, value, attempt = last.split()
    if verdict == "EXT":
        assert attempt == "2", "a progressing tick is not counted as an attempt"
        return int(value), "\n".join(printed)
    assert attempt == "3"
    return -int(value), "\n".join(printed)


@pytest.mark.parametrize("script", SCRIPT_NAMES)
def test_a_progressing_check_extends_the_window(script):
    startup_progress.begin("db_integrity_check")
    startup_progress.write("db_integrity_check", 4200)
    deadline, line = _tick(script, now=1500)
    assert deadline == 1500 + 900
    assert "still starting (db_integrity_check, 4200 steps), waited 500s" in line


@pytest.mark.parametrize("script", SCRIPT_NAMES)
def test_the_extension_stops_at_the_cap(script):
    startup_progress.begin("db_integrity_check")
    deadline, _ = _tick(script, now=3500, deadline=3400)
    assert deadline == 1000 + 2700


@pytest.mark.parametrize("script", SCRIPT_NAMES)
def test_post_check_is_honoured(script):
    startup_progress.begin("post_check")
    deadline, line = _tick(script, now=1500)
    assert deadline == 2400 and "still starting (post_check" in line


@pytest.mark.parametrize("script", SCRIPT_NAMES)
def test_progress_ticks_are_bounded_without_the_clock(script):
    """A clock that stops advancing must not hold the wait forever: progressing
    ticks have their own count (the script's own bound), and past it the
    attempt counts again."""
    startup_progress.begin("db_integrity_check")
    deadline, line = _tick(script, now=1500, ticks=_bound(script))
    assert deadline == -1900 and line == ""
    assert _tick(script, now=1500, ticks=_bound(script) - 1)[0] > 0


@pytest.mark.parametrize("script", SCRIPT_NAMES)
def test_total_polls_stay_inside_the_cap(script):
    """Counted attempts plus progressing ticks: on a stopped clock every poll is
    one or the other, so together they must not outlast HEALTH_WINDOW_MAX."""
    attempts = 900 // 15 + 2
    assert (attempts + _bound(script)) * 15 <= 2700 + 4 * 15


@pytest.mark.parametrize("script", SCRIPT_NAMES)
def test_one_systemctl_call_reads_all_three_properties(script, tmp_path):
    startup_progress.begin("db_integrity_check")
    calls = tmp_path / "calls"
    assert _tick(script, now=1500, calls=calls)[0] > 0
    lines = calls.read_text().splitlines()
    assert len(lines) == 1, lines
    assert all(f"-p {p}" in lines[0] for p in ("NRestarts", "InvocationID", "MainPID"))


@pytest.mark.parametrize("script", SCRIPT_NAMES)
def test_waited_is_never_negative(script):
    startup_progress.begin("db_integrity_check")
    _, line = _tick(script, now=900)
    assert "waited 0s" in line


def _case_block(script: str, text: str | None = None) -> str:
    n = _NAMES[script]
    lines = (text if text is not None else (SCRIPTS / script).read_text()).splitlines()
    start = next(i for i, ln in enumerate(lines) if ln == n["case"])
    end = next(i for i in range(start, len(lines)) if lines[i] == n["esac"])
    return "\n".join(lines[start : end + 1])


def _run_case(script: str, text: str | None = None, *, extends: bool) -> str:
    n = _NAMES[script]
    harness = f"""
{n["extend"]}() {{ echo __EXT__; return {0 if extends else 1}; }}
{n["state"]}=active
{n["attempt"]}=3
_seen="not answering yet"
for _once in 1; do
{_case_block(script, text)}
done
"""
    r = subprocess.run(["bash", "-c", harness], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    return r.stdout


@pytest.mark.parametrize("script", SCRIPT_NAMES)
def test_the_health_loop_calls_the_extender(script):
    out = _run_case(script, extends=True)
    assert "__EXT__" in out and "Attempt 3" not in out
    # Without live progress the attempt is reported as before.
    out = _run_case(script, extends=False)
    assert "__EXT__" in out and "Attempt 3" in out


@pytest.mark.parametrize("script", SCRIPT_NAMES)
@pytest.mark.parametrize(
    "case", ["missing", "systemd_restarted", "other_invocation", "other_pid", "no_main_pid"]
)
def test_no_live_record_keeps_todays_window(script, monkeypatch, case):
    if case == "other_invocation":
        monkeypatch.setenv("INVOCATION_ID", "inv-old")
    if case != "missing":
        startup_progress.begin("db_integrity_check")
    main_pid = {"other_pid": os.getpid() + 1, "no_main_pid": 0}.get(case)
    deadline, line = _tick(
        script,
        now=1500,
        restarts="2" if case == "systemd_restarted" else "0",
        main_pid=main_pid,
    )
    assert deadline == -1900 and line == ""


@pytest.mark.parametrize("script", SCRIPT_NAMES)
@pytest.mark.parametrize("last", ["", "post_check"])
def test_the_failure_names_the_last_phase_and_the_extension(script, last):
    """An extended wait must not read as "of a 900s window": the failure says
    how many times progress extended it, against which cap, in which phase."""
    text = (SCRIPTS / script).read_text()
    if script == "deploy_code_only.sh":
        prelude = _function(text, "_progress_note") + "\n_now() { echo 2600; }\n_start=1000\n"
        line = '_why="$_why$(_progress_note)"'
        assert line in text.splitlines(), "the failure path no longer appends the note"
        var = "_why"
    else:
        prelude = ""
        line = next(
            ln.strip()
            for ln in text.splitlines()
            if ln.strip().startswith('[ -z "$HEALTH_LAST_PHASE" ]')
        )
        var = "HEALTH_FAIL_REASON"
    n = _NAMES[script]
    harness = (
        f'{prelude}{var}=WHY\n{n["last"]}="{last}"\n{n["ticks"]}=7\nHEALTH_WINDOW_MAX=2700\n'
        f'{line}\necho "${var}"'
    )
    r = subprocess.run(["bash", "-c", harness], capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    out = r.stdout.strip()
    if not last:
        assert out == "WHY"
        return
    assert out.startswith("WHY") and "'post_check'" in out
    assert "extended 7 times" in out and "2700s" in out
    if script == "deploy_code_only.sh":
        assert "waited 1600s" in out


# The reader's own source path, as each script spells it, with the script's
# directory variables bound the way the script binds them.
_READ_RE = re.compile(
    r'^\s*_STARTUP_PROGRESS_PY="\$\(cat "([^"]+)" 2>/dev/null \|\| true\)"$', re.M
)


@pytest.mark.parametrize(
    ("script", "bindings"),
    [
        ("deploy_code_only.sh", {"$_SELF_DIR": str(SCRIPTS)}),
        ("update.sh", {"$GENESIS_ROOT": str(REPO)}),
    ],
)
def test_the_read_path_is_the_real_module(script, bindings):
    found = _READ_RE.findall((SCRIPTS / script).read_text())
    assert len(found) == 1, found
    path = found[0]
    for var, value in bindings.items():
        path = path.replace(var, value)
    assert "$" not in path, path
    assert Path(path).resolve() == Path(startup_progress.__file__).resolve()
