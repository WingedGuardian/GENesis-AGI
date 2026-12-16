"""scripts/lib/wg_proc.py: a holder's identity, read through one /proc handle.

What these pin:
  * a real process holding a file for writing is reported with ITS start time
    (stat field 22), its name and its parent;
  * a reader, a descriptor now leading elsewhere, and an exited process are
    not holders;
  * a read through a handle whose process has exited reports "gone", never the
    pid's next owner (the property the handle exists for);
  * names are made safe for a page (control bytes, non-UTF-8, Unicode
    line/paragraph separators, bidi and zero-width format characters -> "?");
  * every candidate of one pid is read through ONE handle, so a pid reused
    between two of its candidates cannot lend the first file its identity;
  * an unreadable stat record falls back to comm/status through the same
    handle, with the start time "?" (cannot tell), never guessed;
  * a parent that changed while it was read is not named.
"""

from __future__ import annotations

import errno
import importlib.util
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_PY = _ROOT / "scripts" / "lib" / "wg_proc.py"
_spec = importlib.util.spec_from_file_location("wg_proc", _PY)
wg = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(wg)


def _run(root: str, stdin: str) -> list[list[str]]:
    out = subprocess.run(
        [sys.executable, "-I", "-S", str(_PY), root, "holders"],
        input=stdin,
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    ).stdout
    return [line.split("\t") for line in out.splitlines()]


def _starttime(pid: int) -> str:
    raw = Path(f"/proc/{pid}/stat").read_bytes()
    return raw.rpartition(b")")[2].split()[19].decode()


def _key(path: Path) -> str:
    st = os.stat(path)
    return f"{st.st_dev}:{st.st_ino}"


def _fd_of(pid: int, target: Path) -> str | None:
    """The fd number at which pid holds target, or None. Descriptors come and
    go while the interpreter starts: one can vanish between list and read."""
    try:
        names = os.listdir(f"/proc/{pid}/fd")
    except OSError:
        return None
    for n in names:
        try:
            if os.readlink(f"/proc/{pid}/fd/{n}") == str(target):
                return n
        except OSError:
            continue
    return None


@pytest.fixture
def writer(tmp_path):
    """A real process holding tmp_path/out open for writing on fd 3."""
    target = tmp_path / "out"
    target.touch()
    p = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import os,sys,time; os.open(sys.argv[1], os.O_WRONLY|os.O_APPEND); time.sleep(60)",
            str(target),
        ],
    )
    deadline = time.time() + 10
    fd = _fd_of(p.pid, target)
    while fd is None and time.time() < deadline:
        time.sleep(0.05)
        fd = _fd_of(p.pid, target)
    assert fd is not None, "fixture precondition: the writer opened the file"
    yield p, target, fd
    if p.poll() is None:
        p.kill()
        p.wait()


def test_a_real_writer_is_reported_with_its_own_start_time(writer):
    p, target, fd = writer
    rows = _run("/proc", f"{_key(target)} {p.pid} {fd}\n")
    assert len(rows) == 1
    key, pid, st, state, comm, ppid, pcomm = rows[0]
    assert (key, pid) == (_key(target), str(p.pid))
    assert st == _starttime(p.pid)
    assert state in {"S", "R", "D"}
    assert comm.startswith("python")
    assert ppid == str(os.getpid())
    assert pcomm != "?"


def test_a_reader_is_not_a_holder(tmp_path):
    target = tmp_path / "out"
    target.touch()
    p = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import os,sys,time; os.open(sys.argv[1], os.O_RDONLY); time.sleep(60)",
            str(target),
        ]
    )
    try:
        time.sleep(0.5)
        fds = [
            n
            for n in os.listdir(f"/proc/{p.pid}/fd")
            if os.path.realpath(f"/proc/{p.pid}/fd/{n}") == str(target)
        ]
        assert fds, "the reader opened the file"
        assert _run("/proc", f"{_key(target)} {p.pid} {fds[0]}\n") == []
    finally:
        p.kill()
        p.wait()


def test_a_descriptor_leading_to_another_file_is_not_a_holder(writer, tmp_path):
    p, _target, fd = writer
    other = tmp_path / "other"
    other.touch()
    assert _run("/proc", f"{_key(other)} {p.pid} {fd}\n") == []


