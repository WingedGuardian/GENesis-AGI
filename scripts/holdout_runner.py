#!/usr/bin/env python3
"""Run an install's hidden holdout scenarios against a merged PR.

A holdout is a small set of exact behavioural checks that builders never see,
so a builder cannot make its own tests agree with its code instead of with the
intent. The scenarios live outside the repository, by default in
``$GENESIS_HOME/holdout/HOLDOUT.md`` (``~/.genesis`` when unset); ``docs/reference/holdout.md`` documents the
format and the rules. This script is the only reader a validator needs: it
prints scenario ids, verdicts and each scenario's one-line ``Protects`` text,
never its steps or its expected output, so running it does not spoil the set.

``--pr N`` judges a merged PR. Each scenario whose ``Touches`` globs match a
file the merge changed runs twice, in detached temporary worktrees: at the
merge commit's first parent (the default branch just before the merge) and at
the merge commit. Running both is what attributes a result to THIS PR.

Regression scenarios (``Expect-before: PASS``):

    parent  merge   verdict
    pass    pass    PASS
    pass    fail    REGRESSED        this PR's failure
    fail    pass    FIXED
    fail    fail    BROKEN-BEFORE    a defect on the default branch, not this PR

Intent scenarios (``Expect-before: FAIL``) name the issue they were written
for (``Issue: N``). They are judged against a PR only when that PR links the
issue: GitHub lists it as closed by the PR, or the body says ``closes``,
``fixes`` or ``resolves`` ``#N`` (GitHub's closing keywords; ``part of`` does
not link, because under a split only the last PR delivers the intent). A linked intent
scenario runs whatever files the PR touched, because where the builder put the
change is not something the writer could know. Any other PR is never charged
with not delivering someone else's work:

    linked  parent  merge   verdict
    any     pass    any     STALE-INTENT     the scenario is wrong, or it landed elsewhere
    yes     fail    pass    DELIVERED
    yes     fail    fail    NOT-DELIVERED    this PR's failure
    no      fail    pass    DELIVERED-UNLINKED
    no      fail    fail    PENDING          not this PR's work

``--at-path DIR`` runs scenarios against a directory and prints PASS or FAIL
per id. ``--at-ref REF`` does the same against a temporary worktree of a commit,
which it creates and removes itself; ``--overlay DIR`` copies that directory's
files over the worktree first. A scenario writer uses the two to check that a
new scenario passes on the current tree and fails on a deliberately broken copy,
without ever holding a worktree of its own.

``--dismiss TIME --reason TEXT`` appends a dismissal row to the fence's
exposure log for the exposure row(s) recorded at exactly ``TIME``, once the
owner has judged them harmless. Nothing is removed: the runner then leaves those
rows out of the exposure count and the spoiled list, and prints how many it left
out and when the latest dismissal was made, on every run (the reason stays in
the log).

Steps run with ``bash`` in the checkout under test (``HOLDOUT_ROOT``), with
that checkout's ``src`` first on ``PYTHONPATH`` so ``import genesis`` loads the
code under test and not an editable install of another checkout, and with
``HOLDOUT_PYTHON`` and ``PATH`` pointing at this script's own interpreter. The
environment is an allowlist (locale, terminal and user names; no tokens, no SSH
agent), HOME, TMPDIR, the Genesis home and database path are temporary, Qdrant
points at an unroutable address, and files a step writes are capped at 64 MiB.
Whatever a step leaves running is killed when it ends. There is no network
isolation: a step that reaches for the network can still get it, which the
format forbids.

Exit status: 0 nothing attributable failed (including "no holdout on this
install"), 1 a REGRESSED or NOT-DELIVERED verdict, 2 usage error, 3 the run
could not be completed (the reason is printed).
"""

from __future__ import annotations

import argparse
import bisect
import contextlib
import datetime as dt
import fnmatch
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

# The repository's own resolvers, not copies of them: a copy of genesis_home lost
# its ~ expansion and a copy of the scratch rule fell back to the default temp.
# This checkout's src goes first (the scripts/pr_verification.py pattern), so the
# runner imports its own copy under any interpreter: both modules are stdlib-only.
SRC_DIR = Path(__file__).resolve().parent.parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from genesis.env import genesis_home  # noqa: E402
from genesis.util.tmp import big_tmp_dir  # noqa: E402

DEFAULT_HOLDOUT = genesis_home() / "holdout" / "HOLDOUT.md"
# The holdout fence writes only real exposures (reads, writes, accesses and
# content seen by anyone but the writer) here, and never rotates it.
EXPOSURE_LOG = genesis_home() / "logs" / "holdout-exposures.jsonl"
DISMISS_REASON_CHARS = (10, 300)
# A proxy for "the fence is installed": the hook file is present in this checkout.
# The wiring itself lives in .claude/settings.json and .codex/config.toml.
FENCE_HOOK = Path(__file__).resolve().parent / "hooks" / "holdout_fence.py"

# A holdout step is a deterministic, local check that normally finishes in
# well under a second. 120 s is two orders of magnitude above that; past it the
# step is hung, and a hung step must not hold a validator pass indefinitely.
STEP_TIMEOUT_S = 120

# gh: the same bound gh_pr_metadata uses (pr_recording.py) for one read query.
GH_TIMEOUT_S = 120
# git: a fetch of one commit or a worktree checkout of this repository finishes in
# seconds; ten minutes is far past that and still ends a hung network read.
GIT_TIMEOUT_S = 600
# An interrupted `git worktree add` is sent SIGTERM, on which git removes its own
# half-made worktree; what an early signal leaves (an empty, unlocked admin or tree
# directory) the discard and the holder's removal clear (measured in review: 0
# locked entries in 2,200 interrupted adds, against 25 of 400 with SIGKILL). Its
# cleanup is a few file removals; this bound only matters for a git that hangs,
# which then gets SIGKILL. SIGKILL alone can land after git registered the
# worktree and before it wrote the tree's .git file, a state `git worktree
# remove` refuses to clean (#4703).
GIT_STOP_GRACE_S = 10

# Observed output from a failing arm is shown so the failure can be acted on.
# It is bounded, and the omission is stated, never silent.
OBSERVED_CHARS = 400
STEP_LINE_MIN = 7
MASKED_STEP_LINE = "[a line of this scenario's steps]"

# Port 9 (discard) on loopback: a Qdrant client gets a refused connection
# instead of the live collection.
UNROUTABLE_QDRANT = "http://127.0.0.1:9"

# Only this much of a step's output is read; an expectation must fit in it.
STDOUT_LIMIT_BYTES = 1024 * 1024
# ulimit -f, in KiB: the most any one file a step writes (its stdout included) may grow.
STEP_FILE_LIMIT_KIB = 64 * 1024

_SCENARIO_HEADING = re.compile(r"^## (H-\d+)(?:[ \t]+(.*))?$")
_SCENARIO_LIKE = re.compile(r"^## H-\S*")
_ANY_HEADING = re.compile(r"^#{1,6}[ \t]")
_DATE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_FIELD = re.compile(r"^([A-Z][A-Za-z-]*):[ \t]*(.*)$")
_FENCE = re.compile(r"^(```+|~~~+)")
# The only inherited variables a step sees. Everything else, credentials and the
# SSH agent included, is dropped rather than filtered by name.
_INHERITED_ENV = ("LANG", "LC_ALL", "LC_CTYPE", "TZ", "TERM", "USER", "LOGNAME", "SHELL")
# GitHub's closing keywords only. "Part of #N" and "implements #N" do not link:
# under a split, every PR but the last is part of the issue and cannot deliver
# its intent, and charging each would open a false fail-intent per PR.
_CLOSING_REF = re.compile(r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)[:\s]+#(\d+)\b")


