"""No transient scope may be handed a PERCENT TasksMax.

systemd v244 through v259 writes a percent TasksMax into a transient unit's file
as a tenth of itself (systemd issue 41009, fixed in v260): ``TasksMax=15%`` is stored as
``1.5%``. The next ``systemctl --user daemon-reload`` re-reads the file and cuts
the live scope to that tenth: on a 4000-task box a session went from 599 tasks to
60 and aborted (MEASURED 2026-12-29). So Genesis's session scopes set no TasksMax
and inherit the user manager's DefaultTasksMax, which is never written there.
Unit FILES Genesis writes (slice templates, drop-ins) are parsed from text and
keep their percentages.

The scan is an allowlist keyed by (file, text): any shipped line that names
TasksMax (or TasksMaxScale) together with a percentage fails unless that exact
pair is listed below as unit-file text or prose. It cannot follow a percentage
through a variable; the behavioural tests on each launcher cover that.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

# Any percent sign: a digit, an interpolation (`{pct}%`, `$pct%`, `"$pct"%`) or a
# format string can stand before it, and a list of the spellings would miss one.
_PERCENT = re.compile(r"%")
_ALLOWED = {
    # Drop-in FILE contents (parsed from text, not a transient property).
    ("scripts/lib/memory_resilience.sh", "TASKSMAX_CONF"),
    ("scripts/uninstall.sh", "[Slice]\\nTasksMax=80%"),
    # Prose that names a percentage without handing it to systemd.
    ("scripts/lib/memory_resilience.sh", "PID ceiling"),
    ("src/genesis/awareness/loop.py", "TasksMax=80% drop-in"),
    ("src/genesis/awareness/loop.py", "Genesis provisions 80% of the container PID budget"),
    # The pin helper READS a percent value systemd already wrote, to find it.
    ("scripts/lib/scope_tasks_pin.sh", "grep -qE '^TasksMax=[0-9.]+%"),
}


def _shipped_code() -> list[str]:
    files = subprocess.run(
        ["git", "-C", str(ROOT), "ls-files", "--", "src", "scripts", ".claude"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.splitlines()
    code = []
    for rel in files:
        path = ROOT / rel
        if rel.endswith((".py", ".sh")):
            code.append(rel)
        elif "." not in Path(rel).name and path.is_file():
            try:
                with path.open("rb") as fh:
                    if fh.read(2) == b"#!":
                        code.append(rel)
            except OSError:
                pass
    return code


def _violations() -> list[str]:
    found = []
    for rel in _shipped_code():
        try:
            text = (ROOT / rel).read_text(errors="replace")
        except OSError:
            continue
        for no, line in enumerate(text.splitlines(), 1):
            if "TasksMax" not in line or line.lstrip().startswith("#"):
                continue
            if any(rel == path and needle in line for path, needle in _ALLOWED):
                continue
            if "TasksMaxScale" in line or _PERCENT.search(line):
                found.append(f"{rel}:{no}: {line.strip()}")
    return found


def test_no_shipped_code_hands_systemd_a_percent_task_cap():
    assert _violations() == []


def test_the_scan_catches_the_spellings_that_regress(tmp_path, monkeypatch):
    """Guard the guard: every spelling below must be reported, the allowed one not."""
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "bad.py").write_text(
        'A = ("TasksMax=15%",)\n'
        'B = f"TasksMax={pct}%"\n'
        'C = {"TasksMax": "15%"}\n'
        'D = ("TasksMax", "1.5 %")\n'
        'E = {"TasksMaxScale": 1}\n'
        'F = "TasksMax=" + "15%"\n'
        'G = "TasksMax=600"\n'
    )
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "runner").write_text(
        "#!/bin/bash\n"
        'systemd-run -p "TasksMax=${n}%" x\n'
        'systemd-run -p "TasksMax=$pct%" x\n'
        'systemd-run -p TasksMax="$pct"% x\n'
        "printf -v p 'TasksMax=%s%%' \"$pct\"\n"
        "systemd-run -p TasksMax=600 x\n"
    )
    this = sys.modules[__name__]
    monkeypatch.setattr(this, "ROOT", tmp_path)
    monkeypatch.setattr(this, "_shipped_code", lambda: ["src/bad.py", "scripts/runner"])
    found = {v.split(": ", 1)[0] for v in _violations()}
    assert found == {f"src/bad.py:{n}" for n in range(1, 7)} | {
        f"scripts/runner:{n}" for n in range(2, 6)
    }


def test_extensionless_scripts_are_scanned():
    assert any("." not in Path(rel).name for rel in _shipped_code())