def test_an_exited_process_is_not_a_holder(writer):
    p, target, fd = writer
    p.kill()
    p.wait()
    assert _run("/proc", f"{_key(target)} {p.pid} {fd}\n") == []


def test_a_handle_on_an_exited_process_reads_gone_not_the_next_owner(writer):
    """The binding itself: once the process behind a handle exits, reads through
    the handle fail; nothing can be read from whatever takes the pid next."""
    p, _target, _fd = writer
    dfd = os.open(f"/proc/{p.pid}", os.O_RDONLY | os.O_DIRECTORY)
    try:
        assert wg._stat_fields(dfd) is not None
        p.kill()
        p.wait()
        assert wg._stat_fields(dfd) is None
    finally:
        os.close(dfd)


# ── a fake process table ──────────────────────────────────────────


def _fake(
    proc: Path,
    pid: int,
    target: Path,
    *,
    comm: bytes = b"bash",
    ppid: int = 1,
    st: int = 777,
    stat: bool = True,
    flags: str = "0102001",
) -> None:
    d = proc / str(pid)
    (d / "fd").mkdir(parents=True, exist_ok=True)
    (d / "fdinfo").mkdir(exist_ok=True)
    (d / "fd" / "1").symlink_to(target)
    (d / "fdinfo" / "1").write_text(f"pos:\t0\nflags:\t{flags}\n")
    (d / "comm").write_bytes(comm + b"\n")
    (d / "status").write_bytes(b"Name:\t" + comm + b"\nPPid:\t" + str(ppid).encode() + b"\n")
    if stat:
        rest = ["S", str(ppid)] + ["0"] * 17 + [str(st)] + ["0"] * 10
        (d / "stat").write_bytes(
            f"{pid} (".encode() + comm + b") " + " ".join(rest).encode() + b"\n"
        )


@pytest.fixture
def fake(tmp_path):
    proc = tmp_path / "proc"
    proc.mkdir()
    target = tmp_path / "data" / "out"
    target.parent.mkdir()
    target.touch()
    return proc, target


@pytest.mark.parametrize(
    ("raw", "shown"),
    [
        (b"evil\nFAKE LINE", "evil?FAKE LINE"),
        (b"tab\there", "tab?here"),
        (b"del\x7f", "del?"),
        (b"c1\xc2\x85x", "c1?x"),
        (b"bad\xffutf8", "bad?utf8"),
        (b"caf\xc3\xa9 (x) y", "café (x) y"),
        (b"ls\xe2\x80\xa8FAKE", "ls?FAKE"),  # U+2028 line separator
        (b"ls\xe2\x80\xa9FAKE", "ls?FAKE"),  # U+2029 paragraph separator
        (b"ls\xe2\x80\xaegpj", "ls?gpj"),  # U+202E right-to-left override
        (b"cl\xe2\x80\x8baude", "cl?aude"),  # U+200B zero-width space
        (b"x\xe2\x81\xa6y", "x?y"),  # U+2066 left-to-right isolate
    ],
)
def test_names_are_made_safe_for_a_page(fake, raw, shown):
    proc, target = fake
    _fake(proc, 4100, target, comm=raw)
    rows = _run(str(proc), f"{_key(target)} 4100 1\n")
    assert rows and rows[0][4] == shown
    assert rows[0][2] == "777", "the start time is read after the LAST ')'"


def test_an_unreadable_stat_record_falls_back_without_guessing(fake):
    proc, target = fake
    _fake(proc, 4101, target, comm=b"grep", ppid=4100, stat=False)
    _fake(proc, 4100, target, comm=b"bash")
    rows = _run(str(proc), f"{_key(target)} 4101 1\n")
    assert rows == [[_key(target), "4101", "?", "?", "grep", "4100", "bash"]]


def test_a_parent_that_changed_while_read_is_not_named(fake, monkeypatch):
    proc, target = fake
    _fake(proc, 4102, target, ppid=4100)
    _fake(proc, 4100, target, comm=b"claude")
    real = wg._stat_fields
    calls = []

    def flaky(dfd):
        calls.append(dfd)
        start, state, comm, ppid = real(dfd)
        # The holder's second read (the re-check) sees a new parent: reparented.
        if comm == "bash" and len(calls) > 1:
            return (start, state, comm, "1")
        return (start, state, comm, ppid)

    monkeypatch.setattr(wg, "_stat_fields", flaky)
    rows = wg.holders(str(proc), [f"{_key(target)} 4102 1"])
    assert rows and rows[0].split("\t")[5:] == ["?", "?"]


