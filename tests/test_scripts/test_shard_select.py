"""tests/_shard_select.py in real pytest runs: four shards partition a toy tree
exactly, serially and under xdist, and the plugin is inert unless asked (#5030)."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from tests import _shard_select

REPO = Path(__file__).resolve().parents[2]
FILES = {
    f"test_{c}.py": [f"test_{c}{i}" for i in range(n)]
    for c, n in zip("abcdef", (3, 1, 2, 4, 1, 2), strict=True)
}
# test_f.py is absent from the plan on purpose: it goes to its hash shard.
ASSIGN = {"test_a.py": 1, "test_b.py": 2, "test_c.py": 3, "test_d.py": 4, "test_e.py": 1}


@pytest.fixture
def toy(tmp_path):
    root = tmp_path / "toy"
    root.mkdir()
    (root / "pytest.ini").write_text("[pytest]\n")
    (root / "conftest.py").write_text('pytest_plugins = ["tests._shard_select"]\n')
    for name, tests in FILES.items():
        (root / name).write_text("".join(f"def {t}():\n    pass\n\n" for t in tests))
    plan = tmp_path / "shard-plan.json"
    plan.write_text(
        json.dumps({"schema": 1, "count": 4, "assign": ASSIGN, "fallback": "sha256-mod"})
    )
    return root, plan


def _env(**extra):
    env = {**os.environ, "PYTHONPATH": str(REPO), "PYTHONDONTWRITEBYTECODE": "1", **extra}
    # A clean, independent child: not a nested run of this suite's own shard.
    for key in (
        _shard_select.OWNER_ENV,
        "GENESIS_RERUN_LEDGER",
        "GENESIS_RERUN_LEDGER_OWNER",
        "PYTEST_XDIST_WORKER",
        "PYTEST_XDIST_WORKER_COUNT",
        "PYTEST_ADDOPTS",
    ):
        if key not in extra:
            env.pop(key, None)
    return env


def _run(root: Path, *args: str, env=None) -> tuple[subprocess.CompletedProcess, list[str]]:
    junit = root.parent / f"junit-{abs(hash(args))}.xml"
    out = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-c",
            "pytest.ini",
            "-q",
            "-p",
            "no:cacheprovider",
            f"--junit-xml={junit}",
            *args,
        ],
        cwd=root,
        env=env or _env(),
        capture_output=True,
        text=True,
        timeout=120,
    )
    ran = []
    if junit.is_file():
        ran = [
            f"{c.get('classname')}::{c.get('name')}"
            for c in ET.parse(junit).getroot().iter("testcase")  # noqa: S314 - pytest's own report
        ]
    return out, ran


def _shard_args(plan: Path, manifests: Path, k: int) -> list[str]:
    return [
        f"--test-shard={k}/4",
        f"--test-shard-plan={plan}",
        f"--test-shard-manifest={manifests}",
    ]


def _expected(k: int) -> list[str]:
    owner = {f: ASSIGN.get(f) or _shard_select.hash_shard(f, 4) for f in FILES}
    return sorted(f"{f[:-3]}::{t}" for f, tests in FILES.items() if owner[f] == k for t in tests)


@pytest.mark.parametrize("workers", [[], ["-n", "2", "--dist=loadfile"]], ids=["serial", "xdist"])
def test_four_shards_partition_the_tree_exactly(toy, workers):
    if workers:
        pytest.importorskip("xdist")
    root, plan = toy
    seen = []
    for k in range(1, 5):
        manifests = root.parent / f"m{k}"
        out, ran = _run(root, *_shard_args(plan, manifests, k), *workers)
        assert out.returncode in (0, 5), out.stdout + out.stderr  # 5: a shard with no test
        assert sorted(ran) == _expected(k)
        seen += ran
        mans = sorted(manifests.glob("manifest-*.json"))
        assert [m.name for m in mans] == (
            ["manifest-gw0.json", "manifest-gw1.json"] if workers else ["manifest-main.json"]
        )
        loaded = [json.loads(m.read_text()) for m in mans]
        # Each worker times its own collection (measurement only); the rest agrees.
        secs = [m.pop("collect_seconds") for m in loaded]
        assert all(isinstance(x, float) and x >= 0 for x in secs)
        assert all(m == loaded[0] for m in loaded), "the workers' manifests disagree"
        man = loaded[0]
        assert man["shard"] == k and man["count"] == 4 and man["full_collected"] == 13
        assert man["own_items"] == len(ran)
        assert man["own_files"] == sorted({r.split("::")[0] + ".py" for r in ran})
        assert man["plan_sha256"] == hashlib.sha256(plan.read_bytes()).hexdigest()
        # Every id before selection, once per shard, matching the workers' digest.
        before = json.loads((manifests / "collected-ids.json").read_text())
        assert before == {
            "ids": {f"{f}::{t}": f for f, tests in FILES.items() for t in tests},
            "collection_skips": {},
        }
        assert man["collected_sha256"] == _shard_select.collected_sha256(before)
    assert sorted(seen) == sorted(f"{f[:-3]}::{t}" for f, tests in FILES.items() for t in tests)
    assert len(seen) == len(set(seen)) == 13


def test_a_file_absent_from_the_plan_goes_to_its_hash_shard(toy):
    root, plan = toy
    k = _shard_select.hash_shard("test_f.py", 4)
    _, ran = _run(root, *_shard_args(plan, root.parent / "m", k))
    assert {"test_f::test_f0", "test_f::test_f1"} <= set(ran)


def test_without_the_options_the_plugin_is_inert(toy):
    root, _ = toy
    out, ran = _run(root)
    assert out.returncode == 0 and len(ran) == 13
    assert not list(root.rglob("manifest-*.json"))


def test_a_nested_run_under_an_owning_shard_is_inert_even_with_the_options(toy):
    root, plan = toy
    out, ran = _run(
        root, *_shard_args(plan, root.parent / "m", 1), env=_env(**{_shard_select.OWNER_ENV: "1"})
    )
    assert out.returncode == 0 and len(ran) == 13
    assert not (root.parent / "m").exists()


def test_ordering_is_left_to_xdist():
    """The owner dropped the longest-first reorder (#5030): xdist's loadfile
    scheduler orders files by test count itself and would override one."""
    hooks = {name for name in dir(_shard_select) if name.startswith("pytest_")}
    assert hooks == {
        "pytest_addoption",
        "pytest_configure",
        "pytest_configure_node",
        "pytest_collection_modifyitems",
        "pytest_make_collect_report",  # records collection skips; orders nothing
    }


def test_a_bad_shard_spec_is_a_usage_error(toy):
    root, plan = toy
    out, _ = _run(
        root,
        "--test-shard=5/4",
        f"--test-shard-plan={plan}",
        f"--test-shard-manifest={root.parent}",
    )
    assert out.returncode == 4 and "1 <= K <= N" in out.stderr


sys.path.insert(0, str(REPO / "scripts" / "ci"))
import shard_plan  # noqa: E402

#: A file whose NAME holds "::" (pytest collects it), a module skipped at
#: collection, one whose name holds "::" too, and an ordinary file.
ODD = {
    "test_g::b.py": "def test_ok():\n    pass\n\ndef test_ok2():\n    pass\n",
    "test_s.py": "import pytest\npytest.skip('no lib', allow_module_level=True)\n",
    "test_t::c.py": "import pytest\npytest.skip('no lib', allow_module_level=True)\n",
    "test_h.py": "def test_h():\n    pass\n",
}
# Cut at its first "::", test_g::b.py would read as "test_g", whose hash shard is
# 1; the plan gives it shard 3, so a cut sends its tests to the wrong shard.
ODD_ASSIGN = {"test_g::b.py": 3, "test_s.py": 2, "test_t::c.py": 4, "test_h.py": 1}


def test_real_shards_with_a_colon_file_and_module_skips_pass_check_and_merge(tmp_path):
    """#5730 round 2, end to end on real pytest output: the plugin takes each
    test's file from item.path, records the collectors it skipped, and the
    aggregate's check and merge read those records, never a node id cut at its
    first "::"."""
    root = tmp_path / "odd"
    root.mkdir()
    (root / "pytest.ini").write_text("[pytest]\n")
    (root / "conftest.py").write_text(
        'pytest_plugins = ["tests._shard_select", "tests._rerun_ledger"]\n'
    )
    for name, body in ODD.items():
        (root / name).write_text(body)
    plan = tmp_path / "shard-plan.json"
    plan.write_text(
        json.dumps({"schema": 1, "count": 4, "assign": ODD_ASSIGN, "fallback": "sha256-mod"})
    )
    sha = hashlib.sha256(plan.read_bytes()).hexdigest()
    dirs, reports = {}, []
    for k in range(1, 5):
        d = dirs[k] = tmp_path / f"shard{k}"
        out = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-c",
                "pytest.ini",
                "-q",
                "-p",
                "no:cacheprovider",
                f"--junit-xml={d / 'junit.xml'}",
                *_shard_args(plan, d, k),
            ],
            cwd=root,
            env=_env(GENESIS_RERUN_LEDGER=str(d / "rerun-ledger.json")),
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert out.returncode in (0, 5), out.stdout + out.stderr
        reports.append((k, (d / "junit.xml").read_bytes()))
    record = json.loads((dirs[1] / "collected-ids.json").read_text())
    assert record["ids"]["test_g::b.py::test_ok"] == "test_g::b.py"
    assert record["collection_skips"] == {"test_s.py": "test_s.py", "test_t::c.py": "test_t::c.py"}
    man3 = json.loads((dirs[3] / "manifest-main.json").read_text())
    assert man3["own_files"] == ["test_g::b.py"] and man3["own_items"] == 2
    bad, _ = shard_plan.check(json.loads(plan.read_text()), sha, dirs)
    assert bad == []
    skips = {
        k: json.loads((d / "collected-ids.json").read_text())["collection_skips"]
        for k, d in dirs.items()
    }
    merged, notes = shard_plan.merge_junit(reports, skips, json.loads(plan.read_text()))
    cases = [
        (c.get("classname"), c.get("name"), c.find("skipped") is not None)
        for c in merged.iter("testcase")
    ]
    # Each module skip once, from its owner; the colon module's has a NONEMPTY classname.
    assert sorted(c for c in cases if c[2]) == [("", "test_s", True), ("test_t", "c.py", True)]
    assert ("test_g.b.py", "test_ok", False) in cases and (
        "test_g.b.py",
        "test_ok2",
        False,
    ) in cases
    assert notes == []
