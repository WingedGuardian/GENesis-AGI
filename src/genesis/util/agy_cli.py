"""The one place Genesis code starts the Antigravity CLI (#2802).

One headless run, locked down: a fresh scratch workspace, an allow-listed
environment, a settings file that denies files, shell and downloads, a
``PreToolUse`` hook that allows two tools and denies every other by name, and a
workspace MCP server that offers only those two. Where a user manager answers,
the run is in a transient scope of its own, killed whole when the run ends.
The run answers with one JSON object matching a schema, or with a named
outcome the caller falls back on.

Nothing else under ``src/genesis`` may name the binary: a test scans for it,
so a second launch site cannot appear without the lock-down above.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shlex
import shutil
import signal
import sys
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path

from genesis.util.proc_kill import (
    ProcessCleanupUncertain,
    kill_process_group,
    reap_bounded,
    spawn_owned,
)
from genesis.util.tmp import big_tmp_dir

logger = logging.getLogger(__name__)

_AGY_BIN = "agy"

#: The CLI's own bound on one run. Reason: the run holds the inbox item's
#: completion under the monitor's check lock and has no other watchdog; a
#: measured run takes under a minute, several page fetches included.
PRINT_TIMEOUT_S = 240
#: How long past its own bound the run may live before the group is killed.
KILL_GRACE_S = 30
#: One argument may not exceed 131,071 bytes on Linux (measured: one byte more
#: fails with E2BIG), and the prompt is one argument. Refuse well before it.
MAX_PROMPT_BYTES = 120_000
#: Bound on each short helper run (``--version``, the hook self-test, the
#: account check, removing the run's saved copy), which do no model work; the
#: slowest measured took 2.7 s.
HELPER_TIMEOUT_S = 15
#: The run's output is kept up to this size. A real run's stream is tens of
#: kilobytes (tool outputs are clipped at the fetch tool's own limit); beyond
#: this the run is stopped rather than held in the server's memory.
MAX_STREAM_BYTES = 16 * 1024 * 1024
#: The run's transient scope is named with this and a random hex id. Not the
#: hostmetrics job prefix: those scopes are counted as admitted jobs.
SCOPE_PREFIX = "genesis-agy-"
#: The run's scope description, which systemd logs when the scope starts.
SCOPE_DESCRIPTION = "Genesis second opinion"
#: Bound on killing the run's scope through the user manager (a local D-Bus
#: round trip, two when the scope is already gone).
SCOPE_KILL_BOUND_S = 2
#: The conversation id is looked for in this much of the stream and no more. It
#: is in the first record (measured on 1.6.2); a stream that has not named it by
#: then is not read for it again, so each byte is parsed for it at most once.
ID_SCAN_BYTES = 1024 * 1024
#: The cleanup after the run: killing its scope, reaping the CLI and removing
#: its saved copy of the run. It runs after the step, outside the step's bound,
#: within this bound of its own, all of it included (spec AM-21). Removing the
#: copy measured 1 to 3 s.
CLEANUP_BOUND_S = 10
#: Once the CLI has exited, the rest of its output gets this long to arrive.
#: What it wrote before exiting is already in the pipe and is read at once; a
#: wait past this means a child of the run kept the pipe open, not more output.
DRAIN_S = 2
#: How often the run checks whether the CLI has exited.
EXIT_POLL_S = 0.1
#: The reap of a killed process. One still there this long after SIGKILL is
#: stuck in the kernel, and waiting longer would not change that.
REAP_BOUND_S = 3
#: The whole step, helpers included, ends within the run's own bound plus the
#: kill grace (spec D6), so it never holds the item longer than a run could;
#: the run's cleanup may then add up to CLEANUP_BOUND_S (AM-21).
STEP_BOUND_S = PRINT_TIMEOUT_S + KILL_GRACE_S

SUCCESS = "success"
BINARY_MISSING = "binary missing"
UNQUALIFIED_VERSION = "unqualified agy version"
VERSION_UNREADABLE = "version unreadable"
SELF_TEST_FAILED = "allow-list self-test failed"
SERVER_NAME_TAKEN = "server name taken"
PROMPT_TOO_LARGE = "prompt too large for the CLI"
NOT_SIGNED_IN = "not signed in"
ACCOUNT_CHECK_FAILED = "account check failed"
PRINT_TIMEOUT = "print timeout"
EMPTY_RESPONSE = "empty response"
TOOL_DENIED = "a tool call was denied"
INVALID_OUTPUT = "invalid output"
HARD_KILL = "hard kill"
FAILED = "failed"

# D26: the names a run may inherit. Never a copy of the server's environment.
_INHERITED = frozenset(
    {
        "HOME", "PATH", "USER", "LOGNAME", "LANG", "LC_ALL", "TZ", "XDG_RUNTIME_DIR",
        "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
        "SSL_CERT_FILE",
    }
)  # fmt: skip
# The CLI signs in from a service only when it believes it runs over SSH; any
# value works, and these are documentation addresses.
_SSH_CONNECTION = "192.0.2.1 0 192.0.2.2 0"

# D28: passed with --settings, never saved. It outranks the user's own settings.
_LOCK = {
    "toolPermission": "request-review",
    "agentMode": "",
    "allowNonWorkspaceAccess": False,
    "permissions": {
        "allow": [],  # filled with the two MCP tools below
        "deny": ["command(*)", "read_file(*)", "write_file(*)", "execute_url(*)", "download_url(*)"],
    },
}  # fmt: skip


@dataclass(frozen=True)
class ToolUse:
    """One fetch or search the run made: the tool, and its URL or query."""

    tool: str
    target: str


@dataclass(frozen=True)
class AgyResult:
    outcome: str
    #: The structured answer; set only when ``outcome`` is ``SUCCESS``.
    output: dict | None = None
    tools: tuple[ToolUse, ...] = ()
    #: For a failed run: the exit code and the CLI's own short error, bounded.
    #: Never stderr, which can name the account.
    detail: str = ""
    #: The CLI's id for the run's conversation, when its stream named one.
    conversation_id: str = ""


def agy_path() -> str | None:
    """The CLI's absolute path, or None when it is not installed."""
    found = shutil.which(_AGY_BIN)
    return os.path.realpath(found) if found else None