class RunnerError(Exception):
    """The run cannot be completed; the message says why."""


@dataclass
class Scenario:
    sid: str
    title: str
    fields: dict[str, str] = field(default_factory=dict)
    steps: str | None = None
    expect: str | None = None
    problem: str | None = None

    @property
    def protects(self) -> str:
        return self.fields.get("Protects", "").strip() or "(no Protects line)"

    @property
    def touches(self) -> list[str]:
        raw = self.fields.get("Touches", "")
        return [t.strip() for t in raw.split(",") if t.strip()]

    @property
    def expect_before(self) -> str:
        return self.fields.get("Expect-before", "").strip().upper()

    @property
    def expect_exit(self) -> int:
        return int(self.fields.get("Expect-exit", "0").strip())

    @property
    def author_date(self) -> dt.date | None:
        """The earliest YYYY-MM-DD on the Author line, or None when there is none.

        The earliest, because a later date on the line cannot move back the day
        the scenario first existed. Any date that does not parse gives None.
        """
        found = _DATE.findall(self.fields.get("Author", ""))
        try:
            dates = [dt.date.fromisoformat(d) for d in found]
        except ValueError:
            return None
        return min(dates) if dates else None

    @property
    def author_dates(self) -> list[dt.date]:
        """Every real YYYY-MM-DD on the Author line: days the writer worked on it."""
        dates = []
        for found in _DATE.findall(self.fields.get("Author", "")):
            with contextlib.suppress(ValueError):
                dates.append(dt.date.fromisoformat(found))
        return dates

    @property
    def issue(self) -> int:
        return int(self.fields.get("Issue", "").strip().lstrip("#"))


def parse_holdout(text: str) -> list[Scenario]:
    """Parse HOLDOUT.md into scenarios. Malformed ones carry ``problem``."""
    scenarios: list[Scenario] = []
    current: Scenario | None = None
    pending_block: str | None = None  # "Steps" or "Expect", awaiting a fence
    fence: str | None = None  # the open fence, when inside a code block
    keep_block = False  # whether the open block is a Steps/Expect body
    block: list[str] = []
    # Split on "\n" only: str.splitlines() also breaks on form feeds, NEL and
    # Unicode separators, which a scenario may need to carry literally.
    for line in (ln[:-1] if ln.endswith("\r") else ln for ln in text.split("\n")):
        if fence is not None and not keep_block and _SCENARIO_LIKE.match(line):
            # A stray fence never closed: end it here rather than let it swallow
            # this scenario, and mark the scenario it sat in.
            if current is not None:
                current.problem = "code block not closed"
            fence, pending_block, keep_block, block = None, None, False, []
        if fence is not None:
            if line.strip() == fence:
                if keep_block and current is not None:
                    body = "\n".join(block)
                    if pending_block == "Steps":
                        current.steps = body
                    else:
                        current.expect = body
                fence, pending_block, keep_block, block = None, None, False, []
            else:
                block.append(line)
            continue
        opened = _FENCE.match(line)
        if opened:
            # A fence outside a Steps/Expect slot is still a code block: its
            # contents are never read as headings or fields.
            fence, block = opened.group(1), []
            keep_block = current is not None and pending_block is not None
            continue
        heading = _SCENARIO_HEADING.match(line)
        if heading:
            current = Scenario(sid=heading.group(1), title=(heading.group(2) or "").strip())
            scenarios.append(current)
            pending_block = None
            continue
        if _SCENARIO_LIKE.match(line):
            # "## H-02a" or "## H-01-retired": not an id this format allows.
            bad = Scenario(
                sid=line[3:].split()[0], title="", problem="heading is not '## H-<digits> title'"
            )
            scenarios.append(bad)
            current, pending_block = None, None
            continue
        if _ANY_HEADING.match(line):
            # Any other heading ends the scenario, so its lines cannot leak into it.
            current, pending_block = None, None
            continue
        if current is None:
            continue
        named = _FIELD.match(line)
        if named:
            key, value = named.group(1), named.group(2)
            if key in ("Steps", "Expect") and not value:
                pending_block = key
            else:
                current.fields[key] = value
                pending_block = None
    if fence is not None and current is not None:
        current.problem = "unclosed code block"
    for sc in scenarios:
        if not sc.problem:
            sc.problem = _validate(sc)
    counts: dict[str, int] = {}
    for sc in scenarios:
        counts[sc.sid] = counts.get(sc.sid, 0) + 1
    for sc in scenarios:
        if counts[sc.sid] > 1:
            sc.problem = "duplicate id"
    return scenarios


def _validate(sc: Scenario) -> str | None:
    if sc.steps is None:
        return "no Steps block"
    if sc.expect is None:
        return "no Expect block"
    if not sc.touches:
        return "no Touches line"
    if sc.expect_before not in ("PASS", "FAIL"):
        return "Expect-before must be PASS or FAIL"
    try:
        sc.expect_exit  # noqa: B018 - validate it parses
    except ValueError:
        return "Expect-exit is not an integer"
    if sc.expect_before == "FAIL":
        try:
            sc.issue  # noqa: B018
        except ValueError:
            return "an intent scenario needs an Issue: line with the issue number"
    return None


@dataclass
class Arm:
    passed: bool
    exit_code: int | None
    stdout: str
    stdout_matched: bool
    note: str = ""


def step_env(root: Path, home: Path, tmp: Path, marker: str = "") -> dict[str, str]:
    """The environment a step runs in: the code under test, nothing live."""
    env = {k: os.environ[k] for k in _INHERITED_ENV if k in os.environ}
    if marker:
        env[_MARKER_ENV] = marker
    interpreter = Path(sys.executable)
    base_path = os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    env.update(
        HOME=str(home),
        TMPDIR=str(tmp),
        HOLDOUT_ROOT=str(root),
        HOLDOUT_PYTHON=str(interpreter),
        PATH=f"{interpreter.parent}{os.pathsep}{base_path}",
        PYTHONPATH=str(root / "src"),
        PYTHONDONTWRITEBYTECODE="1",
        GENESIS_REPO_ROOT=str(root),
        GENESIS_HOME=str(home / ".genesis"),
        GENESIS_DB_PATH=str(tmp / "genesis.db"),
        QDRANT_URL=UNROUTABLE_QDRANT,
    )
    return env