def test_every_candidate_of_one_pid_is_read_through_one_handle(fake, monkeypatch):
    """One process holding two files: /proc/<pid> is opened once for both, so
    both rows describe the same process (review finding: per-candidate opens
    let a pid reused in between lend the first file the new owner's identity)."""
    proc, target = fake
    other = target.parent / "other"
    other.touch()
    _fake(proc, 4105, target, comm=b"dd")
    (proc / "4105" / "fd" / "2").symlink_to(other)
    (proc / "4105" / "fdinfo" / "2").write_text("pos:\t0\nflags:\t0102001\n")
    real_open = os.open
    opened = []

    def counting(path, *a, **kw):
        if str(path) == f"{proc}/4105":
            opened.append(path)
        return real_open(path, *a, **kw)

    monkeypatch.setattr(wg.os, "open", counting)
    rows = wg.holders(
        str(proc), [f"{_key(target)} 4105 1", f"{_key(other)} 4105 2", f"{_key(target)} 4105 1"]
    )
    assert len(opened) == 1, "one handle per pid"
    fields = [r.split("\t") for r in rows]
    assert [f[0] for f in fields] == [_key(target), _key(other)], "each file once, in order"
    assert fields[0][1:] == fields[1][1:], "both rows describe the same process"


@pytest.mark.parametrize("err", [errno.EACCES, errno.EPERM])
def test_a_process_that_cannot_be_inspected_is_unknown_never_gone(fake, monkeypatch, err):
    """Only a disappearance (ENOENT, ESRCH) means gone. Any other failure to
    open /proc/<pid> reads as unknown in a chain (so the response vetoes) and
    as an unknown identity for a holder (so the file stays watched) (review
    finding)."""
    proc, target = fake
    _fake(proc, 4200, target, comm=b"dd")
    real_open = os.open

    def deny(path, *a, **kw):
        if str(path) == f"{proc}/4200":
            raise OSError(err, os.strerror(err))
        return real_open(path, *a, **kw)

    monkeypatch.setattr(wg.os, "open", deny)
    assert wg.chain(str(proc), ["4200 -"])[0].split("\t")[1] == "unknown"
    assert wg.holders(str(proc), [f"{_key(target)} 4200 1"]) == [
        "\t".join([_key(target), "4200", "?", "?", "?", "?", "?"])
    ]


def test_a_pid_with_an_unreadable_file_ends_with_an_unknown_identity(fake, monkeypatch):
    """One process holds a readable file and one whose descriptor cannot be
    read: the unknown row is printed LAST, so the watchgod (one identity per
    pid, the last row wins) never acts on it with the readable file's start
    time (review finding)."""
    proc, target = fake
    other = target.parent / "other"
    other.touch()
    _fake(proc, 4300, target, comm=b"dd")
    (proc / "4300" / "fd" / "2").symlink_to(other)
    (proc / "4300" / "fdinfo" / "2").write_text("pos:\t0\nflags:\t0102001\n")
    real_stat = os.stat

    def stale(path, *a, **kw):
        if str(path) == "fd/2":
            raise OSError(errno.ESTALE, os.strerror(errno.ESTALE))
        return real_stat(path, *a, **kw)

    monkeypatch.setattr(wg.os, "stat", stale)
    rows = [
        r.split("\t")
        for r in wg.holders(str(proc), [f"{_key(target)} 4300 1", f"{_key(other)} 4300 2"])
    ]
    assert [r[0] for r in rows] == [_key(target), _key(other)]
    assert rows[0][2] == "777" and rows[-1][2:] == ["?"] * 5, "the last row for the pid is unknown"


def test_a_process_that_is_gone_is_gone(fake):
    proc, _target = fake
    assert wg.chain(str(proc), ["4299 -"])[0].split("\t")[1] == "gone"
    assert wg.holders(str(proc), ["1:2 4299 1"]) == []