def server_name_taken() -> bool:
    """Whether the user's own MCP config already defines the run's server name.

    A user-level server of that name would be the one the hook lets through.
    An unreadable config is treated as taken: the run cannot tell.
    """
    from genesis.inbox.agy_tool_allowlist import SERVER

    config = Path.home() / ".gemini" / "config" / "mcp_config.json"
    try:
        servers = json.loads(config.read_text(encoding="utf-8")).get("mcpServers") or {}
        return SERVER in servers
    except (FileNotFoundError, NotADirectoryError):
        return False
    # Anything else, an unsearchable folder or a file that is not UTF-8 JSON
    # included, is "cannot tell": never an exception out of run() (AM-32).
    except (OSError, ValueError, AttributeError, TypeError, RecursionError):
        return True


def child_env(tmp_dir: Path) -> dict[str, str]:
    """The whole environment of a run (D26)."""
    env = {key: value for key, value in os.environ.items() if key in _INHERITED}
    env.update(
        GENESIS_CC_SESSION="1",
        SSH_CONNECTION=_SSH_CONNECTION,
        AGY_CLI_DISABLE_AUTO_UPDATE="true",
        TMPDIR=str(tmp_dir),
    )
    return env


def argv(path: str, prompt: str, model: str, schema_file: Path, lock_file: Path) -> list[str]:
    """D25's command."""
    return [
        path,
        "-p", prompt,
        "--output-format", "stream-json",
        "--json-schema", str(schema_file),
        "--model", model,
        "--print-timeout", f"{PRINT_TIMEOUT_S // 60}m",
        "--settings", str(lock_file),
    ]  # fmt: skip


def hook_command(interpreter: str) -> str:
    """The hook's command line, as the CLI reads it from ``hooks.json``."""
    return f"{interpreter} -P -m genesis.inbox.agy_tool_allowlist"


