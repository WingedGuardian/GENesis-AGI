"""``_effective_cwd`` reads one walk per command and answers as before (#5212).

The push guard resolved each target's directory by re-walking every earlier
segment of the command, so a command with many gh segments cost a walk per
segment (quadratic). ``_cwd_walk_table`` walks it once per (command, base,
``HOME``). This file holds the equivalence half: the new function against a copy
of the old one, for every segment of every command in

- ``fixtures/effective_cwd_corpus.json``: every command the push-guard and
  PR-open-gate test files passed to ``_effective_cwd``, recorded once from those
  tests with a profiler hook (home and pytest-temp paths normalised);
- commands generated from a fixed seed, mixing the shapes the walk branches on;
- a few long or unparseable shapes that only later segments reach.

The call-count half (the linear cost) is in ``test_past_terminal_routes.py``.
"""

from __future__ import annotations

import json
import random
from pathlib import Path

import pytest

from tests.test_hooks import test_merge_gate_characterization as ch

G = ch._mod

CORPUS = json.loads((Path(__file__).parent / "fixtures" / "effective_cwd_corpus.json").read_text())


def _old_effective_cwd(cmd: str, payload: dict, seg=None, *, apply_dash_c: bool = True):
    """``git_push_guard._effective_cwd`` as it was before #5212, verbatim but for
    the module prefix on its globals."""
    if seg is not None and getattr(seg, "depth", 0) > 0:
        return G._CWD_UNKNOWN
    base = payload.get("cwd") if isinstance(payload, dict) else None
    cur = G.os.path.normpath(base) if isinstance(base, str) and base else None
    target_raw = getattr(seg, "raw", None)
    if target_raw is not None:
        for raw in G.split_segments(cmd):
            if raw == target_raw:
                break
            if G.raw_sets_repo_env(raw):
                return G._CWD_UNKNOWN
            cd = G._cd_target(raw)
            if cd is G._CWD_UNKNOWN:
                cur = G._CWD_UNKNOWN
            elif cd is not None:
                cur = G._resolve_against(cur, cd)
    if seg is not None:
        if G.seg_redirects_repo(seg):
            return G._CWD_UNKNOWN
        dash_c = G._seg_dash_C(getattr(seg, "argv", None))
        if dash_c is not None and apply_dash_c:
            return G._resolve_against(cur, dash_c)
    return cur


PIECES = [
    "cd /abs/a",
    "cd rel",
    "cd ..",
    "cd -",
    "cd ~",
    "cd ~/x",
    'cd "q d"',
    "cd 'q2'",
    'cd "$X"',
    "cd $(pwd)",
    "cd",
    "cd /a b",
    "export GIT_DIR=/g",
    "GIT_DIR=/g git status",
    "git -C sub push",
    "git -C /abs push",
    "git push",
    "gh pr view 1",
    "echo hi",
    "bash -c 'cd /n && git push'",
    "(cd /s && git push)",
    "{ cd /t; git push; }",
    "echo $(cd /u && pwd)",
    "git push",
    "gh pr merge 3 --squash",
    "true",
    "cd /abs/a",
    "export GIT_WORK_TREE=/w",
    "git --git-dir=/g push",
    "cd rel2 && cd ../x",
]
SEPS = [" && ", " ; ", " || ", "\n", " | "]


def _generated(n: int = 300, seed: int = 5212) -> list[str]:
    rnd = random.Random(seed)
    out = []
    for _ in range(n):
        parts = [rnd.choice(PIECES) for _ in range(rnd.randint(1, 7))]
        cmd = parts[0]
        for p in parts[1:]:
            cmd += rnd.choice(SEPS) + p
        out.append(cmd)
    return out


# Shapes whose later segments only a full walk reaches: an unterminated quote, a
# trailing continuation, an escape, deep nesting, a long chain (200 segments),
# and launchers the parser cannot open.
PATHOLOGICAL = [
    "gh pr view 1 && echo 'unbalanced",
    "gh pr view 1 && cd /a \\",
    "gh pr view 1 && cd $'x\\ty' && git push",
    "gh pr view 1 && " + "$(" * 40 + "x" + ")" * 40,
    "gh pr view 1 && cd \"$(echo $'\\x41')\" && git push",
    'gh pr view 1 ; cd "unterminated && git push',
    "gh pr view 1 && export GIT_DIR=$'\\x2f' && git push",
    "gh pr view 1 && " + "echo x && " * 200 + "git push",
    'gh pr view 1 && cd `pwd` && eval "$(cat f)" && git push',
    "gh pr view 1 && declare -n r=GIT_DIR && r=/x && git push",
    # a step that raises: expanduser on `~user` text with a NUL byte
    "gh pr view 1 && cd ~a\x00b && gh pr view 2 && git push",
    "cd /x && cd ~\x00 && cd y",
]


def _call(fn, cmd, payload, seg, dash_c):
    try:
        out = fn(cmd, payload, seg, apply_dash_c=dash_c)
    except Exception as e:  # noqa: BLE001 - a raise must match a raise
        return ("raise", type(e).__name__)
    return ("ok", "UNKNOWN" if out is G._CWD_UNKNOWN else out)