def run_scenario(sc: Scenario, root: Path) -> Arm:
    """Run one scenario's steps in ``root`` and compare with its expectation."""
    if sc.steps is None or sc.expect is None:
        raise RunnerError(f"{sc.sid} is malformed and cannot run")
    holder = Path(tempfile.mkdtemp(prefix="holdout-step-", dir=_scratch_base()))
    try:
        home = holder / "home"
        tmp = holder / "tmp"
        home.mkdir()
        tmp.mkdir()
        script = holder / "steps.sh"
        script.write_text(f"ulimit -f {STEP_FILE_LIMIT_KIB}\n{sc.steps}\n")
        out_path = holder / "stdout"
        marker = uuid.uuid4().hex
        with open(out_path, "wb") as out_file:
            proc = subprocess.Popen(
                ["bash", str(script)],
                cwd=str(root),
                env=step_env(root, home, tmp, marker),
                stdin=subprocess.DEVNULL,
                stdout=out_file,
                stderr=subprocess.DEVNULL,
                start_new_session=True,  # its own process group, killed below
            )
            try:
                proc.wait(timeout=STEP_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                _kill_group(proc)
                return Arm(False, None, "", False, f"timed out after {STEP_TIMEOUT_S}s")
            finally:
                _kill_group(proc)  # whatever the step left running in its group
                _kill_marked(marker)  # and anything that left the group
        with open(out_path, "rb") as fh:
            raw = fh.read(STDOUT_LIMIT_BYTES + 1)
        if len(raw) > STDOUT_LIMIT_BYTES:
            return Arm(False, proc.returncode, "", False, f"stdout over {STDOUT_LIMIT_BYTES} bytes")
        stdout = raw.decode("utf-8", errors="replace")
        matched = stdout.rstrip("\n") == sc.expect.rstrip("\n")
        return Arm(matched and proc.returncode == sc.expect_exit, proc.returncode, stdout, matched)
    finally:
        shutil.rmtree(holder, ignore_errors=True)


def _group_alive(pgid: int) -> bool:
    """Whether any process of group ``pgid`` is still running.

    ``killpg(pgid, 0)`` also succeeds while only zombies remain (a killed member
    reparented and not yet reaped), so a positive answer is checked against each
    process's state in /proc, where it is available.
    """
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):
        return False
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return True
    seen = False
    want = str(pgid).encode()
    for entry in proc_root.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            # Bytes: a command name need not be valid UTF-8, and any process's
            # name is read here, not only git's.
            fields = (entry / "stat").read_bytes().rsplit(b")", 1)[1].split()
        except (OSError, IndexError):
            continue
        # After the command name: state, ppid, pgrp, ...
        if len(fields) > 2 and fields[2] == want:
            seen = True
            if fields[0] != b"Z":
                return True
    # The group exists but /proc showed none of it: this /proc is not our pid
    # namespace, so it cannot tell zombies apart. Treat the group as alive.
    return not seen


def _stop_git_group(proc: subprocess.Popen) -> None:
    """Ask git's whole process group to stop, so git cleans up after itself.

    SIGTERM first; wait until the group is empty, up to ``GIT_STOP_GRACE_S``;
    SIGKILL only what is still there. The leader may be a wrapper, so the wait is
    on the group, not only on ``proc``.
    """
    if proc.pid <= 1:  # never signal group 1 or below: it would reach every process
        proc.wait()
        return
    try:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGTERM)
        deadline = time.monotonic() + GIT_STOP_GRACE_S
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=GIT_STOP_GRACE_S)
        while time.monotonic() < deadline:
            if not _group_alive(proc.pid):
                break  # nothing in the group is still running
            time.sleep(0.02)
        else:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(proc.pid, signal.SIGKILL)
    except BaseException:
        # Interrupted before the group is known to be gone: kill what is left
        # and give the kill a moment to land, so the caller does not discard a
        # tree a member is still writing. The leader may already be gone, so
        # wait for the whole group, not only for it.
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
        deadline = time.monotonic() + 1
        with contextlib.suppress(Exception):
            proc.wait(timeout=1)
        with contextlib.suppress(Exception):
            while time.monotonic() < deadline and _group_alive(proc.pid):
                time.sleep(0.02)
        raise
    proc.wait()


def _kill_group(proc: subprocess.Popen) -> None:
    # The step leads its own session, so its pid is its process group id. Never
    # signal group 1 or below: killpg(1) would reach every process of this user.
    if proc.pid > 1:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(proc.pid, signal.SIGKILL)
    proc.wait()


_MARKER_ENV = "HOLDOUT_STEP_MARKER"


def _kill_marked(marker: str) -> None:
    """Kill every process still carrying this step's marker in its environment.

    A descendant that starts its own session (``start_new_session=True``, which
    code in this repository does) leaves the step's process group, so the group
    kill misses it. It still inherits the environment, so it is found by the
    marker. One that clears its environment on purpose is not found; that is
    outside what a scenario's code does by accident.
    """
    needle = f"{_MARKER_ENV}={marker}".encode()
    me = os.getpid()
    for _ in range(3):  # a child may fork while the first sweep runs
        found = False
        try:
            entries = os.listdir("/proc")
        except OSError:
            return
        for entry in entries:
            if not entry.isdigit():
                continue
            pid = int(entry)
            if pid <= 1 or pid == me:
                continue
            try:
                with open(f"/proc/{pid}/environ", "rb") as fh:
                    environ = fh.read()
            except OSError:
                continue
            if needle in environ.split(b"\0"):
                found = True
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    os.kill(pid, signal.SIGKILL)
        if not found:
            return


def _escaped_variants(piece: str) -> set[str]:
    """Exact escaped spellings of one step line: its JSON/repr inner forms.

    Matching these (and undoing escapes on the output side) masks a copy that
    really is the step line escaped, without stripping quotes or backslashes
    from both sides. JSON output that does not contain a whole step line
    verbatim or in one of these exact escaped forms stays visible.
    """
    variants = {
        piece,
        json.dumps(piece, ensure_ascii=False)[1:-1],
        json.dumps(piece)[1:-1],
        piece.replace("\\", "\\\\").replace('"', '\\"'),
        piece.replace("\\", "\\\\").replace("'", "\\'"),
        repr(piece)[1:-1],
    }
    collapsed = {" ".join(v.split()) for v in variants}
    return {v for v in collapsed if len(v) >= STEP_LINE_MIN}


_SIMPLE_OUTPUT_ESCAPES = {
    '"': '"',
    "'": "'",
    "\\": "\\",
    "/": "/",
    "n": "\n",
    "t": "\t",
    "r": "\r",
    "b": "\b",
    "f": "\f",
}
_HEX_DIGITS = frozenset("0123456789abcdefABCDEF")


def _unescape_output(s: str) -> str:
    """Undo JSON and Python repr escapes while preserving unknown backslashes.

    Only escapes that JSON or repr produce (``\\"``, ``\\'``, ``\\\\``, ``\\/``,
    ``\\n``, ``\\t``, ``\\r``, ``\\b``, ``\\f``, and ``\\uXXXX`` with four hex
    digits) are decoded. Any other backslash sequence (such as ``\\=``) keeps
    its backslash so non-matching diagnostics stay visible.
    """
    out: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        if s[i] == "\\" and i + 1 < n:
            nxt = s[i + 1]
            if nxt == "u" and i + 6 <= n and all(ch in _HEX_DIGITS for ch in s[i + 2 : i + 6]):
                out.append(chr(int(s[i + 2 : i + 6], 16)))
                i += 6
                continue
            decoded = _SIMPLE_OUTPUT_ESCAPES.get(nxt)
            if decoded is not None:
                out.append(decoded)
                i += 2
                continue
        out.append(s[i])
        i += 1
    return " ".join("".join(out).split())