def test_malformed_candidates_are_skipped(fake):
    proc, target = fake
    _fake(proc, 4103, target)
    stdin = f"{_key(target)} 4103\nx y z\n{_key(target)} 41a3 1\n{_key(target)} 4103 1\n"
    rows = _run(str(proc), stdin)
    assert [r[1] for r in rows] == ["4103"]


def test_a_read_only_fake_descriptor_is_not_a_holder(fake):
    proc, target = fake
    _fake(proc, 4104, target, flags="0100000")
    assert _run(str(proc), f"{_key(target)} 4104 1\n") == []


def test_usage_error_exits_2():
    r = subprocess.run(
        [sys.executable, "-I", "-S", str(_PY), "/proc"], capture_output=True, timeout=60
    )
    assert r.returncode == 2


# ── chain: the ancestry, each link bound ──────────────────────────


def _cfake(
    proc: Path, pid: int, comm: bytes, ppid: int, st: int, state: str = "S", threads: int = 1
) -> None:
    d = proc / str(pid)
    d.mkdir(parents=True, exist_ok=True)
    rest = [state, str(ppid)] + ["0"] * 15 + [str(threads), "0", str(st)] + ["0"] * 10
    (d / "stat").write_bytes(f"{pid} (".encode() + comm + b") " + " ".join(rest).encode() + b"\n")


def _chain(root: Path, stdin: str) -> list[list[str]]:
    return [r.split("\t") for r in wg.chain(str(root), stdin.splitlines())]


def test_chain_finds_the_claude_ancestor_and_the_command_root(tmp_path):
    _cfake(tmp_path, 100, b"claude", 1, 500)
    _cfake(tmp_path, 200, b"bash", 100, 2000)
    _cfake(tmp_path, 201, b"grep", 200, 2010, threads=3)
    assert _chain(tmp_path, "201 2010") == [
        ["201", "ok", "grep", "S", "3", "2", "200:2000", "201:2010,200:2000"]
    ]
    assert _chain(tmp_path, "200 -")[0][1:2] + _chain(tmp_path, "200 -")[0][5:7] == [
        "ok",
        "1",
        "200:2000",
    ]


def test_chain_says_claude_for_the_session_itself_and_nocc_without_one(tmp_path):
    _cfake(tmp_path, 100, b"claude", 1, 500)
    _cfake(tmp_path, 300, b"python", 1, 3000)
    assert _chain(tmp_path, "100 500")[0][1] == "claude"
    assert _chain(tmp_path, "300 3000")[0][1] == "nocc"


def test_chain_says_gone_for_another_start_time_or_no_process(tmp_path):
    _cfake(tmp_path, 200, b"bash", 100, 2000)
    assert _chain(tmp_path, "200 9999")[0][1] == "gone", (
        "a reused pid is not the process asked about"
    )
    assert _chain(tmp_path, "4242 1")[0][1] == "gone"


def test_chain_says_unknown_when_a_parent_changes_while_read(tmp_path, monkeypatch):
    _cfake(tmp_path, 100, b"claude", 1, 500)
    _cfake(tmp_path, 200, b"bash", 100, 2000)
    real = wg._stat_fields
    calls = []

    def reparented(dfd):
        calls.append(dfd)
        start, state, comm, ppid = real(dfd)
        # The child's re-read after its parent was read: reparented to init.
        return (
            (start, state, comm, "1")
            if comm == "bash" and len(calls) > 2
            else (start, state, comm, ppid)
        )

    monkeypatch.setattr(wg, "_stat_fields", reparented)
    assert _chain(tmp_path, "200 2000")[0][1] == "unknown"


def test_chain_says_unknown_when_a_start_time_cannot_be_read(tmp_path):
    _cfake(tmp_path, 100, b"claude", 1, 500)
    d = tmp_path / "200"
    d.mkdir()
    (d / "comm").write_bytes(b"bash\n")
    (d / "status").write_bytes(b"Name:\tbash\nPPid:\t100\n")
    assert _chain(tmp_path, "200 -")[0][1] == "unknown"


def test_chain_skips_malformed_lines(tmp_path):
    _cfake(tmp_path, 100, b"claude", 1, 500)
    assert _chain(tmp_path, "x 1\n100\n100 5a\n") == []


# ── pageinfo: owning session at page time (never a command line) ──


