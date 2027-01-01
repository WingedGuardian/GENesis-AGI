"""What this machine runs and holds that origin/main does not (the dashboard's
deployed-state card).

One reading, from local state only: no fetch, no network, no LLM, nothing a
session has to write first. Every value comes from the readers the deploy path
itself uses, so the card cannot disagree with them:

- the serving commit and whether the server is in step with the checkout:
  ``scripts/deploy_code_only.sh status`` (its ``serving:`` line, read by the
  engine's own ``parse_serving``, and its ``bracket:`` token, which exists only
  when the runtime files the server booted from are the ones the checkout holds);
- the live candidates: the engine's ``scripts/deploy_candidates list --json``
  (deploy health's validating reader);
- uncommitted edits and the host Guardian: deploy health's own collectors.

Each part is ``None`` with a ``*_reason`` when it could not be read, never a
silent empty or zero.

The reading is one moment. Its parts are read over 2-3 s, so ``collect`` reads
the reading's ``identity`` (the refs, the server's invocation, an update's files,
the manifest and the host's state file) before and after: equal, the reading is
``settled`` under that identity; unequal, it is read once more; still unequal, it
is kept with ``settled`` False and every fact the move could change reads unknown
("the checkout moved while it was read"). ``settled`` is None when the identity
could not be read. The status script's HEAD is also compared with the checkout's
own, so the server's step is never judged against a commit the rows do not show. ``verdicts`` turns the reading into one verdict per card
row, ``ok`` only for a state the reading established, and the page renders those
verdicts and nothing else, so every green is decided (and tested) here. The scope
is the deploy checkout (``genesis.env.repo_root()``). Nothing here writes, except
that ``git merge-tree --write-tree`` stores unreachable objects that gc removes,
as deploy health's own squash check does.
"""

from __future__ import annotations

import importlib
import logging
import math
import re
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from genesis.observability.git_health import _run_git

# By its full name: the snapshots package re-exports a FUNCTION called
# deploy_health, which `from ... import deploy_health` would bind instead.
dh = importlib.import_module("genesis.observability.snapshots.deploy_health")

logger = logging.getLogger(__name__)

_BASE_REF = "refs/remotes/origin/main"
_LIVE_REF = "refs/heads/live"
_MAIN_REF = "refs/heads/main"
#: Present on an install with a host Guardian; without it the gateway state the
#: host collector reads is never written, and "no data" means "none here".
_GUARDIAN_CONFIG = "guardian_remote.yaml"
#: `deploy_code_only.sh status` took 1.0 s on an idle box (MEASURED 2026-12-30);
#: 20 s keeps a dashboard request bounded with room for a loaded one. A timeout
#: reads as "unknown", never as in step.
_STATUS_TIMEOUT_S = 20.0
#: The reasons `deploy_code_only.sh status` withholds its bracket token for an
#: ESTABLISHED difference (scripts/lib/deploy_status.sh, BRACKET_WHY). Its other
#: reasons are inputs it could not read: those leave the step unknown. Runtime
#: edits are judged from the script's own `runtime-edits:` field instead, which
#: tells "unreadable" apart from a list of edited files.
_OUT_OF_STEP = (
    "HEAD's runtime files differ",
    "since the boot, HEAD has held other runtime files",
)
#: Git plumbing, bounded like deploy health's (genesis.observability.git_health).
_GIT_TIMEOUT_S = 10
_FIELD = "\x1f"
#: Bounds each identity read, as the watchdog bounds its systemctl reads: a
#: wedged git or systemd must not hold the dashboard's one-reading lock for long.
_IDENTITY_TIMEOUT_S = 5
#: The identity covers the checkout, its refs, the server, the manifest and the
#: host's report, so the words name none of them in particular.
MOVED = "what this card describes changed while it was read"
UNCHECKED = "not checked for changes while it was read"


def collect(repo: Path, genesis_home: Path) -> dict:
    """The full reading (see the module docstring). Never raises."""
    try:
        for _attempt in range(2):
            before = identity(repo, genesis_home)
            reading = _collect(repo, genesis_home)
            after = identity(repo, genesis_home)
            if before is None or after is None:
                reading.update(identity=None, settled=None)
                break
            if before == after:
                reading.update(identity=after, settled=True)
                break
        else:
            reading.update(identity=after, settled=False)
            _mark_moved(reading)
        reading["verdict"] = verdicts(reading)
        reading["facts"] = facts(reading)
        return reading
    except Exception as exc:
        logger.warning("deployed_state: collector failed", exc_info=True)
        return {"error": f"collector failed: {type(exc).__name__}"}


# --- the reading's identity ----------------------------------------------------


