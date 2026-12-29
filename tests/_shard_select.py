"""Run only this CI shard's test files (#5030).

CI runs the suite as four ``test-shard (n)`` jobs. The ``test-plan`` job writes
``shard-plan.json``, which gives every test file one shard; the workflow passes
``--test-shard=K/N --test-shard-plan=PATH --test-shard-manifest=DIR``. This
plugin then keeps the items whose file the plan gives shard K (a file the plan
lacks goes to its sha256 shard, the planner's own fallback), deselects the
rest, and writes ``manifest-<worker>.json`` (each xdist worker, or ``main`` on a
serial run) for the aggregate's completeness check,
``scripts/ci/shard_plan.py check``: the plan's sha256, the files kept, how many
items were kept, and how many were collected before selection. One process
also writes ``collected-ids.json``: every node id it collected before
selection with its file (from ``item.path``), and each collector it skipped
with its file.

INERT without ``--test-shard``: local runs, the weekly 3.14 workflow, and any
nested pytest run a test launches (CLI options are not inherited, unlike the
environment). As a second guard, the process that first applies a shard claims
``GENESIS_TEST_SHARD_OWNER``, the owner-pid idiom of ``tests/_rerun_ledger.py``,
and hands it to its own xdist workers; a nested run that inherits the claim is
inert even if it was given the options. Ordering is untouched: xdist's
``loadfile`` scheduler orders files by test count itself.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

import pytest

OWNER_ENV = "GENESIS_TEST_SHARD_OWNER"
_WORKER_KEY = "genesis_test_shard_owner"
_STATE = pytest.StashKey[dict]()


def hash_shard(path: str, count: int) -> int:
    """Must equal ``scripts/ci/shard_plan.py``'s copy (a test pins the two)."""
    return int(hashlib.sha256(path.encode()).hexdigest(), 16) % count + 1


def collected_sha256(collected: dict) -> str:
    """Must equal ``scripts/ci/shard_plan.py``'s copy (a test pins the two)."""
    return hashlib.sha256(json.dumps(collected, sort_keys=True).encode()).hexdigest()


def _file(config, path) -> str:
    """A node's real file, relative to the rootdir, as
    ``scripts/ci/collect_ids_plugin.py`` takes it: a file name may itself hold
    ``::``, so a node id is never cut apart to find it."""
    return Path(os.path.relpath(os.fspath(path), str(config.rootpath))).as_posix()


def pytest_addoption(parser):
    group = parser.getgroup("genesis-test-shard", "CI test shards (#5030)")
    group.addoption("--test-shard", default=None, metavar="K/N", help="run only shard K of N (CI)")
    group.addoption(
        "--test-shard-plan", default=None, metavar="PATH", help="the planner's shard-plan.json"
    )
    group.addoption(
        "--test-shard-manifest",
        default=None,
        metavar="DIR",
        help="where to write this process's manifest",
    )


def _owns(config) -> bool:
    claim = os.environ.get(OWNER_ENV)
    if hasattr(config, "workerinput"):
        return bool(claim) and config.workerinput.get(_WORKER_KEY) == claim
    if claim and claim != str(os.getpid()):
        return False  # a nested run under a shard that already owns the selection
    os.environ[OWNER_ENV] = str(os.getpid())
    return True


def pytest_configure(config):
    spec = config.getoption("test_shard", None)
    if not spec or not _owns(config):
        return
    try:
        k, n = (int(x) for x in spec.split("/"))
    except ValueError:
        raise pytest.UsageError(f"--test-shard={spec}: expected K/N") from None
    plan_path, manifest = (
        config.getoption("test_shard_plan"),
        config.getoption("test_shard_manifest"),
    )
    if not 1 <= k <= n or not plan_path or not manifest:
        raise pytest.UsageError(
            "--test-shard needs 1 <= K <= N, --test-shard-plan and --test-shard-manifest"
        )
    raw = Path(plan_path).read_bytes()
    plan = json.loads(raw)
    if plan.get("count") != n:
        raise pytest.UsageError(f"--test-shard={spec} but the plan splits {plan.get('count')} ways")
    config.stash[_STATE] = {
        "k": k,
        "n": n,
        "assign": plan["assign"],
        "sha": hashlib.sha256(raw).hexdigest(),
        "dir": Path(manifest),
        "configured": time.monotonic(),
        "collection_skips": {},
    }


@pytest.hookimpl(wrapper=True)
def pytest_make_collect_report(collector):
    """Records each collector this process skipped (a module-level skip), with
    its file, so the aggregate keeps such a skip only from the shard that owns
    the file, whatever classname junit gives it."""
    report = yield
    state = collector.config.stash.get(_STATE, None)
    if state is not None and report.skipped and getattr(collector, "path", None) is not None:
        state["collection_skips"][report.nodeid] = _file(collector.config, collector.path)
    return report


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node):
    if _STATE in node.config.stash:
        node.workerinput[_WORKER_KEY] = os.environ[OWNER_ENV]


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(session, config, items):
    state = config.stash.get(_STATE, None)
    if state is None:
        return
    keep, drop = [], []
    # Every node id before selection: the aggregate requires each to reach an
    # outcome in the shard owning its file, so a file this environment collects
    # but its owner's does not is caught rather than run nowhere.
    files = {item.nodeid: _file(config, item.path) for item in items}
    collected = {"ids": files, "collection_skips": state["collection_skips"]}
    for item in items:
        path = files[item.nodeid]
        (
            keep
            if (state["assign"].get(path) or hash_shard(path, state["n"])) == state["k"]
            else drop
        ).append(item)
    manifest = {
        "shard": state["k"],
        "count": state["n"],
        "plan_sha256": state["sha"],
        "own_files": sorted({files[i.nodeid] for i in keep}),
        "own_items": len(keep),
        "full_collected": len(items),
        "collected_sha256": collected_sha256(collected),
        "image": f"{os.environ.get('ImageOS', '')} {os.environ.get('ImageVersion', '')}".strip(),  # noqa: SIM112
        # Measurement only: this process's configure-to-collected time. Every
        # shard still collects the whole suite before selecting, a fixed cost
        # the balance estimate did not divide by four (#5030 review).
        "collect_seconds": round(time.monotonic() - state["configured"], 1),
    }
    if drop:
        config.hook.pytest_deselected(items=drop)
        items[:] = keep
    worker = getattr(config, "workerinput", {}).get("workerid", "main")
    state["dir"].mkdir(parents=True, exist_ok=True)
    (state["dir"] / f"manifest-{worker}.json").write_text(json.dumps(manifest, sort_keys=True))
    if worker in ("main", "gw0"):  # the workers' collections are identical (xdist checks)
        (state["dir"] / "collected-ids.json").write_text(json.dumps(collected, sort_keys=True))
