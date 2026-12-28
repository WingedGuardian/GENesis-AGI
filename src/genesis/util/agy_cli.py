"""The one place Genesis code starts the Antigravity CLI (#2802).

One headless run, locked down: a fresh scratch workspace, an allow-listed
environment, a settings file that denies files, shell and downloads, a
``PreToolUse`` hook that allows two tools and denies every other by name, and a
workspace MCP server that offers only those two. The run answers with one JSON
object matching a schema, or with a named outcome the caller falls back on.

Nothing else under ``src/genesis`` may name the binary: a test scans for it,
so a second launch site cannot appear without the lock-down above.
"""

from __future__ import annotations

import asyncio
import contextlib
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

from genesis.util.proc_kill import kill_process_group, reap_bounded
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
#: How often the run's process tree is sampled while it runs, so a child that
#: outlives the CLI (one that started its own session) is still known.
TREE_SAMPLE_S = 1.0
#: The conversation id is looked for in this much of the stream and no more. It
#: is in the first record (measured on 1.6.2); a stream that has not named it by
#: then is not read for it again, so each byte is parsed for it at most once.
ID_SCAN_BYTES = 1024 * 1024
#: The cleanup after the run: reaping the killed CLI and removing its saved copy
#: of the run. After the step bound or a cancellation it runs past the deadline,
#: so it has a bound of its own (spec AM-21). Removing the copy measured 1 to 3 s.
CLEANUP_BOUND_S = 10
#: Of that, the reap. A process still there this long after SIGKILL is stuck in
#: the kernel, and waiting longer would not change that.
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
    if not config.exists():
        return False
    try:
        servers = json.loads(config.read_text(encoding="utf-8")).get("mcpServers") or {}
        return SERVER in servers
    except (OSError, ValueError, AttributeError, TypeError):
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
        proc = await asyncio.create_subprocess_exec(
            *args,
            cwd=cwd,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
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
    if len(prompt.encode("utf-8")) >= MAX_PROMPT_BYTES:
        return AgyResult(PROMPT_TOO_LARGE)
    if server_name_taken():
        return AgyResult(SERVER_NAME_TAKEN)
    try:
        root = Path(tempfile.mkdtemp(prefix="second-opinion-", dir=big_tmp_dir()))
    except OSError as exc:
        return AgyResult(FAILED, detail=f"no scratch workspace ({type(exc).__name__})")
    bound = asyncio.timeout(STEP_BOUND_S)
    try:
        async with bound:
            return await _step(path, prompt, model, version, schema, interpreter, root)
    except TimeoutError:
        if not bound.expired():
            raise
        return AgyResult(HARD_KILL, detail=f"the step outlived {STEP_BOUND_S} s")
    finally:
        # The workspace held the prompt's schema and the run's temp files only.
        shutil.rmtree(root, ignore_errors=True)


async def _step(path, prompt, model, version, schema, interpreter, root: Path) -> AgyResult:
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
    return await _run(argv(path, prompt, model, schema_file, lock_file), env, root, path)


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
    if folder.is_dir() and not folder.is_symlink() and folder.parent.resolve() == brain.resolve():
        shutil.rmtree(folder, ignore_errors=True)
    code, _, _ = await _helper([path, "conversations", "clean", "--yes", conversation_id], env, cwd)
    return code == 0 and not folder.is_dir()


def _stat(pid: int) -> tuple[int, str] | None:
    """(parent pid, start time) of a live process, or None."""
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return int(fields[1]), fields[19]
    except (OSError, IndexError, ValueError):
        return None


def descendants(pid: int) -> list[tuple[int, str]]:
    """Every live descendant of ``pid``, with its start time, from the parent
    links in /proc. Taken while the CLI is alive: a child that started its own
    session (as the YouTube downloader does) is outside the CLI's process
    group but still its descendant until the CLI dies. Nothing for a pid of 1
    or less: every process descends from 1, and a mocked process reports 1."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        return []
    children: dict[int, list[int]] = {}
    for entry in Path("/proc").iterdir():
        if entry.name.isdigit() and (info := _stat(int(entry.name))):
            children.setdefault(info[0], []).append(int(entry.name))
    found, todo = [], list(children.get(pid, []))
    while todo:
        child = todo.pop()
        if info := _stat(child):
            found.append((child, info[1]))
            todo += children.get(child, [])
    return found


def kill_survivors(tree: list[tuple[int, str]]) -> int:
    """SIGKILL each recorded process still running, matched by pid and start
    time so a reused pid is never hit."""
    killed = 0
    for pid, started in tree:
        if pid <= 1 or pid == os.getpid():
            continue
        info = _stat(pid)
        if info and info[1] == started:
            with contextlib.suppress(OSError):
                os.kill(pid, signal.SIGKILL)
                killed += 1
    if killed:
        logger.warning("Antigravity CLI left %d process(es) outside its group; killed", killed)
    return killed


async def _run(args: list[str], env: dict[str, str], cwd: Path, path: str) -> AgyResult:
    try:
        proc = await asyncio.create_subprocess_exec(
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
    except OSError as exc:
        logger.warning("Antigravity CLI could not be started (%s)", type(exc).__name__)
        return AgyResult(FAILED)
    seen = {"conversation": ""}
    tree: dict[int, str] = {}
    sampler = asyncio.create_task(_sample_tree(proc, tree))
    out = bytearray()
    scanned = 0
    try:
        # Bounded by the step's deadline in ``run``. Read as it arrives, so the
        # conversation id is known however the run ends. Only the complete
        # lines that arrived since the last chunk are looked at for it.
        while chunk := await proc.stdout.read(65536):
            out += chunk
            if (
                not seen["conversation"]
                and scanned < ID_SCAN_BYTES
                and (newline := chunk.rfind(b"\n")) >= 0
            ):
                end = len(out) - len(chunk) + newline + 1
                seen["conversation"] = _conversation_in(bytes(out[scanned:end]))
                scanned = end
            if len(out) > MAX_STREAM_BYTES:
                return AgyResult(
                    FAILED, detail="output too large", conversation_id=seen["conversation"]
                )
        await proc.wait()
    finally:
        # On every way out, cancellation included: no CLI or MCP child may
        # outlive the pass (D27), and the CLI's saved copy of the run goes
        # (AM-18). The tree was sampled while the CLI was alive, because a
        # child in its own session is outside the group and, once the CLI is
        # gone, no longer findable through it.
        sampler.cancel()
        if proc.returncode is None:
            _add_tree(proc.pid, tree)
        kill_process_group(proc)
        kill_survivors(list(tree.items()))
        # After the kills: nothing read here may stop them.
        if not seen["conversation"] and scanned < ID_SCAN_BYTES:
            seen["conversation"] = _conversation_in(bytes(out[scanned:ID_SCAN_BYTES]))
        await asyncio.wait({sampler})
        if not sampler.cancelled() and sampler.exception():
            logger.warning(
                "Antigravity CLI process sampler failed (%s)", type(sampler.exception()).__name__
            )
        # Its own task: the step's deadline (or a cancel) arriving now must not
        # cut it short. It ends within its own bound (AM-21); then the
        # cancellation goes on.
        cleanup = asyncio.ensure_future(_cleanup(proc, path, env, cwd, seen["conversation"]))
        interrupted = False
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                interrupted = True  # a second cancel waits too: no cleanup left unowned
        if interrupted:
            raise asyncio.CancelledError
    return read_stream(out.decode("utf-8", "replace"), proc.returncode)


async def _cleanup(proc, path: str, env: dict[str, str], cwd: Path, conversation_id: str) -> None:
    """Reap the killed CLI and remove its saved copy of the run, within
    ``CLEANUP_BOUND_S``; say so when the copy may remain."""
    try:
        async with asyncio.timeout(CLEANUP_BOUND_S):
            await reap_bounded(proc, REAP_BOUND_S)
            if conversation_id and not await forget(path, env, cwd, conversation_id):
                logger.warning("Antigravity CLI saved copy of a run was not removed")
    except Exception as exc:
        logger.warning(
            "Antigravity CLI run not fully cleaned up (%s); its saved copy may remain",
            type(exc).__name__,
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


def _add_tree(pid: int, tree: dict[int, str]) -> None:
    # No /proc to read: the group kill still runs.
    with contextlib.suppress(OSError):
        tree.update(descendants(pid))


async def _sample_tree(proc, tree: dict[int, str]) -> None:
    """Record the CLI's descendants every ``TREE_SAMPLE_S`` while it runs. A
    child that leaves the group and is started after the last sample before
    the CLI exits is never seen, so it can outlive the run. The walk of /proc
    runs in a thread: it took 43 ms on a busy box, too long for the loop."""
    while proc.returncode is None:
        with contextlib.suppress(OSError):
            tree.update(await asyncio.to_thread(descendants, proc.pid))
        await asyncio.sleep(TREE_SAMPLE_S)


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