def _mask_steps(text: str, steps: str | None) -> str:
    """Replace each output line that echoes a line of the scenario's own steps.

    The step script sits in the scratch directory beside ``$TMPDIR``, so code
    under test can read it and print it; this line is then shown to validators
    where the fence does not scan. An output line is masked when it holds a
    whole step line of ``STEP_LINE_MIN`` characters or more, whitespace
    collapsed, whether the copy is verbatim, an exact escaped (JSON/repr)
    copy, or wrapped across output lines (every line carrying the wrapped
    copy is masked). Encoded copies, partial fragments (steps print their
    own labels and values, so those stay visible), and the read of the
    script itself are not closed by this mask.
    """
    pieces = [" ".join(ln.split()) for ln in (steps or "").splitlines()]
    pieces = [p for p in pieces if len(p) >= STEP_LINE_MIN]
    if not pieces:
        return text
    variants: set[str] = set()
    for piece in pieces:
        variants |= _escaped_variants(piece)
    lines = text.split("\n")
    flats = [" ".join(ln.split()) for ln in lines]
    unescaped = [_unescape_output(flat) for flat in flats]
    masked: list[bool] = []
    for idx, flat in enumerate(flats):
        if len(flat) < STEP_LINE_MIN and len(unescaped[idx]) < STEP_LINE_MIN:
            masked.append(False)
            continue
        masked.append(any(v in flat for v in variants) or any(p in unescaped[idx] for p in pieces))
    unmasked_count = masked.count(False)
    if unmasked_count == 0:
        return "\n".join(MASKED_STEP_LINE for _ in lines)

    def _mark_span(seg_starts: list[int], seg_ends: list[int], start: int, end: int) -> None:
        nonlocal unmasked_count
        # First segment whose end > start; iterate while seg_start < end.
        i = bisect.bisect_right(seg_ends, start)
        n_segs = len(seg_starts)
        while i < n_segs and seg_starts[i] < end:
            if not masked[i]:
                masked[i] = True
                unmasked_count -= 1
            i += 1

    # A copy wrapped across lines holds no whole step line on any one line:
    # search the lines rejoined (with a space, with nothing between them for a
    # break inside a word, and with newlines allowing wraps ONLY at line breaks
    # while preserving intra-line whitespace). Map match spans via bisect so
    # repeated echoes stay O(N log N) instead of rescanning every line per hit.
    for hay_flats, needles in ((flats, variants), (unescaped, pieces)):
        if unmasked_count == 0:
            break
        # Precompute line spans over "\n"-joined lines once for mixed-boundary wrap regex.
        nl_starts: list[int] = []
        nl_ends: list[int] = []
        pos = 0
        for flat in hay_flats:
            nl_starts.append(pos)
            nl_ends.append(pos + len(flat))
            pos += len(flat) + 1
        for sep in (" ", ""):
            if unmasked_count == 0:
                break
            seg_starts: list[int] = []
            seg_ends: list[int] = []
            pos = 0
            for flat in hay_flats:
                seg_starts.append(pos)
                seg_ends.append(pos + len(flat))
                pos += len(flat) + len(sep)
            haystack = sep.join(hay_flats)
            for needle in needles:
                if unmasked_count == 0:
                    break
                start = haystack.find(needle)
                while start != -1:
                    end = start + len(needle)
                    _mark_span(seg_starts, seg_ends, start, end)
                    if unmasked_count == 0:
                        break
                    start = haystack.find(needle, end)
        # Mixed-boundary wraps break at spaces on one line and mid-token on
        # another (e.g. "import calc;" / "print(calc." / "f())"). Single-word
        # needles are already covered by sep="" above; multi-word needles are
        # checked only inside merged windows around actual line breaks using
        # linear substring search on whitespace-stripped text followed by exact
        # gap verification (requiring [ \n] between words and "" or "\n" inside
        # a word), preserving distinct unwrapped tokens like "count=10" vs
        # "count = 10" without quadratic regex backtracking.
        if unmasked_count > 0 and len(hay_flats) > 1:
            multi_needles = [(n, n.split()) for n in needles]
            multi_needles = [(n, ws) for n, ws in multi_needles if len(ws) >= 2]
            if multi_needles:
                nl_haystack = "\n".join(hay_flats)
                hay_len = len(nl_haystack)
                max_half_win = max(len(n) for n, _ in multi_needles) * 2
                # Merge windows crossing actual newlines (located at nl_ends[:-1]).
                windows: list[tuple[int, int]] = []
                for nl_pos in nl_ends[:-1]:
                    w_start = max(0, nl_pos - max_half_win)
                    w_end = min(hay_len, nl_pos + max_half_win + 1)
                    if windows and w_start <= windows[-1][1]:
                        windows[-1] = (windows[-1][0], max(windows[-1][1], w_end))
                    else:
                        windows.append((w_start, w_end))
                for w_start, w_end in windows:
                    if unmasked_count == 0:
                        break
                    chunk = nl_haystack[w_start:w_end]
                    compact_chars: list[str] = []
                    compact_to_nl: list[int] = []
                    for offset, ch in enumerate(chunk):
                        if ch != " " and ch != "\n":
                            compact_chars.append(ch)
                            compact_to_nl.append(w_start + offset)
                    hay_compact = "".join(compact_chars)
                    for _needle, words in multi_needles:
                        if unmasked_count == 0:
                            break
                        compact_needle = "".join(words)
                        word_lens = [len(w) for w in words]
                        cn_len = len(compact_needle)
                        c_pos = hay_compact.find(compact_needle)
                        while c_pos != -1:
                            ok = True
                            idx = c_pos
                            for wi, wlen in enumerate(word_lens):
                                # Between words: single ' ' or '\n'.
                                if wi > 0 and compact_to_nl[idx] - compact_to_nl[idx - 1] != 2:
                                    ok = False
                                    break
                                for step in range(wlen - 1):
                                    p0 = compact_to_nl[idx + step]
                                    p1 = compact_to_nl[idx + step + 1]
                                    gap = p1 - p0 - 1
                                    if gap != 0 and not (gap == 1 and nl_haystack[p0 + 1] == "\n"):
                                        ok = False
                                        break
                                if not ok:
                                    break
                                idx += wlen
                            if ok:
                                span_start = compact_to_nl[c_pos]
                                span_end = compact_to_nl[c_pos + cn_len - 1] + 1
                                _mark_span(nl_starts, nl_ends, span_start, span_end)
                                if unmasked_count == 0:
                                    break
                                c_pos = hay_compact.find(compact_needle, c_pos + cn_len)
                            else:
                                c_pos = hay_compact.find(compact_needle, c_pos + 1)
    return "\n".join(MASKED_STEP_LINE if m else ln for ln, m in zip(lines, masked, strict=True))


def describe_failed_arm(arm: Arm, steps: str | None = None) -> str:
    """Say what a FAILING arm did, without ever echoing the expected output or the steps."""
    if arm.note:
        return arm.note
    if arm.stdout_matched:
        # The stdout equals the expectation here, so printing it would reveal it.
        return f"stdout as expected, exit={arm.exit_code} (wrong exit status)"
    out = _mask_steps(arm.stdout.rstrip("\n"), steps)
    if len(out) > OBSERVED_CHARS:
        omitted = len(out) - OBSERVED_CHARS
        out = out[:OBSERVED_CHARS] + f" [{omitted} more chars omitted]"
    return f"exit={arm.exit_code}, stdout={json.dumps(out)}"


def judge(sc: Scenario, parent: Arm, merge: Arm, linked: set[int]) -> tuple[str, Arm | None]:
    """Return the verdict and the arm whose failure to describe, if any."""
    if sc.expect_before == "PASS":
        if parent.passed and merge.passed:
            return "PASS", None
        if parent.passed:
            return "REGRESSED", merge
        if merge.passed:
            return "FIXED", None
        return "BROKEN-BEFORE", merge
    if parent.passed:
        return "STALE-INTENT", None
    is_linked = sc.issue in linked
    if merge.passed:
        return ("DELIVERED" if is_linked else "DELIVERED-UNLINKED"), None
    return ("NOT-DELIVERED", merge) if is_linked else ("PENDING", None)