# A real segment that occurs in none of the commands above: the walk runs to the
# end of the command for it.
FOREIGN = G.analyze("git -C /elsewhere push --dry-run")[0]


def _mismatches(cmds, monkeypatch) -> tuple[int, list]:
    rnd = random.Random(5212)
    checked, bad = 0, []
    for cmd in cmds:
        try:
            segs = G.analyze(cmd)
        except Exception:  # noqa: BLE001 - an unanalysable command has no targets
            segs = []
        for home in ("/home/probe-a", "/home/probe-b"):
            monkeypatch.setenv("HOME", home)
            for payload in ({}, {"cwd": "/w/base"}):
                for dash_c in (True, False):
                    # Warm cache, later targets first: a shuffled order per pass.
                    order = list(segs) + [None, FOREIGN]
                    rnd.shuffle(order)
                    for seg in order:
                        checked += 1
                        old = _call(_old_effective_cwd, cmd, payload, seg, dash_c)
                        new = _call(G._effective_cwd, cmd, payload, seg, dash_c)
                        if old != new:
                            bad.append(
                                (cmd, getattr(seg, "raw", None), payload, home, dash_c, old, new)
                            )
    return checked, bad


@pytest.mark.parametrize(
    ("name", "cmds"),
    [
        ("recorded", CORPUS),
        ("generated", _generated()),
        ("pathological", PATHOLOGICAL),
    ],
)
def test_every_segment_resolves_as_the_old_walk_did(monkeypatch, name, cmds):
    checked, bad = _mismatches(cmds, monkeypatch)
    assert checked > len(cmds), f"{name}: the corpus produced no targets"
    assert not bad, f"{name}: {len(bad)} of {checked} differ; first: {bad[:5]}"


def test_the_corpus_is_the_recorded_one():
    """The recorded corpus is a fixed input; a shrunken or rewritten file would
    make the equivalence test above vacuous without failing it."""
    assert len(CORPUS) == 915
    assert len(set(CORPUS)) == len(CORPUS)
    # 1,272 segments when recorded; a floor, so a parser change elsewhere that
    # splits differently does not fail this.
    assert sum(len(G.split_segments(c)) for c in CORPUS) >= 1200


def test_an_interrupted_walk_keeps_nothing_half_built(monkeypatch):
    """A raise inside the walk propagates as it did before, and leaves no partial
    table behind: the next calls answer from a fresh walk."""
    cmd = "cd /x && cd y && git push && cd z && gh pr view 1"
    segs = G.analyze(cmd)
    k = 1  # the second segment, ``cd y``
    assert segs[k].raw == "cd y"
    real = G._cd_target

    def flaky(raw):
        if raw == segs[k].raw:
            raise RuntimeError("injected")
        return real(raw)

    G._cwd_walk_table.cache_clear()
    monkeypatch.setattr(G, "_cd_target", flaky)
    with pytest.raises(RuntimeError, match="injected"):
        G._effective_cwd(cmd, {"cwd": "/w"}, segs[-1])
    monkeypatch.setattr(G, "_cd_target", real)
    for seg in (segs[-1], segs[0]):
        assert G._effective_cwd(cmd, {"cwd": "/w"}, seg) == _old_effective_cwd(
            cmd, {"cwd": "/w"}, seg
        )
    assert G._effective_cwd(cmd, {"cwd": "/w"}, segs[-1]) == "/x/y/z"


def test_a_step_that_raises_reaches_only_the_targets_after_it():
    """``cd ~a<NUL>b`` makes ``os.path.expanduser`` raise. The old loop stopped at
    its target, so only targets after that segment raised; walking the whole
    command must not make the earlier ones raise too (pre-PR review, MEASURED)."""
    cmd = "gh pr view 1 && cd ~a\x00b && gh pr view 2"
    first, bad, last = G.analyze(cmd)
    assert G._effective_cwd(cmd, {"cwd": "/w"}, first) == "/w"
    assert G._effective_cwd(cmd, {"cwd": "/w"}, bad) == "/w"
    with pytest.raises(ValueError, match="null byte"):
        G._effective_cwd(cmd, {"cwd": "/w"}, last)
    with pytest.raises(ValueError, match="null byte"):
        G._effective_cwd(cmd, {"cwd": "/w"}, FOREIGN)


def test_home_is_part_of_the_key(monkeypatch):
    """``cd ~`` reads ``HOME``: the same command under another ``HOME`` must not
    answer from the first walk."""
    cmd = "cd ~ && git push"
    push = G.analyze(cmd)[1]
    monkeypatch.setenv("HOME", "/home/probe-a")
    assert G._effective_cwd(cmd, {"cwd": "/w"}, push) == "/home/probe-a"
    monkeypatch.setenv("HOME", "/home/probe-b")
    assert G._effective_cwd(cmd, {"cwd": "/w"}, push) == "/home/probe-b"