def _cmdline_of(proc: Path, pid: int, argv: list[str]) -> None:
    (proc / str(pid) / "cmdline").write_bytes(b"\0".join(a.encode() for a in argv) + b"\0")


def test_pageinfo_names_the_claude_ancestors_session_and_no_command_line(tmp_path, monkeypatch):
    """Issue #5355: claude (100) -> bash (200) -> python (201). The session
    its claude holds is read through the writers' own handles; the writer's
    command line is never in the row, whatever it carries."""
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    _cfake(tmp_path, 100, b"claude", 1, 500)
    _cfake(tmp_path, 200, b"bash", 100, 2000)
    _cfake(tmp_path, 201, b"python", 200, 2010)
    _cmdline_of(tmp_path, 100, ["claude", "--session-id", "11111111-1111-4111-8111-111111111111"])
    _cmdline_of(tmp_path, 200, ["bash", "-c", "pip install bigwheel"])
    _cmdline_of(
        tmp_path, 201,
        ["python", "-m", "pip", "install", "--token", "supersecretvalue",
         "https://user:hunter2pass@example.com/big.whl"],
    )
    rows = [r.split("\t") for r in wg.pageinfo(str(tmp_path), ["201 2010"])]
    assert rows == [["201", "2010", "100", "500", "11111111-1111-4111-8111-111111111111"]]
    joined = "\t".join(rows[0])
    assert "supersecretvalue" not in joined and "hunter2pass" not in joined
    assert "pip" not in joined


def test_pageinfo_reads_the_session_from_the_registry(tmp_path, monkeypatch):
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    _cfake(tmp_path, 100, b"claude", 1, 500)
    _cfake(tmp_path, 201, b"python", 100, 2010)
    _cmdline_of(tmp_path, 100, ["claude"])
    _cmdline_of(tmp_path, 201, ["python", "-m", "pip"])
    home = tmp_path / "home"
    reg = home / ".claude" / "sessions"
    reg.mkdir(parents=True)
    (reg / "100.json").write_text(
        '{"pid": 100, "sessionId": "sess-reg", "procStart": "500"}'
    )
    monkeypatch.setenv("HOME", str(home))
    rows = [r.split("\t") for r in wg.pageinfo(str(tmp_path), ["201 2010"])]
    assert rows[0][2:] == ["100", "500", "sess-reg"]


def test_pageinfo_a_stale_registry_entry_names_no_session(tmp_path, monkeypatch):
    """A registry entry whose procStart disagrees with the claude read is
    another process's entry (a recycled pid): believed for nothing."""
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    _cfake(tmp_path, 100, b"claude", 1, 500)
    _cfake(tmp_path, 201, b"python", 100, 2010)
    _cmdline_of(tmp_path, 100, ["claude"])
    _cmdline_of(tmp_path, 201, ["python"])
    home = tmp_path / "home"
    reg = home / ".claude" / "sessions"
    reg.mkdir(parents=True)
    (reg / "100.json").write_text(
        '{"pid": 100, "sessionId": "sess-stale", "procStart": "999"}'
    )
    monkeypatch.setenv("HOME", str(home))
    rows = [r.split("\t") for r in wg.pageinfo(str(tmp_path), ["201 2010"])]
    assert rows[0][4] == "", "the claude ancestor is found; its session is not guessed"


@pytest.mark.parametrize(
    "argv",
    [
        # Attached short option: a separate-token scrubber misses this form.
        ["curl", "-ualice:private-password", "https://example.com/big.whl"],
        # Credential inside a single shell string: not separate argv tokens.
        ["bash", "-c", "curl -u alice:private-password https://example.com/big.whl"],
        ["bash", "-c", "pip install https://user:hunter2pass@example.com/big.whl"],
        ["python", "-m", "pip", "install", "--token=supersecretvalue", "x" * 400],
        ["bash", "-c", "echo line\n" * 3000],
    ],
)
def test_pageinfo_never_emits_the_writers_command_line(tmp_path, argv):
    """A page names a process, never its arguments: no credential form --
    attached option, shell string, URL password, labelled flag -- and no
    unbounded/multiline argument reaches the row at all. There is no
    scrubber to fail open: the argv is simply not output."""
    _cfake(tmp_path, 201, b"bash", 1, 2010)
    _cmdline_of(tmp_path, 201, argv)
    rows = [r.split("\t") for r in wg.pageinfo(str(tmp_path), ["201 2010"])]
    assert rows == [["201", "2010", "-", "-", ""]]
    joined = "\t".join(rows[0])
    for secret in ("private-password", "alice", "hunter2pass", "supersecretvalue", "echo"):
        assert secret not in joined