ATTRIBUTABLE_FAILURES = frozenset({"REGRESSED", "NOT-DELIVERED"})


def issue_closed(issue: int, repo: str | None, root: Path) -> bool | None:
    """Whether the issue is closed: True, False, or None when it cannot be read."""
    try:
        info = gh_json(
            ["issue", "view", str(issue), *(["--repo", repo] if repo else []), "--json", "state"],
            root,
        )
    except (RunnerError, ValueError):
        return None
    state = str(info.get("state") or "").upper()
    return {"CLOSED": True, "OPEN": False}.get(state)


def touched(sc: Scenario, files: list[str]) -> bool:
    return any(fnmatch.fnmatchcase(f, pat) for pat in sc.touches for f in files)


def _scratch_base() -> str:
    """The disk-backed scratch root (``genesis.util.tmp.big_tmp_dir``), created when missing.

    Two full worktree checkouts land here, so it must never fall back to the
    default temp location, which may be a small tmpfs or a session's quota-capped
    working temp. If it cannot be created, the run stops instead.
    """
    try:
        return big_tmp_dir()
    except OSError as exc:
        raise RunnerError(f"cannot create the scratch directory: {exc}") from exc


def _git(root: Path, *args: str) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            encoding="utf-8",
            errors="surrogateescape",  # a path's bytes survive whatever the locale
            check=False,
            timeout=GIT_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired as exc:
        raise RunnerError(f"git {' '.join(args)} timed out after {GIT_TIMEOUT_S}s") from exc
    if proc.returncode != 0:
        raise RunnerError(f"git {' '.join(args)} failed: {proc.stderr.strip()}")
    return proc.stdout


def gh_json(args: list[str], cwd: Path) -> dict:
    """Run a read-only ``gh`` query in ``cwd`` and parse its JSON. Tests replace this."""
    try:
        proc = subprocess.run(
            ["gh", *args],
            capture_output=True,
            text=True,
            check=False,
            cwd=str(cwd),
            timeout=GH_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired as exc:
        raise RunnerError(f"gh {' '.join(args[:2])} timed out after {GH_TIMEOUT_S}s") from exc
    if proc.returncode != 0:
        raise RunnerError(f"gh {' '.join(args[:2])} failed: {proc.stderr.strip()}")
    return json.loads(proc.stdout)


def resolve_merge(pr: int, repo: str | None, root: Path) -> tuple[str, set[int]]:
    """Return the PR's merge commit and the issues it links.

    Refuses anything not merged into the default branch. The first parent of a
    squash merge (the only merge method this repository allows) is the default
    branch just before the merge; under a rebase merge it would be a commit
    inside the PR, and the parent arm would no longer mean "before".
    """
    repo_args = ["--repo", repo] if repo else []
    info = gh_json(
        [
            "pr",
            "view",
            str(pr),
            *repo_args,
            "--json",
            "state,mergeCommit,baseRefName,body,closingIssuesReferences",
        ],
        root,
    )
    if info.get("state") != "MERGED" or not (info.get("mergeCommit") or {}).get("oid"):
        raise RunnerError(f"PR #{pr} is not merged")
    default = gh_json(
        ["repo", "view", *([repo] if repo else []), "--json", "defaultBranchRef,nameWithOwner"],
        root,
    )
    default_name = (default.get("defaultBranchRef") or {}).get("name")
    this_repo = str(default.get("nameWithOwner") or "").lower()
    if info.get("baseRefName") != default_name:
        raise RunnerError(
            f"PR #{pr} merged into {info.get('baseRefName')}, not the default branch "
            f"{default_name}: its first parent is not the state it was built against"
        )
    # A closing reference can name another repository's issue (Closes owner/other#5);
    # its number must not link a same-numbered issue here.
    linked = {
        int(ref["number"])
        for ref in info.get("closingIssuesReferences") or []
        if isinstance(ref, dict)
        and str(ref.get("number", "")).isdigit()
        and this_repo
        and _ref_repo(ref).lower() == this_repo
    }
    linked |= {int(n) for n in _CLOSING_REF.findall(info.get("body") or "")}
    return info["mergeCommit"]["oid"], linked


def _ref_repo(ref: dict) -> str:
    """``owner/name`` of a ``closingIssuesReferences`` entry, or '' if malformed.

    The same shape ``session_awareness/repo_pulse.py`` reads.
    """
    repository = ref.get("repository") or {}
    owner = (repository.get("owner") or {}).get("login") or ""
    name = repository.get("name") or ""
    return f"{owner}/{name}" if owner and name else ""


# While not None, the SIGTERM/SIGHUP handler records the signal here instead of
# raising; see ``_Worktree.__enter__``.
_deferred: list[int] | None = None


class _Worktree:
    """A detached worktree at ``sha``, removed by its exact path on exit.

    ``git worktree add`` registers the worktree LOCKED ("initializing") and
    unlocks it only when the checkout finishes, and ``git worktree prune``
    never drops a locked entry. So when the add itself is interrupted (a
    SIGTERM, SIGHUP or SIGINT turned into ``SystemExit``, or the timeout), the
    half-made worktree is discarded here before the exception propagates:
    ``__exit__`` does not run for an ``__enter__`` that raised. git runs the
    checkout in a child process, so the add runs in its own process group and
    the whole group is stopped first; stopping only git left its checkout
    writing into the tree after it was deleted. The group gets SIGTERM, on
    which git removes its own half-made worktree, and SIGKILL only if it is
    still running after ``GIT_STOP_GRACE_S`` (``_stop_git_group``). Removal
    uses ``--force`` twice, which git needs to remove a locked worktree.
    """

    def __init__(self, root: Path, sha: str, holder: Path, name: str) -> None:
        self.root, self.sha, self.path = root, sha, holder / name

    def __enter__(self) -> Path:
        args = ("worktree", "add", "--detach", "--quiet", str(self.path), self.sha)
        # A signal that arrived while Popen was still starting git would raise
        # before ``proc`` exists, leaving git running with nothing to kill it.
        # So for the Popen call the handler only records the signal, and it is
        # raised as the first step inside the try below, where the cleanup can
        # act on it. This is done in the handler, not with a signal mask: a
        # mask covers one thread, and the kernel delivers a process-wide
        # signal to any thread that does not block it.
        global _deferred
        pending: list[int] = []
        _deferred = pending
        try:
            proc = subprocess.Popen(
                ["git", "-C", str(self.root), *args],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                encoding="utf-8",
                errors="surrogateescape",
                start_new_session=True,  # its own process group, killed whole below
            )
        except BaseException:
            if pending:  # no git to clean up; the signal still ends the run
                raise SystemExit(128 + pending[0]) from None
            raise
        finally:
            _deferred = None
        try:
            if pending:
                raise SystemExit(128 + pending[0])
            _, err = proc.communicate(timeout=GIT_TIMEOUT_S)
        except BaseException as exc:
            # A second signal during the cleanup is held, like the first one
            # during Popen, so it cannot skip the discard; it ends the run after.
            _deferred = later = []  # first, before anything can check for signals
            try:
                try:
                    _stop_git_group(proc)
                finally:  # an error while stopping must not skip the discard
                    self._discard()
            finally:
                _deferred = None
            if later and not isinstance(exc, SystemExit):
                raise SystemExit(128 + later[0]) from exc
            if isinstance(exc, subprocess.TimeoutExpired):
                raise RunnerError(f"git {' '.join(args)} timed out after {GIT_TIMEOUT_S}s") from exc
            raise
        if proc.returncode != 0:
            self._discard()
            raise RunnerError(f"git {' '.join(args)} failed: {err.strip()}")
        return self.path

    def __exit__(self, *exc: object) -> None:
        self._discard()

    def _discard(self) -> None:
        # Unlock first: an add killed after git wrote its admin entry but before
        # the tree's .git file leaves a locked entry that remove refuses and
        # prune never drops, and unlock does not need the tree (#4703). So no
        # locked registration survives, however the stop above ended.
        subprocess.run(
            ["git", "-C", str(self.root), "worktree", "unlock", str(self.path)],
            capture_output=True,
            check=False,
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(self.root),
                "worktree",
                "remove",
                "--force",
                "--force",
                str(self.path),
            ],
            capture_output=True,
            check=False,
        )


