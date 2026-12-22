"""The deploy's foreground git calls never run git's auto-maintenance (#3737).

Both deploy paths run git with ``gc.autoDetach=false`` so that no git process
outlives the script or keeps the update lock's descriptor. That also runs
``git maintenance run --auto`` in the FOREGROUND whenever git thinks the
repository needs it, inside the fetch's time limit and, for the code-only
deploy's fast-forward, while the server is stopped. On a checkout with many
unreachable objects that took minutes every time: the fetch timed out and the
deploy failed, and the merge kept the server down for about nine minutes.

Each test builds a scratch clone where auto-maintenance is due (``gc.auto=1``
and loose objects), records git's own trace2 event stream, and reads whether a
maintenance or gc child process started. Git reads ``trace2.*`` only from the
environment or global config (never a repository's own), so the trace comes
from ``GIT_TRACE2_EVENT``, or for the engine, whose environment scrub drops every
other ``GIT_*`` variable, from its HOME's ``.gitconfig``. A control arm shows the
setup really triggers it under the old flags, so a clean result is not vacuous.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DEPLOY_CODE_ONLY = REPO / "scripts" / "deploy_code_only.sh"
_IDENT = ["-c", "user.email=t@example.invalid", "-c", "user.name=t"]


def _git(*args: str, cwd: Path | None = None, trace: Path | None = None) -> str:
    env = dict(os.environ)
    if trace is not None:
        env["GIT_TRACE2_EVENT"] = str(trace)
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True, env=env
    ).stdout


def _world(tmp_path: Path, name: str) -> tuple[Path, Path]:
    """A clone of a bare remote whose main has moved on, with auto-maintenance
    due and its trace going to a file. Returns (clone, trace file)."""
    remote = tmp_path / f"{name}-remote.git"
    seed = tmp_path / f"{name}-seed"
    clone = tmp_path / f"{name}-clone"
    _git("init", "-q", "--bare", "-b", "main", str(remote))
    _git("clone", "-q", str(remote), str(seed))
    _git(*_IDENT, "commit", "-q", "--allow-empty", "-m", "base", cwd=seed)
    _git("push", "-q", "origin", "HEAD:main", cwd=seed)
    _git("clone", "-q", "-b", "main", str(remote), str(clone))
    for i in range(40):
        subprocess.run(
            ["git", "hash-object", "-w", "--stdin"],
            cwd=clone,
            input=f"loose {name} {i}\n",
            check=True,
            capture_output=True,
            text=True,
        )
    trace = tmp_path / f"{name}.trace"
    _git("config", "gc.auto", "1", cwd=clone)
    _git(*_IDENT, "commit", "-q", "--allow-empty", "-m", "upstream", cwd=seed)
    _git("push", "-q", "origin", "HEAD:main", cwd=seed)
    return clone, trace


def _maintenance_children(trace: Path) -> list[list[str]]:
    """argv of every child git started for maintenance or gc."""
    found = []
    if not trace.exists():
        return found
    for line in trace.read_text().splitlines():
        event = json.loads(line)
        if event.get("event") != "child_start":
            continue
        argv = event.get("argv") or []
        if "maintenance" in argv or "gc" in argv:
            found.append(argv)
    return found


def _shell_flags() -> list[str]:
    """The shared flag array deploy_code_only.sh defines, expanded by bash itself."""
    text = DEPLOY_CODE_ONLY.read_text()
    (line,) = [ln for ln in text.splitlines() if ln.startswith("_GIT_NO_AUTO_MAINT=(")]
    out = subprocess.run(
        ["bash", "-c", f'{line}\nprintf "%s\\n" "${{_GIT_NO_AUTO_MAINT[@]}}"'],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return out.splitlines()


def test_the_setup_triggers_maintenance_under_the_old_flags(tmp_path):
    """Control: the old `-c gc.autoDetach=false` alone starts maintenance on both
    the fetch and the fast-forward, so the tests below can fail."""
    clone, trace = _world(tmp_path, "control")
    _git(
        "-c",
        "gc.autoDetach=false",
        "fetch",
        "-q",
        "origin",
        "refs/heads/main",
        cwd=clone,
        trace=trace,
    )
    assert _maintenance_children(trace), "the fetch started no maintenance: setup is inert"
    trace.unlink()
    _git(
        "-c",
        "gc.autoDetach=false",
        "merge",
        "--ff-only",
        "-q",
        "FETCH_HEAD",
        cwd=clone,
        trace=trace,
    )
    assert _maintenance_children(trace), "the merge started no maintenance: setup is inert"


def test_code_only_deploy_fetch_and_merge_start_no_maintenance(tmp_path):
    flags = _shell_flags()
    assert "gc.autoDetach=false" in flags, "the foreground rule must stay"
    clone, trace = _world(tmp_path, "shell")
    _git(*flags, "fetch", "-q", "origin", "refs/heads/main", cwd=clone, trace=trace)
    _git(*flags, "merge", "--ff-only", "-q", "FETCH_HEAD", cwd=clone, trace=trace)
    assert _git("log", "-1", "--format=%s", cwd=clone).strip() == "upstream"
    assert _maintenance_children(trace) == []


def test_every_foreground_git_call_in_the_code_only_deploy_uses_the_shared_flags():
    """No git call keeps the bare foreground flag: each uses the array, which
    also turns auto-maintenance off."""
    text = DEPLOY_CODE_ONLY.read_text()
    code = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
    bare = [
        ln
        for ln in code
        if "gc.autoDetach=false" in ln and not ln.startswith("_GIT_NO_AUTO_MAINT=(")
    ]
    assert bare == [], f"a git call sets the foreground flag without the shared array: {bare}"
    users = [ln for ln in code if '"${_GIT_NO_AUTO_MAINT[@]}"' in ln]
    assert any(re.search(r"\bfetch\b", ln) for ln in users), "the bounded fetch must use the array"
    assert any(re.search(r"\bmerge --ff-only\b", ln) for ln in users), (
        "the fast-forward must use the array"
    )


def test_live_engine_fetch_starts_no_maintenance(dc, tmp_path):
    clone, trace = _world(tmp_path, "engine")
    home = tmp_path / "home"
    home.mkdir()
    (home / ".gitconfig").write_text(f"[trace2]\n\teventTarget = {trace}\n")
    repo = dc.core.Repo(clone, {"HOME": str(home), "PATH": os.environ["PATH"]})
    assert repo.fetch("refs/heads/main") == (True, "")
    assert _git("log", "-1", "--format=%s", "FETCH_HEAD", cwd=clone).strip() == "upstream"
    assert trace.exists(), "no trace was written: the probe saw nothing"
    assert _maintenance_children(trace) == []


def test_the_engine_probe_sees_maintenance_under_the_old_flags(dc, tmp_path):
    """Control for the engine test: the same HOME trace route records the
    maintenance child when the old flag alone is used."""
    clone, trace = _world(tmp_path, "engine-control")
    home = tmp_path / "home2"
    home.mkdir()
    (home / ".gitconfig").write_text(f"[trace2]\n\teventTarget = {trace}\n")
    repo = dc.core.Repo(clone, {"HOME": str(home), "PATH": os.environ["PATH"]})
    repo.git("-c", "gc.autoDetach=false", "fetch", "-q", "origin", "refs/heads/main")
    assert _maintenance_children(trace), "the old flag started no maintenance: probe is inert"


def test_every_engine_fetch_turns_auto_maintenance_off():
    """The live engine's git calls that can start maintenance are fetches; each
    one carries the shared flags, so none runs inside a time limit or leaves a
    detached gc behind the engine. A tripwire, not a proof: it finds `.git(...)`
    calls naming "fetch" literally; a fetch built from a variable or a list would
    slip past it, and the trace2 tests here are what check the behaviour."""
    calls = []
    for path in sorted((REPO / "scripts").glob("deploy_candidates*.py")):
        text = path.read_text()
        for m in re.finditer(r"\.git\((?:[^()]|\([^()]*\))*\)", text, re.S):
            if '"fetch"' in m.group(0):
                calls.append((path.name, m.group(0)))
    assert len(calls) >= 2, f"expected the engine's fetches, found {calls}"
    missing = [c for c in calls if "NO_AUTO_MAINTENANCE" not in c[1]]
    assert missing == [], f"an engine fetch runs without NO_AUTO_MAINTENANCE: {missing}"


def test_the_shared_engine_flags_stop_a_local_fetch_from_starting_maintenance(dc, tmp_path):
    """fast_forward_main's local fetch shape, through the engine's own runner."""
    clone, trace = _world(tmp_path, "engine-local")
    home = tmp_path / "home3"
    home.mkdir()
    (home / ".gitconfig").write_text(f"[trace2]\n\teventTarget = {trace}\n")
    repo = dc.core.Repo(clone, {"HOME": str(home), "PATH": os.environ["PATH"]})
    repo.git("fetch", "-q", "origin", "refs/heads/main")  # bring the commit in
    trace.unlink()
    upstream = _git("rev-parse", "FETCH_HEAD", cwd=clone).strip()
    p = repo.git(
        *dc.core.NO_AUTO_MAINTENANCE, "fetch", "-q", ".", f"{upstream}:refs/heads/side", check=False
    )
    assert p.returncode == 0, p.stderr
    assert trace.exists(), "no trace was written: the probe saw nothing"
    assert _maintenance_children(trace) == []
