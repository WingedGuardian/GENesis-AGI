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
silent empty or zero. ``verdicts`` turns the reading into one verdict per card
row, ``ok`` only for a state the reading established, and the page renders those
verdicts and nothing else, so every green is decided (and tested) here. The scope
is the deploy checkout (``genesis.env.repo_root()``). Nothing here writes, except
that ``git merge-tree --write-tree`` stores unreachable objects that gc removes,
as deploy health's own squash check does.
"""

from __future__ import annotations

import importlib
import logging
import re
import sys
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
#: reasons are inputs it could not read: those leave the step unknown.
_OUT_OF_STEP = (
    "HEAD's runtime files differ",
    "since the boot, HEAD has held other runtime files",
    "uncommitted runtime edits",
)
#: Git plumbing, bounded like deploy health's (genesis.observability.git_health).
_GIT_TIMEOUT_S = 10
_FIELD = "\x1f"


def collect(repo: Path, genesis_home: Path) -> dict:
    """The full reading (see the module docstring). Never raises."""
    try:
        return _collect(repo, genesis_home)
    except Exception as exc:
        logger.warning("deployed_state: collector failed", exc_info=True)
        return {"error": f"collector failed: {type(exc).__name__}"}


def _git(repo: Path, *args: str) -> str | None:
    rc, out, _ = _run_git(repo, *args, timeout=_GIT_TIMEOUT_S)
    return out if rc == 0 else None


def _rev(repo: Path, ref: str) -> str | None:
    out = _git(repo, "rev-parse", "-q", "--verify", f"{ref}^{{commit}}")
    return out.strip() if out and dh._FULL_SHA.match(out.strip()) else None


def _collect(repo: Path, genesis_home: Path) -> dict:
    now = datetime.now(UTC)
    core = _engine_core(repo)
    serving = _serving(repo, core)
    checkout = _checkout(repo, now)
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
    reading["verdict"] = verdicts(reading)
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
    commit, why = core.parse_serving(out, rc)
    fields = {}
    for line in out.splitlines():
        key, sep, value = line.partition(": ")
        if sep and key in ("head", "server-state", "bracket", "runtime-edits"):
            fields[key] = value.strip()
    detail = [ln.strip() for ln in out.splitlines() if ln.startswith("  ") and ln.strip()]
    bracket = fields.get("bracket", "")
    why = bracket[len("unknown (") : -1] if bracket.startswith("unknown (") else ""
    if commit is None:
        in_step = None
    elif bracket.startswith("b1-"):
        in_step = True
    else:
        in_step = False if why.startswith(_OUT_OF_STEP) else None
    return {
        "commit": commit,
        "reason": None if commit else why,
        "head": fields.get("head"),
        "server_state": fields.get("server-state"),
        "in_step": in_step,
        "not_in_step_because": why or None,
        "detail": detail,
    }


# --- the checkout ------------------------------------------------------------------


def _counts(repo: Path, left: str, right: str) -> tuple[int | None, int | None]:
    """(behind, ahead) of ``right`` against ``left``."""
    out = _git(repo, "rev-list", "--left-right", "--count", f"{left}...{right}")
    try:
        behind, ahead = (int(n) for n in (out or "").split())
    except ValueError:
        return None, None
    return behind, ahead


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
    out = _git(repo, "log", "-g", "-1", "--date=unix", "--format=%gd", _BASE_REF)
    matched = re.search(r"@\{(\d+)\}", out or "")
    if matched:
        times.append(float(matched.group(1)))
    git_dir = _git(repo, "rev-parse", "--absolute-git-dir")
    url = _git(repo, "remote", "get-url", "origin")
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
    branch = _git(repo, "symbolic-ref", "-q", "--short", "HEAD")
    head = _rev(repo, "HEAD")
    origin = _rev(repo, _BASE_REF)
    behind, ahead = _counts(repo, _BASE_REF, "HEAD") if origin else (None, None)
    read_at = _origin_read_at(repo)
    out: dict = {
        "branch": branch.strip() if branch else None,
        "head": head,
        "origin_main": origin,
        "behind": behind,
        "ahead": ahead,
        "origin_read_at": (
            datetime.fromtimestamp(read_at, UTC).isoformat() if read_at is not None else None
        ),
        "origin_read_age_s": round(now.timestamp() - read_at) if read_at is not None else None,
    }
    if out["branch"] == "live" and origin and _rev(repo, _MAIN_REF):
        behind_m, ahead_m = _counts(repo, _BASE_REF, _MAIN_REF)
        out["main_vs_origin"] = {"behind": behind_m, "ahead": ahead_m}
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


def _live(repo: Path, engine: dict | None, checkout: dict) -> dict:
    tip = _rev(repo, _LIVE_REF)
    origin = checkout.get("origin_main")
    in_origin = None
    if tip and origin:
        rc, _, _ = _run_git(
            repo, "merge-base", "--is-ancestor", tip, origin, timeout=_GIT_TIMEOUT_S
        )
        in_origin = {0: True, 1: False}.get(rc)
    out: dict = {
        "branch_tip": tip,
        "checked_out": checkout.get("branch") == "live",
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
    holds = engine["live"].get("holds")
    # None: the engine could not read what `live` holds; unknown, never "none".
    # A candidate is held only at its pinned head: re-pinned since the rebuild,
    # live still holds the old one (deploy health compares the same pairs).
    held = None if holds is None else {(h["branch"], h.get("head")) for h in holds}
    listed_names = {c["branch"] for c in engine["listed"]}
    origin_tree = _git(repo, "rev-parse", f"{_BASE_REF}^{{tree}}")
    origin_tree = origin_tree.strip() if origin_tree else None
    out["manifest"] = engine["manifest"]["state"]
    out["listed"] = [
        {
            "branch": c["branch"],
            "pr": c.get("pr"),
            "head": c["head"],
            "held": None if held is None else (c["branch"], c["head"]) in held,
            "content_in_main": _content_in_main(repo, c["head"], origin_tree),
        }
        for c in engine["listed"]
    ]
    out["held_unlisted"] = (
        None if held is None else sorted({branch for branch, _ in held} - listed_names)
    )
    out["reason"] = engine["live"].get("reason") or engine["manifest"].get("reason")
    return out


def _labels(repo: Path, engine: dict | None) -> tuple[dict[str, list[str]], str]:
    """commit id -> the candidates `live` holds that carry it ("<branch> (PR #n)"),
    and the label for a commit no candidate carries: "local commit" only when the
    engine said what `live` holds."""
    if engine is None:
        return {}, "unlabelled (the engine did not answer)"
    holds = engine["live"].get("holds")
    if holds is None:
        return {}, "unlabelled (what live holds is unreadable)"
    prs = {c["branch"]: c.get("pr") for c in engine["listed"]}
    labels: dict[str, list[str]] = {}
    for hold in holds:
        branch, head = hold["branch"], hold.get("head")
        if not head or not dh._FULL_SHA.match(str(head)):
            continue
        out = _git(repo, "rev-list", f"{_BASE_REF}..{head}")
        pr = prs.get(branch)
        label = f"{branch} (PR #{pr})" if pr else branch
        for sha in (out or "").split():
            labels.setdefault(sha, []).append(label)
    return labels, "local commit"


# --- commits not on origin/main ---------------------------------------------------


def _log(repo: Path, rng: str) -> list[tuple[str, str, str]] | None:
    out = _git(repo, "log", f"--format=%H{_FIELD}%ce{_FIELD}%s", rng)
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
    if not _rev(repo, _BASE_REF):
        return {"not_on_main": None, "not_on_main_reason": "origin/main does not resolve here"}
    disk = _log(repo, f"{_BASE_REF}..HEAD")
    if disk is None:
        return {"not_on_main": None, "not_on_main_reason": "git log origin/main..HEAD failed"}
    running: list[tuple[str, str, str]] = []
    running_reason = None
    if serving:
        if _rev(repo, serving):
            read = _log(repo, f"{_BASE_REF}..{serving}")
            if read is None:
                running_reason = "git log origin/main..<serving commit> failed"
            running = read or []
        else:
            running_reason = "the serving commit is not in this checkout"
    else:
        running_reason = "the serving commit is unknown"
    on_disk = {sha for sha, _, _ in disk}
    in_server = {sha for sha, _, _ in running}
    rows = []
    for sha, email, subject in disk + [r for r in running if r[0] not in on_disk]:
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
    leftover = live.get("branch_tip") is not None and not live.get("checked_out")
    if listed or unlisted or (leftover and live.get("branch_in_origin_main") is False):
        live_v = ATTENTION
    elif (
        listed is None
        or unlisted is None
        or live.get("manifest") not in _MANIFEST_READ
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


# --- what any caller may read ----------------------------------------------------------


#: The summary is an ALLOW-LIST of counts, flags and times: commit subjects,
#: branch names, file names and the status script's text never leave through it,
#: and a key added to the reading later stays out until it is listed here.
def summary(reading: dict) -> dict:
    if "error" in reading:
        return {"error": reading["error"], "detail_hidden": True}
    serving = reading.get("serving") or {}
    checkout = reading.get("checkout") or {}
    live = reading.get("live") or {}
    dirty = reading.get("dirty") or {}
    host = reading.get("host_guardian") or {}
    rows = reading.get("not_on_main")
    return {
        "read_at": reading.get("read_at"),
        "serving": {"known": serving.get("commit") is not None, "in_step": serving.get("in_step")},
        "checkout": {
            "on_live": checkout.get("branch") == "live",
            "behind": checkout.get("behind"),
            "ahead": checkout.get("ahead"),
            "origin_read_at": checkout.get("origin_read_at"),
            "origin_read_age_s": checkout.get("origin_read_age_s"),
        },
        "not_on_main": None if rows is None else len(rows),
        "running_not_on_disk": None
        if rows is None or reading.get("running_reason")
        else sum(1 for r in rows if r.get("where") == "running"),
        "live": {
            "listed": None if live.get("listed") is None else len(live["listed"]),
            "held": None
            if live.get("listed") is None
            else sum(1 for c in live["listed"] if c.get("held")),
            "branch_exists": live.get("branch_tip") is not None,
            "checked_out": live.get("checked_out"),
        },
        "dirty": {"status": dirty.get("status"), "count": dirty.get("count")},
        "host_guardian": {"status": host.get("status")},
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