def load(holdout: Path) -> list[Scenario] | None:
    if not holdout.is_file():
        return None
    return parse_holdout(holdout.read_text(encoding="utf-8"))


def cmd_pr(pr: int, repo: str | None, root: Path, holdout: Path, out=None) -> int:
    out = out or sys.stdout
    scenarios = load(holdout)
    if scenarios is None:
        print("no holdout on this install", file=out)
        return 0
    if holdout.resolve() == DEFAULT_HOLDOUT.resolve():
        # Only for the install's own holdout, never a file passed for testing.
        _ensure_ignore(holdout.parent)
        _print_exposures(out, scenarios)
    merge, linked = resolve_merge(pr, repo, root)
    try:
        _git(root, "cat-file", "-e", f"{merge}^{{commit}}")
    except RunnerError:
        _git(root, "fetch", "--quiet", "origin", merge)
    parent = _git(root, "rev-parse", f"{merge}^1").strip()
    # --no-renames: a moved file lists both paths, so a scenario on the old
    # path still runs when its code is moved away. -z: names come unquoted and
    # NUL-separated, so a name with non-ASCII bytes or a newline stays intact.
    changed = _git(root, "diff", "--name-only", "-z", "--no-renames", parent, merge)
    files = [f for f in changed.split("\0") if f]
    for sc in scenarios:
        if sc.problem:
            print(f"{sc.sid} MALFORMED — {sc.problem}", file=out)
    runnable = [
        sc
        for sc in scenarios
        if not sc.problem
        and (touched(sc, files) or (sc.expect_before == "FAIL" and sc.issue in linked))
    ]
    skipped = sum(1 for sc in scenarios if not sc.problem) - len(runnable)
    print(
        f"holdout: PR #{pr} merge {merge[:12]} parent {parent[:12]}; "
        f"{len(runnable)} scenario(s) apply to it ({len(files)} changed file(s)), "
        f"{skipped} do not",
        file=out,
    )
    if not runnable:
        return 0
    worst = 0
    holder = Path(tempfile.mkdtemp(prefix="holdout-run-", dir=_scratch_base()))
    try:
        with (
            _Worktree(root, parent, holder, "parent") as p_root,
            _Worktree(root, merge, holder, "merge") as m_root,
        ):
            for sc in runnable:
                verdict, failed = judge(
                    sc, run_scenario(sc, p_root), run_scenario(sc, m_root), linked
                )
                if verdict == "PENDING" and issue_closed(sc.issue, repo, root):
                    # Its issue was closed without any linked PR delivering it:
                    # an unlinked build that missed the intent, or a wrong
                    # scenario. Not attributable to this PR.
                    verdict = "CLOSED-NOT-DELIVERED"
                line = f"{sc.sid} {verdict} — {sc.protects}"
                if failed is not None:
                    line += f" — observed {describe_failed_arm(failed, sc.steps)}"
                print(line, file=out)
                if verdict in ATTRIBUTABLE_FAILURES:
                    worst = 1
    finally:
        shutil.rmtree(holder, ignore_errors=True)
        # A removal that failed leaves a registration whose directory is gone.
        subprocess.run(
            ["git", "-C", str(root), "worktree", "prune"], capture_output=True, check=False
        )
    return worst


def _ensure_ignore(holdout_dir: Path) -> None:
    """Keep ripgrep-based searches (rg, the Grep tool) out of the holdout.

    ripgrep reads ``.ignore`` files in the directories it searches, so a search
    of ``~/.genesis`` or ``~`` skips a directory listed there. Idempotent; a
    failure to write it is not a reason to stop judging.
    """
    ignore = holdout_dir.parent / ".ignore"
    entry = f"{holdout_dir.name}/"
    try:  # OSError, or ValueError for a file that is not UTF-8
        lines = ignore.read_text(encoding="utf-8").splitlines() if ignore.exists() else []
        if entry not in (ln.strip() for ln in lines):
            with open(ignore, "a", encoding="utf-8") as fh:
                if lines and not ignore.read_text(encoding="utf-8").endswith("\n"):
                    fh.write("\n")
                fh.write(entry + "\n")
    except (OSError, ValueError):
        pass


def _utc_day(value: object) -> dt.date | None:
    """The UTC day of an ISO timestamp, or None when it is not one."""
    try:
        when = dt.datetime.fromisoformat(str(value))
        if when.tzinfo is None:
            when = when.replace(tzinfo=dt.UTC)
        return when.astimezone(dt.UTC).date()
    except (ValueError, OverflowError):
        return None