def write_workspace(root: Path, schema: dict, interpreter: str) -> tuple[Path, Path, Path]:
    """Fill a fresh workspace; returns (schema file, lock file, tmp dir)."""
    from genesis.inbox.agy_tool_allowlist import SERVER, TOOLS

    agents, tmp_dir = root / ".agents", root / "tmp"
    agents.mkdir()
    tmp_dir.mkdir()
    hook = hook_command(interpreter)
    (agents / "hooks.json").write_text(
        json.dumps(
            {
                "second-opinion": {
                    "PreToolUse": [
                        {
                            "matcher": "*",
                            "hooks": [{"type": "command", "command": hook, "timeout": 30}],
                        }
                    ]
                }
            }
        ),
        encoding="utf-8",
    )
    (agents / "mcp_config.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    SERVER: {
                        "command": interpreter,
                        "args": ["-P", "-m", "genesis.mcp.web_only"],
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    lock = json.loads(json.dumps(_LOCK))
    lock["permissions"]["allow"] = [f"mcp({SERVER}/{tool})" for tool in sorted(TOOLS)]
    lock_file, schema_file = root / "lock.json", root / "schema.json"
    lock_file.write_text(json.dumps(lock), encoding="utf-8")
    schema_file.write_text(json.dumps(schema), encoding="utf-8")
    return schema_file, lock_file, tmp_dir


async def _helper(args: list[str], env: dict[str, str], cwd: Path) -> tuple[int | None, str, str]:
    """A short run with no model work: (exit code or None, stdout, stderr)."""
    try:
        # Owned from the moment it exists, as the run is: a helper runs outside
        # the run's scope, so a cancel during its start must drain its group,
        # within the helper's own reap bound (AM-31), not spawn_owned's 30 s.
        proc = await spawn_owned(
            *args,
            confirm_timeout_s=REAP_BOUND_S,
            cwd=cwd,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
    except ProcessCleanupUncertain as exc:
        logger.warning(
            "Antigravity CLI helper's process group was not confirmed gone; a child may remain"
        )
        if exc.process is not None:
            kill_process_group(exc.process)
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            raise asyncio.CancelledError from exc
        return None, "", ""
    except OSError:
        return None, "", ""
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=HELPER_TIMEOUT_S)
        return proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")
    except TimeoutError:
        return None, "", ""
    finally:
        kill_process_group(proc)
        await reap_bounded(proc, REAP_BOUND_S)


async def agy_version(path: str, env: dict[str, str], cwd: Path) -> str | None:
    """The installed version (a whole ``N.N.N`` word), or None when unreadable."""
    code, out, _ = await _helper([path, "--version"], env, cwd)
    if code != 0:
        return None
    words = [w for w in out.split() if all(part.isdigit() for part in w.split("."))]
    return next((w for w in words if w.count(".") == 2), None)


async def self_test(interpreter: str, env: dict[str, str], cwd: Path) -> bool:
    """The hook's own check, run from the very command line the CLI is given.

    A path the CLI would split differently (a space, a quote) fails here, not
    silently in the run, where the CLI treats a hook that cannot start as allow.
    """
    command = hook_command(interpreter)
    if shlex.quote(interpreter) != interpreter:
        return False
    code, out, _ = await _helper([*shlex.split(command), "--self-test"], env, cwd)
    return code == 0 and out.strip() == "ok"


async def account_problem(path: str, env: dict[str, str], cwd: Path) -> str | None:
    """None when the account answers; else why not, without a model run.

    A signed-out print run waits a minute for a browser sign-in before it
    fails (measured), under the monitor's check lock; ``usage`` fails at once
    (about a second) and costs no quota.
    """
    code, _, err = await _helper([path, "usage"], env, cwd)
    if code == 0:
        return None
    return NOT_SIGNED_IN if "sign in" in err.lower() else ACCOUNT_CHECK_FAILED


async def run(
    prompt: str,
    *,
    model: str,
    version: str,
    schema: dict,
    interpreter: str | None = None,
) -> AgyResult:
    """One locked-down run. Never raises for a failed run: the outcome says why.

    ``version`` is the version the lock, the hook and the native test were
    qualified on; any other installed version is not run. ``interpreter`` is
    the Python the hook and the MCP server start with (this process's own by
    default).
    """
    interpreter = interpreter or sys.executable
    path = agy_path()
    if path is None:
        return AgyResult(BINARY_MISSING)
    try:
        size = len(prompt.encode("utf-8"))
    except UnicodeEncodeError:
        return AgyResult(FAILED, detail="the prompt cannot be encoded as an argument")
    if size >= MAX_PROMPT_BYTES:
        return AgyResult(PROMPT_TOO_LARGE)
    if server_name_taken():
        return AgyResult(SERVER_NAME_TAKEN)
    try:
        root = Path(tempfile.mkdtemp(prefix="second-opinion-", dir=big_tmp_dir()))
    except OSError as exc:
        return AgyResult(FAILED, detail=f"no scratch workspace ({type(exc).__name__})")
    cleanups: list[asyncio.Future] = []
    bound = asyncio.timeout(STEP_BOUND_S)
    try:
        async with bound:
            return await _step(
                path, prompt, model, version, schema, interpreter, root, cleanups, bound
            )
    except TimeoutError:
        if not bound.expired():
            raise
        return AgyResult(HARD_KILL, detail=f"the step outlived {STEP_BOUND_S} s")
    finally:
        # The run's cleanup is awaited here, outside the step's bound: a run
        # that ended inside the bound keeps its outcome wherever the deadline
        # lands (D31), and the cleanup has a bound of its own (AM-21).
        try:
            await _owned(cleanups)
        finally:
            # After the run's processes: the workspace held the prompt's
            # schema and the run's temp files only.
            shutil.rmtree(root, ignore_errors=True)


async def _step(
    path, prompt, model, version, schema, interpreter, root: Path, cleanups, bound
) -> AgyResult:
    try:
        schema_file, lock_file, tmp_dir = write_workspace(root, schema, interpreter)
    except OSError as exc:
        return AgyResult(FAILED, detail=f"no scratch workspace ({type(exc).__name__})")
    env = child_env(tmp_dir)
    installed = await agy_version(path, env, root)
    if installed is None:
        return AgyResult(VERSION_UNREADABLE)
    if installed != version:
        return AgyResult(UNQUALIFIED_VERSION, detail=f"installed {installed}")
    if shlex.quote(interpreter) != interpreter:
        return AgyResult(SELF_TEST_FAILED, detail="the interpreter path needs quoting")
    if not await self_test(interpreter, env, root):
        return AgyResult(SELF_TEST_FAILED)
    if problem := await account_problem(path, env, root):
        return AgyResult(problem)
    args, unit = await _scoped(argv(path, prompt, model, schema_file, lock_file), env)
    return await _run(args, env, root, path, unit, cleanups, bound)


async def forget(path: str, env: dict[str, str], cwd: Path, conversation_id: str) -> bool:
    """Remove the copy the CLI keeps of one run: its saved conversation and its
    transcripts, which hold the whole prompt (the owner's note, the facts and
    the pages). Only that run's, by its id: the same folders hold the owner's
    own conversations. The CLI's ``conversations clean`` removes the saved
    conversation and its summary row but leaves the transcripts (measured),
    so their folder is removed here.
    """
    try:
        if str(uuid.UUID(conversation_id)) != conversation_id:
            return False
    except ValueError:
        return False
    brain = Path(env.get("HOME") or Path.home()) / ".gemini" / "antigravity-cli" / "brain"
    folder = brain / conversation_id
    try:
        if (
            folder.is_dir()
            and not folder.is_symlink()
            and folder.parent.resolve() == brain.resolve()
        ):
            shutil.rmtree(folder, ignore_errors=True)
    except OSError:  # an unsearchable folder: the CLI's own clean still runs
        pass
    code, _, _ = await _helper([path, "conversations", "clean", "--yes", conversation_id], env, cwd)
    try:
        return code == 0 and not folder.is_dir()
    except OSError:
        return False  # cannot confirm the transcripts are gone


_warned_unscoped = False


async def _scope_available(env: dict[str, str]) -> bool:
    """Whether the run can start in a transient scope of its own.

    The probe Claude sessions use decides whether a user manager answers and
    accepts the same caps (cached for the server's lifetime once it does).
    systemd-run also needs ``XDG_RUNTIME_DIR`` in the run's own environment,
    which D26 passes on when the server has it: without it systemd-run cannot
    reach the manager (measured: "Failed to connect to bus").
    """
    global _warned_unscoped  # noqa: PLW0603
    from genesis.cc.invoker import _get_scope_args

    if env.get("XDG_RUNTIME_DIR") and await _get_scope_args():
        return True
    if not _warned_unscoped:
        _warned_unscoped = True
        logger.warning(
            "Antigravity CLI runs without a scope of their own (no reachable user manager): "
            "only the process-group kill ends a run, so a child that leaves the group can outlive it"
        )
    return False


async def _scoped(args: list[str], env: dict[str, str]) -> tuple[list[str], str]:
    """The command under a named transient scope, and the scope's unit name;
    the command unchanged and no name where no scope can be used.

    The scope carries the caps Claude sessions run under. Its name lets the
    whole scope be killed when the run ends: a child the CLI leaves in a
    session of its own, or that double-forks away from it, is still in the
    scope. systemd-run execs the command, so the CLI keeps the leader's pid,
    group and session, and its stdout is the run's pipe.
    """
    if not await _scope_available(env):
        return args, ""
    from genesis.cc.invoker import _SCOPE_PROPERTIES
    from genesis.hostmetrics.run import scope_argv

    unit = f"{SCOPE_PREFIX}{uuid.uuid4().hex}"
    # The builder asks systemd-run about an option each time: a process, so
    # not on the event loop.
    scoped = await asyncio.to_thread(scope_argv, unit, list(_SCOPE_PROPERTIES), "app.slice", *args)
    # systemd takes the command line as the scope's description and writes it
    # to the journal when the scope starts; the prompt is on that command line,
    # so the scope gets a fixed description instead (measured on systemd 255).
    scoped.insert(scoped.index("--"), f"--description={SCOPE_DESCRIPTION}")
    return scoped, unit


def _kill_scope(unit: str) -> bool:
    """Send SIGKILL to every process in the run's scope; True when the user
    manager accepted the signal (or the scope is already gone)."""
    from genesis.hostmetrics.run import _signal_scope

    return _signal_scope(unit, signal.SIGKILL)


async def _read_output(proc, out: bytearray, seen: dict) -> AgyResult | None:
    """Read the run's output into ``out`` as it arrives, until it closes; an
    ``AgyResult`` when it grows past MAX_STREAM_BYTES. The conversation id is
    looked for as it arrives, so it is known however the run ends; only the
    complete lines that arrived since the last chunk are parsed for it."""
    while chunk := await proc.stdout.read(65536):
        out += chunk
        if (
            not seen["conversation"]
            and seen["scanned"] < ID_SCAN_BYTES
            and (newline := chunk.rfind(b"\n")) >= 0
        ):
            end = len(out) - len(chunk) + newline + 1
            seen["conversation"] = _conversation_in(bytes(out[seen["scanned"] : end]))
            seen["scanned"] = end
        if len(out) > MAX_STREAM_BYTES:
            return AgyResult(
                FAILED, detail="output too large", conversation_id=seen["conversation"]
            )
    return None


async def _exited(proc) -> int:
    """The CLI's exit code once it has exited. An asyncio ``Process.wait()``
    already pending when the process exits resolves only after every pipe has
    closed (CPython 3.12 ``base_subprocess``), so a child holding the output
    would hold it too; the transport sets ``returncode`` when the process
    itself exits."""
    while proc.returncode is None:
        await asyncio.sleep(EXIT_POLL_S)
    return proc.returncode


async def _run(
    args: list[str],
    env: dict[str, str],
    cwd: Path,
    path: str,
    unit: str,
    cleanups: list,
    bound: asyncio.Timeout | None = None,
) -> AgyResult:
    try:
        # Owned from the moment of creation: a cancel arriving while the
        # process is created waits for its group to be killed.
        proc = await spawn_owned(
            *args,
            cwd=cwd,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            # Dropped: it can name the account, and nothing here needs it.
            stderr=asyncio.subprocess.DEVNULL,
            # Its own group, so the MCP server and hook children die with it.
            start_new_session=True,
        )
    except BaseException as exc:
        if unit:  # whatever was started is in the scope: it is ended by name
            cleanups.append(asyncio.ensure_future(_cleanup(None, unit, path, env, cwd, "")))
        if not isinstance(exc, (OSError, ProcessCleanupUncertain)):
            raise
        if isinstance(exc, ProcessCleanupUncertain) and exc.process is not None and not unit:
            kill_process_group(exc.process)
        # spawn_owned reports a cancel that landed during creation this way when
        # it could not confirm the group gone; the pass is still cancelled (D6).
        task = asyncio.current_task()
        if isinstance(exc, ProcessCleanupUncertain) and task is not None and task.cancelling():
            raise asyncio.CancelledError from exc
        logger.warning("Antigravity CLI could not be started (%s)", type(exc).__name__)
        return AgyResult(FAILED)
    seen = {"conversation": "", "scanned": 0}
    out = bytearray()
    reader = asyncio.ensure_future(_read_output(proc, out, seen))
    exited = asyncio.ensure_future(_exited(proc))
    try:
        # Bounded by the step's deadline in ``run``. The run ends when the CLI
        # exits, not when its output closes: a child that kept the pipe must not
        # turn a finished run into a hard kill (D31), so the rest of the output
        # gets DRAIN_S, then the group and scope kills end that child.
        await asyncio.wait({reader, exited}, return_when=asyncio.FIRST_COMPLETED)
        if not reader.done():
            # The drain ends before the step's bound, so a finished run is never
            # returned as a hard kill because a child held the pipe.
            drain = DRAIN_S
            if bound is not None and bound.when() is not None:
                drain = max(
                    0.0, min(drain, bound.when() - asyncio.get_running_loop().time() - 0.05)
                )
            await asyncio.wait({reader}, timeout=drain)
        if reader.done():
            try:
                too_large = reader.result()
            except Exception as exc:  # a pipe that failed mid-read: the run failed, not run()
                return AgyResult(
                    FAILED,
                    detail=f"output unreadable ({type(exc).__name__})",
                    conversation_id=seen["conversation"],
                )
            if too_large is not None:
                return too_large
        await exited
    finally:
        for pending in (reader, exited):
            pending.cancel()
        scanned = seen["scanned"]
        # On every way out, cancellation included, and with no await before
        # the cleanup is owned (a cancel arriving at one would skip it): the
        # group is killed now; the scope kill, the reap and the removal of the
        # CLI's saved copy (AM-18) run in a task ``run`` waits for. Where the
        # run is scoped no child of it outlives it (D27): the scope holds every
        # one of them; unscoped, only the group kill applies (AM-31).
        kill_process_group(proc)
        if not seen["conversation"] and scanned < ID_SCAN_BYTES:
            seen["conversation"] = _conversation_in(bytes(out[scanned:ID_SCAN_BYTES]))
        cleanups.append(
            asyncio.ensure_future(_cleanup(proc, unit, path, env, cwd, seen["conversation"]))
        )
    return read_stream(out.decode("utf-8", "replace"), proc.returncode)


async def _owned(tasks: list[asyncio.Future]) -> None:
    """Wait for every task to finish, however often the caller is cancelled
    meanwhile; then deliver the cancellation."""
    interrupted = False
    for task in tasks:
        while not task.done():
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                interrupted = True
    if interrupted:
        raise asyncio.CancelledError


async def _cleanup(
    proc, unit: str, path: str, env: dict[str, str], cwd: Path, conversation_id: str
) -> None:
    """Kill the run's scope, reap the CLI and remove its saved copy of the run,
    all within ``CLEANUP_BOUND_S``; say so when something may remain."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + CLEANUP_BOUND_S
    try:
        if unit:
            try:
                async with asyncio.timeout(SCOPE_KILL_BOUND_S):
                    ended = await asyncio.to_thread(_kill_scope, unit)
            except TimeoutError:  # the reap and the removal still run
                ended = False
            if not ended:
                logger.warning("Antigravity CLI run's scope was not killed; a child may remain")
        if proc is not None:
            await reap_bounded(proc, REAP_BOUND_S)
        if not conversation_id:
            return
        # The clean helper reaps its own process for up to REAP_BOUND_S after
        # this bound stops it, so the bound ends that much early.
        stop = deadline - REAP_BOUND_S
        if loop.time() >= stop:
            raise TimeoutError
        async with asyncio.timeout_at(stop):
            if not await forget(path, env, cwd, conversation_id):
                logger.warning("Antigravity CLI saved copy of a run was not removed")
    except Exception as exc:
        logger.warning(
            "Antigravity CLI run not fully cleaned up (%s); its saved copy may remain",
            type(exc).__name__,
            exc_info=True,
        )


def _conversation_in(data: bytes) -> str:
    """The conversation id from the first record in ``data`` that names one.
    A cut line is not JSON, so it is passed over."""
    for line in data.split(b"\n"):
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(event, dict):
            continue
        body = event.get(event.get("event")) if isinstance(event.get("event"), str) else None
        for holder in (event, body if isinstance(body, dict) else {}):
            found = holder.get("conversation_id")
            if isinstance(found, str) and found:
                return found
    return ""


def read_stream(text: str, code: int | None) -> AgyResult:
    """The outcome of a finished run, from its stream and exit code (D31)."""
    result: dict = {}
    steps: dict[object, dict] = {}
    conversation = ""
    # Records end at a newline only: a line or paragraph separator inside a
    # JSON string is part of its record.
    for line in text.split("\n"):
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if not isinstance(event, dict):
            continue
        body = event.get(event.get("event")) if isinstance(event.get("event"), str) else None
        if not isinstance(body, dict):
            continue
        if isinstance(event.get("conversation_id"), str):
            conversation = event["conversation_id"]
        if isinstance(body.get("conversation_id"), str) and body["conversation_id"]:
            conversation = body["conversation_id"]
        if event["event"] == "result":
            result = body
        elif event["event"] == "step_update" and body.get("step_type") == "tool":
            steps[body.get("step_index")] = body
    tools = _tools(steps)
    known = {"tools": tools, "conversation_id": conversation}
    said = " ".join(str(result.get(k) or "") for k in ("finished_reason", "error")).strip()
    detail = f"exit {code}" + (f": {said[:200]}" if said else "")
    if code == 3:
        return AgyResult(PRINT_TIMEOUT, detail=detail, **known)
    if code == 1 and "authenticat" in str(result.get("error") or "").lower():
        return AgyResult(NOT_SIGNED_IN, detail=detail, **known)
    if code != 0 or result.get("status") != "SUCCESS":
        return AgyResult(FAILED, detail=detail, **known)
    if result.get("denied_actions"):
        return AgyResult(TOOL_DENIED, **known)
    output = result.get("structured_output")
    if output is None:
        return AgyResult(EMPTY_RESPONSE, **known)
    if not isinstance(output, dict):
        return AgyResult(INVALID_OUTPUT, **known)
    return AgyResult(SUCCESS, output, **known)


def _tools(steps: dict[object, dict]) -> tuple[ToolUse, ...]:
    """The fetches and searches that ran, in step order: tool name and URL or query."""
    from genesis.inbox.agy_tool_allowlist import SERVER, TOOLS

    used = []
    for _, step in sorted(steps.items(), key=lambda kv: kv[0] if isinstance(kv[0], int) else 0):
        info = step.get("tool_info")
        params = info.get("parameters") if isinstance(info, dict) else None
        if step.get("state") != "DONE" or not isinstance(params, dict):
            continue
        tool, call = params.get("ToolName"), params.get("Arguments")
        if (
            params.get("ServerName") != SERVER
            or not isinstance(tool, str)
            or tool not in TOOLS
            or not isinstance(call, dict)
        ):
            continue
        if tool == "web_search":
            targets = [call.get("query")]
        else:
            # As the fetch tool chooses (web_only.web_fetch): ``urls`` when
            # given, else ``url``; blanks dropped; at most ten.
            urls, url = call.get("urls"), call.get("url")
            chosen = urls if isinstance(urls, list) and urls else ([url] if url else [])
            targets = [u for u in chosen if isinstance(u, str) and u.strip()][:10]
        used += [ToolUse(tool, t) for t in targets if isinstance(t, str) and t]
    return tuple(used)