def test_pageinfo_empty_writer_cmdline_keeps_every_field(tmp_path, monkeypatch):
    """The writer's cmdline is empty/unreadable but its ancestry is not:
    every field still lands in its own column (no placeholder command line
    shifting the claude pid/session), now that the row carries no command
    line at all."""
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    _cfake(tmp_path, 100, b"claude", 1, 500)
    _cfake(tmp_path, 201, b"python", 100, 2010)
    _cmdline_of(tmp_path, 100, ["claude", "--session-id", "22222222-2222-4222-8222-222222222222"])
    # 201 has no cmdline file at all.
    rows = [r.split("\t") for r in wg.pageinfo(str(tmp_path), ["201 2010"])]
    assert rows == [["201", "2010", "100", "500", "22222222-2222-4222-8222-222222222222"]]


def test_pageinfo_walks_through_the_comm_status_fallback(tmp_path):
    """No stat records (the runaway tests' fake holders): comm and PPid from
    status, through the same handle, still walk to the claude ancestor."""
    for pid, comm, ppid, argv in (
        (100, "claude", 1, ["claude", "--session-id", "33333333-3333-4333-8333-333333333333"]),
        (201, "python", 100, ["python", "-m", "pip", "install", "bigwheel"]),
    ):
        d = tmp_path / str(pid)
        d.mkdir()
        (d / "comm").write_text(comm + "\n")
        (d / "status").write_text(f"Name:\t{comm}\nPPid:\t{ppid}\n")
        _cmdline_of(tmp_path, pid, argv)
    rows = [r.split("\t") for r in wg.pageinfo(str(tmp_path), ["201 -"])]
    assert rows == [["201", "?", "100", "?", "33333333-3333-4333-8333-333333333333"]]


def test_pageinfo_takes_only_a_session_identifier_from_argv(tmp_path, monkeypatch):
    """--resume/-r also take free text: argument text is never returned as a
    session, and nothing after `--` is read, whatever form it has."""
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    _cfake(tmp_path, 100, b"claude", 1, 500)
    _cfake(tmp_path, 201, b"python", 100, 2010)
    _cmdline_of(tmp_path, 201, ["python"])

    def session() -> str:
        return wg.pageinfo(str(tmp_path), ["201 2010"])[0].split("\t")[4]

    _cmdline_of(tmp_path, 100, ["claude", "--resume", "secret prompt text"])
    assert session() == ""
    _cmdline_of(tmp_path, 100, ["claude", "-r", "a/big.whl"])
    assert session() == ""
    _cmdline_of(tmp_path, 100, ["claude", "--", "--resume=55555555-5555-4555-8555-555555555555"])
    assert session() == ""
    _cmdline_of(tmp_path, 100, ["claude", "--resume=55555555-5555-4555-8555-555555555555"])
    assert session() == "55555555-5555-4555-8555-555555555555"


def test_pageinfo_a_recycled_pid_shows_no_other_processs_ancestry(tmp_path):
    _cfake(tmp_path, 201, b"python", 1, 2010)
    _cmdline_of(tmp_path, 201, ["python", "-m", "pip"])
    rows = [r.split("\t") for r in wg.pageinfo(str(tmp_path), ["201 9999"])]
    assert rows == [["201", "9999", "-", "-", ""]]


def test_chain_says_gone_when_the_process_itself_exits_mid_walk(tmp_path, monkeypatch):
    """Its own re-read after the parent was read finds it gone: gone, not
    unknown (unknown would veto the whole response)."""
    _cfake(tmp_path, 100, b"claude", 1, 500)
    _cfake(tmp_path, 200, b"bash", 100, 2000)
    real = wg._stat_fields
    calls = []

    def exits(dfd):
        calls.append(dfd)
        return None if len(calls) == 3 else real(dfd)

    monkeypatch.setattr(wg, "_stat_fields", exits)
    assert _chain(tmp_path, "200 2000")[0][1] == "gone"