def _log_rows() -> list[dict | None]:
    """Every non-blank line of the exposure log, in order; None for one that is not a JSON object."""
    rows: list[dict | None] = []
    with open(EXPOSURE_LOG, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError:
                row = None
            rows.append(row if isinstance(row, dict) else None)
    return rows


def _clean_reason(value: object) -> str:
    """A reason as one line of printable ASCII, whitespace collapsed."""
    flat = " ".join(str(value).split())
    return "".join(ch for ch in flat if " " <= ch <= "~")[: DISMISS_REASON_CHARS[1]]


def _dismissals(rows: list[dict | None]) -> tuple[set[int], tuple[str, str]]:
    """Indices of exposure rows a later ``dismissed`` row names, and the latest dismissal.

    Only an exposure row (not ``allowed``, not ``dismissed``) with a time can be
    dismissed, and only by a dismissal after it in the log.
    """
    dismissed: set[int] = set()
    last = ("", "")
    for j, row in enumerate(rows):
        if row is None or row.get("kind") != "dismissed":
            continue
        target = row.get("dismisses")
        if not isinstance(target, str) or not target:
            continue
        hits = {
            i
            for i, earlier in enumerate(rows[:j])
            if earlier is not None
            and earlier.get("kind") not in ("allowed", "dismissed")
            and str(earlier.get("at") or "") == target
        }
        if hits - dismissed:
            dismissed |= hits
            last = (str(row.get("at") or ""), _clean_reason(row.get("reason", "")))
    return dismissed, last


def cmd_dismiss(at: str, reason: str, out=None) -> int:
    """Append a dismissal for the undismissed exposure row(s) recorded at exactly ``at``.

    Taken under the fence's own lock, so it never interleaves with a row the
    fence is writing. Refused when no such row exists yet: a dismissal is a
    ruling on something already seen, never a pass for something to come.
    """
    import fcntl

    out = out or sys.stdout
    if not EXPOSURE_LOG.exists():
        raise RunnerError("no exposure log to dismiss from")
    with open(f"{EXPOSURE_LOG}.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            rows = _log_rows()
            already, _ = _dismissals(rows)
            matches = [
                i
                for i, row in enumerate(rows)
                if row is not None
                and row.get("kind") not in ("allowed", "dismissed")
                and str(row.get("at") or "") == at
                and i not in already
            ]
            if not matches:
                raise RunnerError(f"no undismissed exposure recorded at {at}")
            row = {
                "at": dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "kind": "dismissed",
                "dismisses": at,
                "rows": len(matches),
                "reason": reason,
            }
            torn = False
            with open(EXPOSURE_LOG, "rb") as tail:
                if tail.seek(0, os.SEEK_END) > 0:
                    tail.seek(-1, os.SEEK_END)
                    torn = tail.read(1) != b"\n"
            with open(EXPOSURE_LOG, "a", encoding="utf-8") as fh:
                # A torn last line (or a row with no newline) would swallow it.
                fh.write(("\n" if torn else "") + json.dumps(row) + "\n")
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
    print(f"holdout: dismissed {len(matches)} exposure(s) recorded at {at}", file=out)
    return 0


def _print_exposures(out, scenarios: list[Scenario]) -> None:
    """Always one line: how many exposures the holdout fence has recorded.

    Silence would read as "none", so a missing or unreadable log says so, and
    lines that do not parse are counted rather than ending the count. When there
    are exposures, the line names the scenarios they may have spoiled: those
    whose Author date is no later than the day after the latest exposure. Dates
    are whole days, so that day's margin covers time zones.

    The log is append-only, so a row with no readable time, or a line that does
    not parse, happened no later than the next dated row: that row's day bounds
    it, unless it is older than a day already seen (the clock went back). Only
    such a row at the end of the log has no bound, and then every scenario counts
    as spoiled. So does a scenario with no Author date, or one dated later than
    tomorrow, which cannot be right.

    An access declaring the holdout-writer agent is only counted when it is no
    later than the day after the newest Author date in the file: the writer has
    written a scenario since. A later one, one with no readable time, or any at
    all when no scenario carries a date, is reported for the owner to confirm,
    because the writer is known only by the name an agent declares. So the
    message clears itself the next time the writer writes a scenario, for as
    long as that scenario stays in the file. A row with no readable time never
    clears; the fence always writes one.

    A ``dismissed`` row (written by ``--dismiss``) takes the exposure rows before
    it whose time equals its ``dismisses`` value out of the count and the
    spoiled list; the line says how many and when the latest was made, never
    the reason (free text, printed where the fence does not scan). A dismissal
    never reaches a row written after it, so none can be made in advance. Its
    row, and a dismissed exposure, still date the log: the clock-went-back test
    uses every dated row.
    """
    if not FENCE_HOOK.exists():
        print("holdout fence: not installed in this checkout; exposures are not recorded", file=out)
        return
    if not EXPOSURE_LOG.exists():
        print("holdout fence: no exposures logged (no exposure log yet)", file=out)
        return
    count, bad, times, days = 0, 0, [], []
    unbounded = False  # an exposure of unknown time with no dated row after it yet
    seen: dt.date | None = None  # the latest day of ANY dated row so far, of any kind
    writer_rows: list[tuple[str, dt.date | None]] = []
    try:
        rows = _log_rows()
    except OSError as exc:
        print(f"holdout fence: exposure log unreadable ({exc}); treat as unknown", file=out)
        return
    dismissed, last_dismissal = _dismissals(rows)
    for i, row in enumerate(rows):
        if row is None:
            bad += 1
            unbounded = True
            continue
        day = _utc_day(row.get("at"))
        if day is not None and unbounded and (seen is None or day >= seen):
            # A later dated row bounds it, unless the clock went back. Every
            # dated row is evidence of the clock, a dismissed one included.
            days.append(day)
            unbounded = False
        if day is not None:
            seen = day if seen is None else max(seen, day)
        if row.get("kind") == "dismissed":
            continue
        if row.get("kind") == "allowed":
            # The writer is known only by the name an agent declares, so
            # these are matched against the scenarios below, never
            # treated as harmless outright.
            writer_rows.append((str(row.get("at") or ""), day))
            continue
        if i in dismissed:
            continue
        count += 1
        times.append(str(row.get("at") or ""))
        if day is None:
            unbounded = True
        else:
            days.append(day)
    tail = f"; {bad} unreadable line(s)" if bad else ""
    if dismissed:
        # The reason is free text, so it stays in the log for the owner: this
        # line is exempt from the fence's content scan.
        d_at = last_dismissal[0] if _utc_day(last_dismissal[0]) else "time unreadable"
        tail += f"; {len(dismissed)} dismissed (latest dismissal {d_at}; reasons in the log)"
    tomorrow = dt.datetime.now(dt.UTC).date() + dt.timedelta(days=1)
    # A date past tomorrow cannot be right, and would silence every later access.
    written = [d for sc in scenarios for d in sc.author_dates if d <= tomorrow]
    newest = max(written) if written else None
    unmatched = [
        (at, day)
        for at, day in writer_rows
        if day is None or newest is None or day > newest + dt.timedelta(days=1)
    ]
    if unmatched:
        dated = [at for at, day in unmatched if day is not None]
        when = f"latest {max(dated)}" if dated else "time unreadable"
        since = "since the newest scenario was written" if newest else "and no dated scenario"
        tail += (
            f"; {len(unmatched)} of {len(writer_rows)} access(es) declaring the holdout-writer "
            f"agent {since}, {when}: confirm each was a writer run you ordered"
        )
    elif writer_rows:
        tail += (
            f"; {len(writer_rows)} holdout-writer access(es), none later than the newest scenario"
        )
    if not count and not bad:
        state = "no exposures outstanding" if dismissed else "no exposures logged"
        print(f"holdout fence: {state}{tail}", file=out)
        return
    latest = None if unbounded or not days else max(days)
    spoiled = [
        sc.sid
        for sc in scenarios
        if latest is None
        or sc.author_date is None
        or sc.author_date > tomorrow
        or sc.author_date <= (latest + dt.timedelta(days=1) if latest < dt.date.max else latest)
    ]
    span = f", first {min(times)}, latest {max(times)}" if times else ""
    head = f"holdout fence: {count} exposure(s){span}{tail}"
    if spoiled:
        print(
            f"{head} (see {EXPOSURE_LOG}); possibly spoiled: {', '.join(spoiled)}: tell the owner",
            file=out,
        )
    elif not scenarios:
        print(f"{head}; no scenarios to judge", file=out)
    else:
        print(f"{head}; every scenario was written after the latest exposure", file=out)


def cmd_at_path(root: Path, holdout: Path, ids: list[str], out=None) -> int:
    out = out or sys.stdout
    scenarios = load(holdout)
    if scenarios is None:
        print("no holdout on this install", file=out)
        return 0
    if holdout.resolve() == DEFAULT_HOLDOUT.resolve():
        _ensure_ignore(holdout.parent)
    chosen = [sc for sc in scenarios if not ids or sc.sid in ids]
    missing = sorted(set(ids) - {sc.sid for sc in scenarios})
    for sid in missing:
        print(f"{sid} UNKNOWN", file=out)
    for sc in chosen:
        if sc.problem:
            print(f"{sc.sid} MALFORMED — {sc.problem}", file=out)
            continue
        arm = run_scenario(sc, root)
        if arm.passed:
            print(f"{sc.sid} PASS", file=out)
        else:
            print(f"{sc.sid} FAIL — observed {describe_failed_arm(arm, sc.steps)}", file=out)
    return 2 if missing else 0


def _copy_overlay(overlay: Path, tree: Path) -> int:
    """Copy every file under ``overlay`` onto ``tree`` at the same relative path.

    Contents only: a file that already exists keeps its mode, and a new file
    takes the overlay file's. Refused: a link in the overlay, a path under
    ``.git``, and a path that is, or passes through, a link in the tree (the
    copy would land wherever the link points). So an overlay changes files
    inside the tree under test and nothing else.
    """
    if not overlay.is_dir():
        raise RunnerError(f"overlay is not a directory: {overlay}")
    count = 0
    for src in sorted(overlay.rglob("*")):
        rel = src.relative_to(overlay)
        if src.is_symlink():
            raise RunnerError(f"overlay holds a link: {rel}")
        if src.is_dir():
            continue
        if rel.parts[0] == ".git":
            raise RunnerError(f"overlay may not write under .git: {rel}")
        for depth in range(1, len(rel.parts) + 1):
            if (tree / Path(*rel.parts[:depth])).is_symlink():
                raise RunnerError(f"overlay path crosses a link in the tree: {rel}")
        target = tree / rel
        is_new = not target.exists()
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, target)
        if is_new:
            shutil.copymode(src, target)
        count += 1
    if not count:
        raise RunnerError(f"overlay holds no files: {overlay}")
    return count


def cmd_at_ref(
    ref: str, overlay: Path | None, root: Path, holdout: Path, ids: list[str], out=None
) -> int:
    """Run scenarios against a temporary worktree of ``ref``, removed afterwards.

    The runner owns the worktree from creation to removal, so a caller that may
    not remove worktrees itself (an agent session in this repository) never
    holds one. ``overlay`` is copied over the tree first: the changed arm of a
    writer's check.
    """
    out = out or sys.stdout
    if not holdout.is_file():
        # Before the checkout: a worktree is not worth making to say this.
        print("no holdout on this install", file=out)
        return 0
    sha = _git(root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}").strip()
    holder = Path(tempfile.mkdtemp(prefix="holdout-ref-", dir=_scratch_base()))
    try:
        with _Worktree(root, sha, holder, "tree") as tree:
            changed = _copy_overlay(overlay, tree) if overlay is not None else 0
            note = f", {changed} file(s) overlaid" if overlay is not None else ""
            print(f"holdout: {ref} at {sha[:12]}{note}", file=out)
            return cmd_at_path(tree, holdout, ids, out)
    finally:
        shutil.rmtree(holder, ignore_errors=True)
        # A removal that failed leaves a registration whose directory is gone.
        subprocess.run(
            ["git", "-C", str(root), "worktree", "prune"], capture_output=True, check=False
        )
        if holder.exists():
            # A step made something here unremovable: say so, never silently.
            print(f"holdout: could not remove {holder}", file=out)


@contextlib.contextmanager
def _signals_exit():
    """Turn SIGTERM, SIGHUP and SIGINT into ``SystemExit`` so every ``finally`` runs.

    All three go through the same handler, so the deferral that holds a signal
    while git starts and while its half-made worktree is cleaned up holds a
    Ctrl-C too.

    A run killed by its caller (a tool timeout, a closed terminal) would
    otherwise leave its worktrees, its scratch and a running step behind.
    """

    def _exit(signum: int, _frame: object) -> None:
        if _deferred is not None:
            _deferred.append(signum)
            return
        raise SystemExit(128 + signum)

    previous = {}
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT):
            previous[sig] = signal.signal(sig, _exit)
    try:
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--pr", type=int, help="judge this merged PR")
    mode.add_argument("--at-path", type=Path, help="run scenarios against this directory")
    mode.add_argument(
        "--at-ref",
        help="run scenarios against a temporary worktree of this commit, removed afterwards",
    )
    mode.add_argument(
        "--dismiss",
        metavar="TIME",
        help="dismiss the exposure row(s) recorded at exactly this time (the row's 'at'); "
        "needs --reason, and the owner's ruling",
    )
    mode.add_argument(
        "--has-holdout",
        action="store_true",
        help="print whether this install keeps a holdout; reads nothing in it, names no path",
    )
    mode.add_argument(
        "--holdout-path",
        action="store_true",
        help="print the holdout file's path, for the holdout writer; run it as its own command",
    )
    ap.add_argument("--repo", help="owner/name (default: the checkout's own repo)")
    ap.add_argument("--root", type=Path, help="git checkout to cut worktrees from (default: cwd)")
    ap.add_argument("--holdout", type=Path, default=DEFAULT_HOLDOUT)
    ap.add_argument(
        "--scenario",
        action="append",
        default=[],
        help="with --at-path or --at-ref: only these ids",
    )
    ap.add_argument(
        "--overlay",
        type=Path,
        help="with --at-ref: copy this directory's files over the worktree before running",
    )
    ap.add_argument("--reason", help="with --dismiss: why the owner judged it harmless")
    args = ap.parse_args(argv)
    if (args.reason is not None) != (args.dismiss is not None):
        ap.error("--dismiss and --reason go together")
    if args.dismiss is not None:
        if _utc_day(args.dismiss) is None:
            ap.error("--dismiss takes the row's 'at' time, an ISO timestamp")
        reason = " ".join(args.reason.split())
        lo, hi = DISMISS_REASON_CHARS
        if not lo <= len(reason) <= hi or _clean_reason(reason) != reason:
            ap.error(f"--reason must be {lo} to {hi} printable ASCII characters")
    if args.scenario and args.at_path is None and args.at_ref is None:
        ap.error("--scenario applies to --at-path and --at-ref only")
    if args.overlay is not None and args.at_ref is None:
        ap.error("--overlay applies to --at-ref only")
    if args.has_holdout:
        # No path: this line is safe inside any compound command, where the
        # fence would count a printed holdout path as an exposure.
        print("holdout: present" if args.holdout.is_file() else "holdout: none")
        return 0
    if args.holdout_path:
        print(args.holdout.resolve())
        return 0
    try:
        with _signals_exit():
            if args.dismiss is not None:
                return cmd_dismiss(args.dismiss, reason)
            if args.at_path is not None:
                return cmd_at_path(args.at_path.resolve(), args.holdout, args.scenario)
            root = (args.root or Path.cwd()).resolve()
            root = Path(_git(root, "rev-parse", "--show-toplevel").strip())
            if args.at_ref is not None:
                overlay = args.overlay.resolve() if args.overlay is not None else None
                return cmd_at_ref(args.at_ref, overlay, root, args.holdout, args.scenario)
            return cmd_pr(args.pr, args.repo, root, args.holdout)
    except RunnerError as exc:
        print(f"holdout: cannot run: {exc}", file=sys.stdout)
        return 3
    except Exception as exc:  # noqa: BLE001
        # Exit 1 means an attributable failure, so nothing else may end with it.
        print(f"holdout: cannot run: {type(exc).__name__}: {exc}", file=sys.stdout)
        return 3


if __name__ == "__main__":
    sys.exit(main())