def _server_invocation() -> str | None:
    """genesis-server's InvocationID (empty while it is not running), or None when
    systemd cannot be asked."""
    import subprocess

    from genesis.util.systemd import systemctl_env

    try:
        proc = subprocess.run(
            ["systemctl", "--user", "show", "genesis-server", "-p", "InvocationID", "--value"],
            capture_output=True,
            text=True,
            timeout=_IDENTITY_TIMEOUT_S,
            env=systemctl_env(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout.strip() if proc.returncode == 0 else None


def _manifest_path() -> Path:
    """The deploy manifest, where the engine reads it (``$HOME/.genesis``)."""
    return Path.home() / ".genesis" / "deploy_manifest.json"


def _stat(path: Path) -> tuple[int, int] | None:
    """(mtime_ns, size), None for a missing file; any other failure raises."""
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return st.st_mtime_ns, st.st_size


def identity(repo: Path, genesis_home: Path) -> tuple | None:
    """What a reading describes, read cheaply: HEAD; origin/main, live and local
    main; genesis-server's invocation; whether an update's state files exist; and
    the stat of the deploy manifest and of the host's state file. None when any
    part cannot be read: such an identity vouches for nothing. Worktree edits are
    not in it (a reading of them is bounded by the route's TTL alone)."""
    # Each part stops the read when it fails: a wedged git must not also cost
    # the systemd probe's bound while the route's lock is held.
    rc, head, _ = _run_git(repo, "rev-parse", "HEAD", timeout=_IDENTITY_TIMEOUT_S)
    if rc != 0:
        return None
    rc_refs, refs, _ = _run_git(
        repo,
        "for-each-ref",
        "--format=%(refname) %(objectname)",
        _BASE_REF,
        _LIVE_REF,
        _MAIN_REF,
        timeout=_IDENTITY_TIMEOUT_S,
    )
    if rc_refs != 0:
        return None
    invocation = _server_invocation()
    if invocation is None:
        return None
    try:
        files = (
            _stat(_manifest_path()),
            _stat(genesis_home / dh._HOST_STATE_FILE),
            *((genesis_home / name).exists() for name in ("update_state.json", "update_in_progress.pid")),
        )
    except OSError:
        return None
    return (head.strip(), refs.strip(), invocation, files)


def _mark_moved(reading: dict) -> None:
    """The identity moved in both attempts: every fact that depends on HEAD, a ref,
    the manifest or the host's report is unknown, with why."""
    serving, checkout, live = reading["serving"], reading["checkout"], reading["live"]
    serving.update(commit=None, in_step=None, not_in_step_because=MOVED)
    reading["dirty"] = {"status": "unknown", "reason": MOVED}
    checkout.update(behind=None, ahead=None, counts_reason=MOVED)
    if checkout.get("main_vs_origin") is not None:
        checkout["main_vs_origin"] = {"behind": None, "ahead": None}
    reading.update(not_on_main=None, not_on_main_reason=MOVED, running_reason=None)
    live.update(
        branch_tip=None, branch_tip_reason=MOVED, listed=None, held_unlisted=None, reason=MOVED
    )
    if (reading.get("host_guardian") or {}).get("status") != "not_installed":
        reading["host_guardian"] = {"status": "unknown", "reason": MOVED}


@dataclass(frozen=True)
class GitRead:
    """One git read, three ways: ``value`` (its output) when git answered;
    ``absent`` when git said, by the exit code it documents for it, that the thing
    is not there; otherwise ``failed`` says why. A failed read is unknown at every
    call site, never folded into "not there"."""

    value: str | None = None
    failed: str | None = None

    @property
    def absent(self) -> bool:
        return self.value is None and self.failed is None


def _git(repo: Path, *args: str, absent_rc: tuple[int, ...] = ()) -> GitRead:
    """``absent_rc``: the exit codes git documents as "not there" for this command
    (1 for ``rev-parse -q --verify`` and ``symbolic-ref -q``). Any other non-zero
    exit, the runner's -1 timeout and -2 exec failure included, is a failure."""
    rc, out, _ = _run_git(repo, *args, timeout=_GIT_TIMEOUT_S)
    if rc == 0:
        return GitRead(value=out)
    if rc in absent_rc:
        return GitRead()
    what = {-1: f"timed out after {_GIT_TIMEOUT_S}s", -2: "could not run"}.get(rc, f"exited {rc}")
    return GitRead(failed=f"git {args[0]} {what}")


def _rev(repo: Path, ref: str) -> GitRead:
    got = _git(repo, "rev-parse", "-q", "--verify", f"{ref}^{{commit}}", absent_rc=(1,))
    if got.value is None:
        return got
    sha = got.value.strip()
    return GitRead(value=sha) if dh._FULL_SHA.match(sha) else GitRead(failed="git rev-parse printed no commit id")


def _collect(repo: Path, genesis_home: Path) -> dict:
    now = datetime.now(UTC)
    core = _engine_core(repo)
    serving = _serving(repo, core)
    checkout = _checkout(repo, now)
    # The status script judged the server against the HEAD it read; a step with
    # that commit says nothing about another one the checkout holds now.
    if serving.get("in_step") is not None and serving.get("head") != checkout.get("head"):
        serving["in_step"] = None
        serving["not_in_step_because"] = (
            MOVED
            if serving.get("head") and checkout.get("head")
            else "the status script's HEAD and the checkout's cannot be compared"
        )
    engine = dh._observe_engine(repo, dh._CHEAP_TIMEOUT_S)
    live = _live(repo, engine, checkout)
    labels, fallback = _labels(repo, engine)
    reading: dict = {
        "read_at": now.isoformat(),
        "serving": serving,
        "checkout": checkout,
        "live": live,
        "dirty": dh.collect_main_checkout_dirty(repo),
        "host_guardian": _host_guardian(repo, genesis_home, checkout),
    }
    reading.update(
        _not_on_main(repo, serving.get("commit"), labels, fallback, core.IDENTITY_EMAIL)
    )
    return reading


# --- the server ----------------------------------------------------------------


def _engine_core(repo: Path):
    """The checkout's own scripts/deploy_candidates_core.py, loaded afresh by path
    (the engine's parse_serving, never a copy of it). Registered in sys.modules
    only while it executes: its dataclasses look their module up there."""
    import importlib.util

    name = "_deployed_state_engine_core"
    spec = importlib.util.spec_from_file_location(
        name, repo / "scripts" / "deploy_candidates_core.py"
    )
    if spec is None or spec.loader is None:
        raise ImportError("the engine core cannot be loaded")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(name, None)
    return module


def _serving(repo: Path, core) -> dict:
    """The commit genesis-server booted from, and whether it runs what the
    checkout holds, as `deploy_code_only.sh status` reports them."""
    script = repo / "scripts" / "deploy_code_only.sh"
    got = dh._run_probe(["bash", str(script), "status"], _STATUS_TIMEOUT_S)
    if got is None:
        return {
            "commit": None,
            "in_step": None,
            "reason": "deploy_code_only.sh status did not answer",
        }
    rc, out = got
    commit, serving_why = core.parse_serving(out, rc)
    fields = {}
    for line in out.splitlines():
        key, sep, value = line.partition(": ")
        if sep and key in ("head", "server-state", "bracket", "runtime-edits"):
            fields[key] = value.strip()
    detail = [ln.strip() for ln in out.splitlines() if ln.startswith("  ") and ln.strip()]
    bracket = fields.get("bracket", "")
    why = bracket[len("unknown (") : -1] if bracket.startswith("unknown (") else ""
    edits = fields.get("runtime-edits")
    if commit is None or edits == "unreadable":
        in_step = None
    elif edits not in (None, "none"):
        in_step = False  # edited files the server has not loaded from a commit
        why = f"uncommitted runtime edits: {edits}"
    elif bracket.startswith("b1-"):
        in_step = True
    else:
        in_step = False if why.startswith(_OUT_OF_STEP) else None
    return {
        "commit": commit,
        "reason": None if commit else (serving_why or why),
        "head": fields.get("head"),
        "server_state": fields.get("server-state"),
        "in_step": in_step,
        "not_in_step_because": why or None,
        "detail": detail,
    }


# --- the checkout ------------------------------------------------------------------


def _counts(repo: Path, left: str, right: str) -> tuple[int | None, int | None, str | None]:
    """(behind, ahead) of ``right`` against ``left``, and why they are unknown."""
    got = _git(repo, "rev-list", "--left-right", "--count", f"{left}...{right}")
    try:
        behind, ahead = (int(n) for n in (got.value or "").split())
    except ValueError:
        return None, None, got.failed or "git rev-list printed no counts"
    return behind, ahead, None


def _bare_url(url: str) -> str:
    """A remote URL as FETCH_HEAD writes it: no credentials, no trailing slash or
    ``.git`` (git writes origin's ``…/repo.git`` as ``…/repo``: MEASURED 2026-12-30)."""
    url = re.sub(r"^([a-z][a-z0-9+.-]*://)[^/@]*@", r"\1", url.strip(), flags=re.IGNORECASE)
    url = url.rstrip("/")
    return url[: -len(".git")] if url.endswith(".git") else url


def _origin_read_at(repo: Path) -> float | None:
    """When origin/main was last read, as a lower bound: the newest of the
    tracking ref's last move (its reflog) and this checkout's FETCH_HEAD, when
    that file records a fetch of origin's main (another remote's main is not a
    read of origin's). A fetch that changes nothing leaves no reflog entry
    (MEASURED 2026-12-30), and FETCH_HEAD is per worktree, so either alone can
    read old."""
    times: list[float] = []
    out = _git(repo, "log", "-g", "-1", "--date=unix", "--format=%gd", _BASE_REF).value
    matched = re.search(r"@\{(\d+)\}", out or "")
    if matched:
        times.append(float(matched.group(1)))
    git_dir = _git(repo, "rev-parse", "--absolute-git-dir").value
    url = _git(repo, "remote", "get-url", "origin").value
    if git_dir and url:
        fetch_head = Path(git_dir.strip()) / "FETCH_HEAD"
        wanted = f"branch 'main' of {_bare_url(url)}"
        try:
            lines = fetch_head.read_text(errors="replace").splitlines()
            if any(_bare_url(line.split("\t")[-1]) == wanted for line in lines):
                times.append(fetch_head.stat().st_mtime)
        except OSError:
            pass
    return max(times) if times else None


def _checkout(repo: Path, now: datetime) -> dict:
    # rc 1: a detached HEAD, no branch. Any other failure: the branch is unknown.
    branch = _git(repo, "symbolic-ref", "-q", "--short", "HEAD", absent_rc=(1,))
    head = _rev(repo, "HEAD").value
    origin_read = _rev(repo, _BASE_REF)
    origin = origin_read.value
    if origin:
        behind, ahead, counts_reason = _counts(repo, _BASE_REF, "HEAD")
    else:
        behind = ahead = None
        counts_reason = (
            f"origin/main is unreadable ({origin_read.failed})"
            if origin_read.failed
            else "origin/main does not resolve here"
        )
    read_at = _origin_read_at(repo)
    out: dict = {
        "branch": branch.value.strip() if branch.value else None,
        "branch_reason": f"the checkout's branch is unreadable ({branch.failed})"
        if branch.failed
        else None,
        "head": head,
        "origin_main": origin,
        "behind": behind,
        "ahead": ahead,
        "counts_reason": counts_reason,
        "origin_read_at": (
            datetime.fromtimestamp(read_at, UTC).isoformat() if read_at is not None else None
        ),
        # The read time is a lower bound, so this age is an upper bound: round up.
        "origin_read_age_s": math.ceil(now.timestamp() - read_at) if read_at is not None else None,
    }
    unread = {"behind": None, "ahead": None}
    if branch.failed:
        out["main_vs_origin"] = unread  # on live or not is unknown
        out["counts_reason"] = out["counts_reason"] or out["branch_reason"]
    elif out["branch"] == "live" and origin:
        main = _rev(repo, _MAIN_REF)
        if main.failed:
            out["main_vs_origin"] = unread
            out["counts_reason"] = out["counts_reason"] or f"local main is unreadable ({main.failed})"
        elif main.value:
            behind_m, ahead_m, why = _counts(repo, _BASE_REF, _MAIN_REF)
            out["main_vs_origin"] = {"behind": behind_m, "ahead": ahead_m}
            out["counts_reason"] = out["counts_reason"] or why
    return out


# --- live candidates ----------------------------------------------------------


def _content_in_main(repo: Path, head: str, origin_tree: str | None) -> bool | None:
    """Whether merging ``head`` into origin/main changes nothing: a squash-merged
    candidate's commits look local by id until the next rebuild retires them."""
    if not origin_tree:
        return None
    rc, out, _ = _run_git(
        repo, "merge-tree", "--write-tree", "--no-messages", _BASE_REF, head, timeout=_GIT_TIMEOUT_S
    )
    if rc == 1:
        return False  # conflicts: certainly not already in main
    if rc != 0:
        return None
    return out.splitlines()[0].strip() == origin_tree if out.strip() else None


def _usable(hold: dict) -> bool:
    """A hold the engine attributed to one candidate at one pinned head. A rebuild
    merge with no ``Candidate:`` line is reported as branch "?"."""
    head = hold.get("head")
    return hold["branch"] != "?" and isinstance(head, str) and bool(dh._FULL_SHA.match(head))


def _live(repo: Path, engine: dict | None, checkout: dict) -> dict:
    tip = _rev(repo, _LIVE_REF)
    origin = checkout.get("origin_main")
    in_origin = None
    if tip.value and origin:
        rc, _, _ = _run_git(
            repo, "merge-base", "--is-ancestor", tip.value, origin, timeout=_GIT_TIMEOUT_S
        )
        in_origin = {0: True, 1: False}.get(rc)
    out: dict = {
        "branch_tip": tip.value,
        "branch_tip_reason": f"the live branch is unreadable ({tip.failed})" if tip.failed else None,
        # None: the checkout's branch is unreadable, so whether it is live is too.
        "checked_out": None if checkout.get("branch_reason") else checkout.get("branch") == "live",
        "branch_in_origin_main": in_origin,
    }
    if engine is None:
        out.update(
            manifest=None,
            listed=None,
            held_unlisted=None,
            reason="the engine (deploy_candidates list --json) did not answer",
        )
        return out
    state = engine["manifest"]["state"]
    if state not in _MANIFEST_READ:
        # The engine lists [] for a manifest it could not read ("error") or that
        # names another repository ("foreign"): nothing is listed as read, and
        # no hold can be judged no longer listed.
        out.update(
            manifest=state,
            listed=None,
            held_unlisted=None,
            reason=engine["manifest"].get("reason") or f"the deploy manifest is unreadable ({state})",
        )
        return out
    holds = engine["live"].get("holds")
    # None: the engine could not read what `live` holds; unknown, never "none".
    # A candidate is held only at its pinned head: re-pinned since the rebuild,
    # live still holds the old one (deploy health compares the same pairs). A
    # hold with no usable head leaves its branch's candidate unknown; a hold with
    # no branch ("?") could be any candidate, or one no longer listed.
    held = set() if holds is None else {(h["branch"], h["head"]) for h in holds if _usable(h)}
    unsure = set() if holds is None else {h["branch"] for h in holds if not _usable(h)}

    def is_held(c: dict) -> bool | None:
        if holds is None:
            return None
        if (c["branch"], c["head"]) in held:
            return True
        return None if "?" in unsure or c["branch"] in unsure else False

    listed_names = {c["branch"] for c in engine["listed"]}
    origin_tree = _git(repo, "rev-parse", f"{_BASE_REF}^{{tree}}").value
    origin_tree = origin_tree.strip() if origin_tree else None
    out["manifest"] = engine["manifest"]["state"]
    out["listed"] = [
        {
            "branch": c["branch"],
            "pr": c.get("pr"),
            "head": c["head"],
            "held": is_held(c),
            "content_in_main": _content_in_main(repo, c["head"], origin_tree),
        }
        for c in engine["listed"]
    ]
    out["held_unlisted"] = (
        None
        if holds is None or "?" in unsure
        else sorted({h["branch"] for h in holds} - listed_names)
    )
    out["reason"] = engine["live"].get("reason") or engine["manifest"].get("reason")
    return out


def _labels(repo: Path, engine: dict | None) -> tuple[dict[str, list[str]], str]:
    """commit id -> the candidates `live` holds that carry it ("<branch> (PR #n)"),
    and the label for a commit no candidate carries: "local commit" only when the
    engine said what `live` holds and every hold's commits were listed."""
    if engine is None:
        return {}, "unlabelled (the engine did not answer)"
    holds = engine["live"].get("holds")
    if holds is None:
        return {}, "unlabelled (what live holds is unreadable)"
    # A PR only for the head the manifest pins: re-pinned since the rebuild, live
    # still holds the old head, which is the branch's but not that PR's.
    prs = {(c["branch"], c["head"]): c.get("pr") for c in engine["listed"]}
    labels: dict[str, list[str]] = {}
    unread: list[str] = []
    for hold in holds:
        branch, head = hold["branch"], hold.get("head")
        out = None
        if head and dh._FULL_SHA.match(str(head)):
            out = _git(repo, "rev-list", f"{_BASE_REF}..{head}").value
        if out is None:
            unread.append(branch)
            continue
        pr = prs.get((branch, head))
        label = f"{branch} (PR #{pr})" if pr else branch
        for sha in out.split():
            labels.setdefault(sha, []).append(label)
    if unread:
        names = ", ".join(f"{b}'s" for b in sorted(set(unread)))
        return labels, f"unlabelled ({names} commits unreadable)"
    return labels, "local commit"


# --- commits not on origin/main ---------------------------------------------------


def _log(repo: Path, rng: str) -> list[tuple[str, str, str]] | None:
    out = _git(repo, "log", f"--format=%H{_FIELD}%ce{_FIELD}%s", rng).value
    if out is None:
        return None
    rows = []
    for line in out.splitlines():
        parts = line.split(_FIELD, 2)
        if len(parts) == 3:
            rows.append((parts[0], parts[1], parts[2]))
    return rows


def _not_on_main(
    repo: Path,
    serving: str | None,
    labels: dict[str, list[str]],
    fallback: str,
    rebuild_email: str,
) -> dict:
    """Every commit the checkout holds or the server runs that origin/main does
    not, newest first, each marked on disk, running or both. Whole: the count is
    exact and the list is never cut."""
    origin = _rev(repo, _BASE_REF)
    if origin.failed:
        return {"not_on_main": None, "not_on_main_reason": f"origin/main is unreadable ({origin.failed})"}
    if origin.absent:
        return {"not_on_main": None, "not_on_main_reason": "origin/main does not resolve here"}
    disk = _log(repo, f"{_BASE_REF}..HEAD")
    if disk is None:
        return {"not_on_main": None, "not_on_main_reason": "git log origin/main..HEAD failed"}
    running: list[tuple[str, str, str]] = []
    running_reason = None
    found = _rev(repo, serving) if serving else None
    if found is not None and found.value:
        read = _log(repo, f"{_BASE_REF}..{serving}")
        if read is None:
            running_reason = "git log origin/main..<serving commit> failed"
        running = read or []
    elif found is not None and found.failed:
        running_reason = f"whether this checkout has the serving commit is unreadable ({found.failed})"
    elif found is not None:
        running_reason = "the serving commit is not in this checkout"
    else:
        running_reason = "the serving commit is unknown"
    on_disk = {sha for sha, _, _ in disk}
    in_server = {sha for sha, _, _ in running}
    rows = []
    for sha, email, subject in disk + [r for r in running if r[0] not in on_disk]:
        if running_reason:  # on disk; whether the server runs it is unread
            where = "disk_running_unread"
        else:
            where = (
                "both"
                if sha in on_disk and sha in in_server
                else ("disk" if sha in on_disk else "running")
            )
        sources = labels.get(sha) or (
            ["live rebuild merge"] if email == rebuild_email else [fallback]
        )
        rows.append({"sha": sha, "subject": subject, "where": where, "sources": sources})
    return {"not_on_main": rows, "not_on_main_reason": None, "running_reason": running_reason}


# --- host Guardian ------------------------------------------------------------------


def _host_guardian(repo: Path, genesis_home: Path, checkout: dict) -> dict:
    if not (genesis_home / _GUARDIAN_CONFIG).exists():
        return {"status": "not_installed"}
    if checkout.get("branch_reason"):  # which base to compare up to is unknown
        return {"status": "unknown", "reason": checkout["branch_reason"]}
    upto = dh._live_base(repo) if checkout.get("branch") == "live" else "HEAD"
    return dh.collect_host_gateway(repo, genesis_home / dh._HOST_STATE_FILE, upto=upto)


# --- the verdict per row ------------------------------------------------------------------

OK, ATTENTION, UNKNOWN = "ok", "attention", "unknown"
_MANIFEST_READ = ("ok", "absent")


def verdicts(reading: dict) -> dict[str, str]:
    """One verdict per card row: ``ok`` only for a state this reading established,
    ``attention`` for a difference it found, ``unknown`` for anything it could not
    read. A difference outranks an unknown: rows that hold one are listed either way."""
    serving = reading.get("serving") or {}
    checkout = reading.get("checkout") or {}
    live = reading.get("live") or {}
    rows = reading.get("not_on_main")

    server = {True: OK, False: ATTENTION}.get(serving.get("in_step"), UNKNOWN)

    if rows:
        not_on_main = ATTENTION
    elif rows is None or reading.get("running_reason"):
        not_on_main = UNKNOWN
    else:
        not_on_main = OK

    behind = checkout.get("behind")
    versus_main = checkout.get("main_vs_origin")
    if behind or (versus_main and (versus_main.get("behind") or versus_main.get("ahead"))):
        behind_v = ATTENTION
    elif behind is None or (
        versus_main is not None and None in (versus_main.get("behind"), versus_main.get("ahead"))
    ):
        behind_v = UNKNOWN
    else:
        behind_v = OK

    listed, unlisted = live.get("listed"), live.get("held_unlisted")
    tip, checked = live.get("branch_tip"), live.get("checked_out")
    leftover = tip is not None and checked is False
    # A live ref that could not be read, or a branch that could not be: unknown.
    leftover_unknown = bool(live.get("branch_tip_reason")) or (tip is not None and checked is None)
    if listed or unlisted or (leftover and live.get("branch_in_origin_main") is False):
        live_v = ATTENTION
    elif (
        listed is None
        or unlisted is None
        or live.get("manifest") not in _MANIFEST_READ
        or leftover_unknown
        or (leftover and live.get("branch_in_origin_main") is None)
    ):
        live_v = UNKNOWN
    else:
        live_v = OK

    dirty = {"clean": OK, "dirty": ATTENTION}.get((reading.get("dirty") or {}).get("status"), UNKNOWN)
    host = {"ok": OK, "not_installed": OK, "drift": ATTENTION}.get(
        (reading.get("host_guardian") or {}).get("status"), UNKNOWN
    )
    return {
        "server": server,
        "not_on_main": not_on_main,
        "behind": behind_v,
        "live": live_v,
        "dirty": dirty,
        "host_guardian": host,
    }


# --- what the card says: every count and its words, computed once ----------------------


def _count(n: int | None, unknown: int | None, reason: str | None = None) -> dict:
    """A count as its known part ``n`` (None: nothing is known) and its unknown
    remainder: 0 when ``n`` is exact, a number when the remainder's size is known,
    None when it is not."""
    return {"n": n, "unknown": unknown, "reason": reason}


def _say(fact: dict, unit: str, unread: str = "the rest unread") -> str:
    """The one rule for showing a count: a bare number only when nothing is
    unknown, "?" when nothing is known, otherwise the remainder is named."""
    n, rest = fact["n"], fact["unknown"]
    if n is None:
        return f"? {unit}"
    if rest == 0:
        return f"{n} {unit}"
    if rest is None:
        return f"{n} {unit} read ({unread})" if n == 0 else f"≥{n} {unit} ({unread})"
    return f"{n} {unit}, {rest} unknown"


def _num(value: int | None) -> str:
    return "?" if value is None else str(value)


_DIRTY_UNREAD = ("unknown", "deploying", "not_deploy_root")
_HOST_WORDS = {
    "ok": "in step",
    "drift": "behind (a full update installs it)",
    "not_installed": "none on this install",
    "no_data": "not read",
    "unknown_commit": "commit unknown here",
    "unknown": "not read",
}


def facts(reading: dict) -> dict:
    """Every count and tri-state the card and the overview show, with the words
    they show, computed once from the reading. The words are fixed text and
    numbers; only ``reason`` carries the reading's own text (``summary`` drops it)."""
    serving = reading.get("serving") or {}
    checkout = reading.get("checkout") or {}
    live = reading.get("live") or {}
    dirty = reading.get("dirty") or {}
    host = reading.get("host_guardian") or {}
    rows = reading.get("not_on_main")

    in_step, known = serving.get("in_step"), serving.get("commit") is not None
    # Uncommitted runtime edits establish only that the checkout holds files no
    # commit does; a server restarted since may be running them.
    edited = in_step is False and (serving.get("not_in_step_because") or "").startswith(
        "uncommitted runtime edits"
    )
    # The status script's detour: HEAD held other runtime files since the boot,
    # which the server imports lazily and MAY run; HEAD's own may equal the boot's.
    detour = in_step is False and (serving.get("not_in_step_because") or "").startswith(_OUT_OF_STEP[1])
    server = {
        "in_step": in_step,
        "commit_known": known,
        "reason": serving.get("not_in_step_because") or serving.get("reason"),
        "words": "the checkout has uncommitted runtime edits"
        if edited
        else "may run runtime files HEAD held since the boot (restart first)"
        if detour
        else {True: "runs what the checkout holds", False: "does not run what the checkout holds"}.get(
            in_step, "step unknown" if known else "commit unknown"
        ),
    }
    server_line = (
        "Server: the checkout has uncommitted runtime edits"
        if edited
        else "Server may run runtime files HEAD held since the boot"
        if detour
        else {True: "Server in step", False: "Server not in step with the checkout"}.get(
            in_step, "Server step unknown" if known else "Server commit unknown"
        )
    )

    running_reason = reading.get("running_reason")
    if rows is None:
        not_on_main, running_only = _count(None, None, reading.get("not_on_main_reason")), None
    elif running_reason:  # the disk side is exact, the running side unread
        not_on_main, running_only = _count(len(rows), None, f"running side unread: {running_reason}"), None
    else:
        not_on_main = _count(len(rows), 0)
        running_only = sum(1 for r in rows if r.get("where") == "running")
    not_on_main["running_only"] = running_only
    not_on_main["words"] = _say(not_on_main, "commit(s)", "running side unread") + (
        f", {running_only} only in the running server" if running_only else ""
    )
    if not_on_main["n"] == 0 and not_on_main["unknown"] is None:
        nom_line = "0 commit(s) on disk not on origin/main (running side unread)"
    elif not_on_main["n"] is not None and not_on_main["unknown"] is None:
        nom_line = f"≥{not_on_main['n']} commit(s) not on origin/main (running side unread)"
    else:
        nom_line = f"{_say(not_on_main, 'commit(s)')} not on origin/main"

    def scalar(value: int | None) -> dict:
        return _count(value, 0 if value is not None else None)

    behind, ahead = scalar(checkout.get("behind")), scalar(checkout.get("ahead"))
    versus = checkout.get("main_vs_origin")
    if behind["n"] is None or (versus is not None and None in (versus.get("behind"), versus.get("ahead"))):
        behind["reason"] = ahead["reason"] = checkout.get("counts_reason")
    behind["main_vs_origin"] = (
        None if versus is None else {"behind": versus.get("behind"), "ahead": versus.get("ahead")}
    )
    behind["words"] = _say(behind, "commit(s)") + (
        ""
        if versus is None
        else f" · local main: {_num(versus.get('ahead'))} ahead, {_num(versus.get('behind'))} behind"
    )

    listed_rows = live.get("listed")
    if listed_rows is None:
        listed, held = _count(None, None, live.get("reason")), _count(None, None, live.get("reason"))
    else:
        states = [c.get("held") for c in listed_rows]
        known_states = [s for s in states if s is not None]
        listed = _count(len(listed_rows), 0)
        held = _count(
            sum(known_states) if known_states or not listed_rows else None,
            states.count(None),
            live.get("reason") if None in states else None,
        )
    unlisted_names = live.get("held_unlisted")
    held_unlisted = _count(
        None if unlisted_names is None else len(unlisted_names),
        None if unlisted_names is None else 0,
    )
    parts = [_say(listed, "listed"), _say(held, "on live")]
    if listed_rows is not None and unlisted_names is None:
        parts.append("? held but no longer listed")
    elif unlisted_names:
        parts.append(f"{len(unlisted_names)} held but no longer listed")
    tip, checked = live.get("branch_tip"), live.get("checked_out")
    note, exists = None, tip is not None
    if live.get("branch_tip_reason"):
        note, exists = "whether a live branch exists is unknown", None
    elif tip is not None and checked is None:
        note = "a live branch exists; whether it is checked out is unknown"
    elif tip is not None and checked is False:
        note = "a live branch exists but is not checked out" + {
            True: " (already in origin/main)",
            None: " (whether origin/main has it is unknown)",
        }.get(live.get("branch_in_origin_main"), "")
    live_fact = {
        "branch_exists": exists,
        "checked_out": checked,
        "reason": live.get("branch_tip_reason") or live.get("reason"),
        "words": ", ".join(parts) + (f" · {note}" if note else ""),
    }

    status = dirty.get("status")
    omitted = dirty.get("paths_omitted")
    if status == "clean":
        # Untracked files are not checked (deploy health's predicate drops them).
        edits, edits_line = _count(0, 0), None
        edits["words"] = "no tracked edits"
    elif status == "dirty" and isinstance(dirty.get("count"), int):
        edits = _count(dirty["count"], 0)
        edits["words"] = f"{dirty['count']} tracked file(s)"
        edits_line = f"{dirty['count']} edited file(s)"
    else:  # deploy health's count is exact only for clean and dirty
        word = status if status in _DIRTY_UNREAD else "unread"
        edits, edits_line = _count(None, None, dirty.get("reason") or word), "edits ?"
        edits["words"] = f"? tracked file(s) ({word})"
    edits["status"] = status if status in ("clean", "dirty", *_DIRTY_UNREAD) else None
    # The card names at most deploy health's display budget of files.
    edits["omitted_words"] = (
        f"and {omitted} more" if status == "dirty" and isinstance(omitted, int) and omitted > 0 else None
    )

    age = checkout.get("origin_read_age_s")
    origin_read = {
        "at_least_as_recent_as": checkout.get("origin_read_at"),
        "age_s_at_most": age,
        # Relative to the reading, whose own time the page shows: an "ago" fixed
        # at read time would read fresher than it is on a reading kept or shown later.
        "words": "origin/main read time unknown"
        if age is None
        else f"origin/main read at most {math.ceil(age / 60)} min before this reading",
    }

    host_status = host.get("status")
    host_words = _HOST_WORDS.get(host_status, "?")
    age_h = host.get("age_hours")
    if host_status in ("ok", "drift", "unknown_commit"):  # judged from the host's report
        host_words += (
            " (host report age unknown)"
            if not isinstance(age_h, (int, float)) or age_h < 0
            else f" (host report {age_h:g} h before this reading)"
        )
    line = [server_line, nom_line, _say(behind, "behind")]
    if edits_line:
        line.append(edits_line)
    line.append(origin_read["words"])
    return {
        "server": server,
        "not_on_main": not_on_main,
        "behind": behind,
        "ahead": ahead,
        "checkout": {"on_live": None if checkout.get("branch_reason") else checkout.get("branch") == "live"},
        "listed": listed,
        "held": held,
        "held_unlisted": held_unlisted,
        "live": live_fact,
        "dirty": edits,
        "host_guardian": {
            "status": host_status if host_status in _HOST_WORDS else None,
            "reason": host.get("reason"),
            "report_age_h": age_h if host_status in ("ok", "drift", "unknown_commit") and isinstance(age_h, (int, float)) and age_h >= 0 else None,
            "words": host_words,
        },
        "origin_read": origin_read,
        "reading": {
            "settled": reading.get("settled"),
            "words": {True: None, False: MOVED}.get(reading.get("settled"), UNCHECKED),
        },
        "line": " · ".join(line),
    }


# --- what any caller may read ----------------------------------------------------------


#: The summary is the facts block and the verdicts, nothing else: every word in
#: it is fixed text or a number, and ``reason`` (the reading's own text) is
#: dropped, so commit subjects, branch names, file names and the status script's
#: text never leave through it; a key added to the reading later stays out.
def summary(reading: dict) -> dict:
    if "error" in reading:
        return {"error": reading["error"], "detail_hidden": True}
    counts = {
        key: {**value, "reason": None} if isinstance(value, dict) and "reason" in value else value
        for key, value in facts(reading).items()
    }
    return {
        "read_at": reading.get("read_at"),
        "facts": counts,
        # Fixed words per row (ok / attention / unknown), never free text.
        "verdict": verdicts(reading),
        "detail_hidden": True,
    }


def _repo_and_home() -> tuple[Path, Path]:
    from genesis.env import genesis_home, repo_root

    return repo_root(), genesis_home()


if __name__ == "__main__":  # read-only: print this install's reading
    import json

    print(json.dumps(collect(*_repo_and_home()), indent=2))
