"""The identity resolver (#2862): one place decides which file a reader gets."""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace

import pytest

from genesis.cc.reflection_bridge._bridge import CCReflectionBridge
from genesis.cc.system_prompt import SystemPromptAssembler
from genesis.identity.loader import IdentityLoader
from genesis.identity.paths import (
    POLICY,
    REPLACE_MARKER,
    compose,
    effective_sources,
    is_structure,
    read_identity,
    read_layers,
    sources,
    split_blocks,
)

_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def ident(tmp_path: Path) -> Path:
    d = tmp_path / "identity"
    d.mkdir()
    return d


def test_seed_prefers_the_install_copy_then_the_example(ident):
    assert read_identity("SOUL.md", ident) is None
    (ident / "SOUL.md.example").write_text("shipped soul\n", encoding="utf-8")
    assert read_identity("SOUL.md", ident) == "shipped soul\n"
    (ident / "SOUL.md").write_text("my soul\n", encoding="utf-8")
    assert read_identity("SOUL.md", ident) == "my soul\n"
    assert sources("SOUL.md", ident) == [ident / "SOUL.md"]


def test_plain_never_falls_back_to_an_example(ident):
    (ident / "USER.md.example").write_text("template\n", encoding="utf-8")
    assert read_identity("USER.md", ident) is None


def test_layer_without_a_local_file_is_the_default_verbatim(ident):
    (ident / "STEERING.md").write_text("# Steering\n\n---\n\nrule one\n", encoding="utf-8")
    assert read_identity("STEERING.md", ident) == "# Steering\n\n---\n\nrule one\n"


def test_local_symlink_with_an_unsearchable_target_keeps_shipped_text(ident, tmp_path):
    (ident / "STEERING.md").write_text("shipped steering\n")
    restricted = tmp_path / "restricted"
    restricted.mkdir()
    target = restricted / "local.md"
    target.write_text("local rule\n")
    local = ident / "STEERING.local.md"
    local.symlink_to(target)
    restricted.chmod(0o600)
    try:
        try:
            local.stat()
        except PermissionError:
            pass
        else:
            pytest.skip("this user can search the restricted target directory")
        content = read_identity("STEERING.md", ident)
        assert "shipped steering\n" in content
        assert "`STEERING.local.md` could not be read" in content
        assert effective_sources("STEERING.md", ident)
        with pytest.raises(PermissionError):
            read_identity("STEERING.md", ident, strict=True)
    finally:
        restricted.chmod(0o700)


def test_layer_appends_the_local_file_as_a_new_block(ident):
    (ident / "STEERING.md").write_text("# Steering\n\n---\n\nrule one\n", encoding="utf-8")
    (ident / "STEERING.local.md").write_text("\nrule two\n", encoding="utf-8")
    assert (
        read_identity("STEERING.md", ident) == "# Steering\n\n---\n\nrule one\n\n---\n\nrule two\n"
    )
    assert sources("STEERING.md", ident) == [ident / "STEERING.md", ident / "STEERING.local.md"]


def test_layer_replace_marker_drops_the_default(ident):
    (ident / "CONVERSATION.md").write_text("shipped\n", encoding="utf-8")
    (ident / "CONVERSATION.local.md").write_text(
        f"\ufeff{REPLACE_MARKER}\nmine only\n", encoding="utf-8"
    )
    assert read_identity("CONVERSATION.md", ident) == (
        "_[The shipped CONVERSATION.md is replaced by CONVERSATION.local.md.]_\n\nmine only\n"
    )


def test_layer_blank_local_file_changes_nothing(ident):
    (ident / "CONVERSATION.md").write_text("shipped\n", encoding="utf-8")
    (ident / "CONVERSATION.local.md").write_text("\n  \n", encoding="utf-8")
    assert read_identity("CONVERSATION.md", ident) == "shipped\n"


def test_layer_local_file_alone(ident):
    (ident / "STEERING.local.md").write_text("rule\n", encoding="utf-8")
    assert read_identity("STEERING.md", ident) == "rule\n"
    (ident / "STEERING.local.md").write_text(f"{REPLACE_MARKER}\nrule\n", encoding="utf-8")
    assert read_identity("STEERING.md", ident) == "rule\n"


def test_read_errors_propagate(ident):
    (ident / "VOICE.md").write_bytes(b"\xff\xfe\xfa")
    with pytest.raises(UnicodeDecodeError):
        read_identity("VOICE.md", ident)


def test_loader_and_assembler_read_through_the_resolver(ident):
    (ident / "SOUL.md.example").write_text("shipped soul", encoding="utf-8")
    (ident / "STEERING.md").write_text("# S\n\n---\n\nshipped rule", encoding="utf-8")
    (ident / "STEERING.local.md").write_text("local rule", encoding="utf-8")
    loader = IdentityLoader(ident)
    assert loader.soul() == "shipped soul"
    assert loader.steering_rules() == ["shipped rule", "local rule"]
    prompt = SystemPromptAssembler(identity_dir=ident).assemble_static()
    assert "shipped soul" in prompt and "local rule" in prompt


def test_reflection_bridge_reads_through_the_resolver(ident):
    (ident / "SOUL.md.example").write_text("shipped soul", encoding="utf-8")
    (ident / "STEERING.local.md").write_text("local rule", encoding="utf-8")
    block = CCReflectionBridge._load_identity_block(SimpleNamespace(_prompt_dir=ident))
    assert block == "shipped soul\n\nlocal rule"


def test_steering_writer_appends_to_the_local_layer(ident):
    (ident / "STEERING.md").write_text("# S\n\n---\n\nshipped rule\n", encoding="utf-8")
    (ident / "STEERING.local.md").write_text("local rule\n", encoding="utf-8")
    loader = IdentityLoader(ident)
    assert "local rule" in loader.steering()  # cache warmed with the layered text
    loader.add_steering_rule("new rule")
    assert (ident / "STEERING.md").read_text() == "# S\n\n---\n\nshipped rule\n"
    assert loader.steering_rules() == ["shipped rule", "local rule", "new rule"]


def _names_a_file(node: ast.AST, names: set[str]) -> bool:
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and any(node.value == n or node.value.endswith("/" + n) for n in names)
    )


def _path_builds(tree: ast.AST, names: set[str], skip: set[str]) -> list[int]:
    """Lines that build a path to one of *names*: `p / "X"`, `Path("…/X")`,
    `p.joinpath("X")`, `open("…/X")`, or an f-string ending in `/X`.

    Nodes inside a function named in *skip* are ignored.
    """
    skipped: set[int] = set()
    for fn in ast.walk(tree):
        if isinstance(fn, ast.FunctionDef) and fn.name in skip:
            skipped |= {id(n) for n in ast.walk(fn)}
    hits = []
    for node in ast.walk(tree):
        if id(node) in skipped:
            continue
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            found = _names_a_file(node.right, names)
        elif isinstance(node, ast.Call):
            callee = (
                node.func.attr
                if isinstance(node.func, ast.Attribute)
                else getattr(node.func, "id", "")
            )
            found = callee in {"Path", "joinpath", "open"} and any(
                _names_a_file(a, names) for a in node.args
            )
        elif isinstance(node, ast.JoinedStr):
            found = bool(node.values) and _names_a_file(node.values[-1], names)
        else:
            found = False
        if found:
            hits.append(node.lineno)
    return hits


def test_no_reader_builds_a_path_to_a_resolved_file_itself():
    """Every SEED/LAYER file is read through paths.py, so its policy holds everywhere.

    Scope: a path built from a literal name (see `_path_builds`). A path built
    from a variable (`identity_dir / name`) is invisible here; the readers that
    do that (the hook, the assembler, the bridge, the loader) have behaviour
    tests above and in test_context_injection_budget.py. The dashboard editor
    is the known exception until #2862 moves it.
    """
    names = set(POLICY)
    skip_files = {
        _ROOT / "src/genesis/identity/paths.py",
        _ROOT / "src/genesis/dashboard/routes/config.py",
    }
    # The conversation pointer names CONVERSATION.md when no source exists; it
    # never reads the file.
    skip_functions: dict[Path, set[str]] = {
        _ROOT / "scripts/genesis_session_context.py": {"_conversation_pointer"},
    }
    offenders = []
    for base in ("src", "scripts"):
        for py in (_ROOT / base).rglob("*.py"):
            if py in skip_files:
                continue
            tree = ast.parse(py.read_text(encoding="utf-8"))
            lines = _path_builds(tree, names, skip_functions.get(py, set()))
            offenders += [f"{py.relative_to(_ROOT)}:{n}" for n in lines]
    assert offenders == []


def test_a_directory_in_a_files_place_is_unreadable_not_absent(ident):
    (ident / "STEERING.md").mkdir()
    with pytest.raises(IsADirectoryError):
        read_identity("STEERING.md", ident)


def test_a_bom_only_local_file_is_blank(ident):
    (ident / "STEERING.md").write_text("shipped\n", encoding="utf-8")
    (ident / "STEERING.local.md").write_text("﻿\n", encoding="utf-8")
    assert read_identity("STEERING.md", ident) == "shipped\n"


def test_effective_sources_drop_the_file_a_replace_layer_discards(ident):
    (ident / "CONVERSATION.md").write_text("shipped\n", encoding="utf-8")
    (ident / "CONVERSATION.local.md").write_text("added\n", encoding="utf-8")
    assert [p.name for p in effective_sources("CONVERSATION.md", ident)] == [
        "CONVERSATION.md",
        "CONVERSATION.local.md",
    ]
    (ident / "CONVERSATION.local.md").write_text(
        "\ufeff" + REPLACE_MARKER + "\nmine\n", encoding="utf-8"
    )
    assert [p.name for p in effective_sources("CONVERSATION.md", ident)] == [
        "CONVERSATION.local.md"
    ]


def test_a_replace_layer_never_reads_the_shipped_file(ident):
    """An unreadable discarded file cannot block the text that replaces it."""
    (ident / "STEERING.md").mkdir()  # reading it would raise IsADirectoryError
    (ident / "STEERING.local.md").write_text(REPLACE_MARKER + "\nmy rules\n", encoding="utf-8")
    assert read_identity("STEERING.md", ident) == (
        "_[The shipped STEERING.md is replaced by STEERING.local.md.]_\n\nmy rules\n"
    )
    assert [p.name for p in effective_sources("STEERING.md", ident)] == ["STEERING.local.md"]


# ── #5046 round 1: layer_for decides an append by structure ─────────────

_SHIPPED = "# Steering\n\nShipped rule.\n"


@pytest.mark.parametrize(
    ("edited", "added"),
    [
        ("# Steering\n\nShipped rule.\n---\nnew rule\n", "new rule"),
        ("# Steering\n\nShipped rule.\n---\n\nnew rule\n", "new rule"),
        ("# Steering\n\nShipped rule.\n\n   ---\n\nnew rule\n", "new rule"),
        ("# Steering\n\nShipped rule.  \n\nnew rule\n", "new rule"),
        ("# Steering\r\rShipped rule.\r\rnew rule\r", "new rule"),
        ("# Steering\n\nShipped rule.\n\n    code line\n    more code\n", "    code line\n    more code"),
        ("# Steering\n\nShipped rule.\n\n\tnested item\n", "\tnested item"),
    ],
)
def test_an_addition_after_the_shipped_text_is_an_append(edited, added):
    from genesis.identity.paths import compose, layer_for

    layer = layer_for("STEERING.md", _SHIPPED, edited)
    assert not layer.startswith(REPLACE_MARKER), layer
    assert layer == "---\n\n" + added + "\n"
    assert compose("STEERING.md", _SHIPPED, layer).endswith(added + "\n")


def test_a_change_to_the_shipped_text_is_a_replace():
    from genesis.identity.paths import layer_for

    layer = layer_for("STEERING.md", _SHIPPED, "# Steering\n\nShipped rule, edited.\n\nnew rule\n")
    assert layer.startswith(REPLACE_MARKER)


def test_compose_keeps_a_hand_written_layers_indentation():
    from genesis.identity.paths import compose

    out = compose("STEERING.md", _SHIPPED, "\n    code line\n")
    assert out.endswith("\n    code line\n"), out


def test_a_fifo_local_layer_raises_on_strict_reads_instead_of_blocking(ident):
    import os
    import threading

    (ident / "STEERING.md").write_text(_SHIPPED, encoding="utf-8")
    os.mkfifo(ident / "STEERING.local.md")
    outcome = []

    def read():
        try:
            read_identity("STEERING.md", ident, strict=True)
            outcome.append("returned")
        except OSError:
            outcome.append("raised")

    worker = threading.Thread(target=read, daemon=True)
    worker.start()
    worker.join(5)
    assert outcome == ["raised"]
    assert effective_sources("STEERING.md", ident)  # no hang either


def test_write_atomic_stages_in_the_private_directory(ident, monkeypatch):
    import os

    from genesis.identity import paths

    target = ident / "STEERING.local.md"
    (ident / paths.STAGING_DIR).mkdir(mode=0o700)
    (ident / paths.STAGING_DIR / "STEERING.local.md.tmp").write_text("left by a killed write")
    seen = []
    real = os.replace

    def spy(src, dst):
        seen.append((Path(src).parent.name, Path(src).name))
        return real(src, dst)

    monkeypatch.setattr(paths.os, "replace", spy)
    paths.write_atomic(target, "---\n\nrule\n")
    assert seen == [(paths.STAGING_DIR, "STEERING.local.md.tmp")]
    assert target.read_text() == "---\n\nrule\n"
    assert target.stat().st_mode & 0o777 == 0o600
    assert sorted(p.name for p in ident.iterdir()) == [paths.STAGING_DIR, "STEERING.local.md"]
    assert list((ident / paths.STAGING_DIR).iterdir()) == []


def test_write_atomic_refuses_a_symlinked_staging_dir(ident, tmp_path):
    from genesis.identity import paths

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (ident / paths.STAGING_DIR).symlink_to(elsewhere)
    with pytest.raises(OSError):
        paths.write_atomic(ident / "STEERING.local.md", "x")
    assert list(elsewhere.iterdir()) == []


def test_a_directory_at_a_layer_leaks_no_descriptor(ident):
    import os

    from genesis.identity.paths import read_regular

    (ident / "STEERING.md").write_text(_SHIPPED, encoding="utf-8")
    (ident / "STEERING.local.md").mkdir()
    before = len(os.listdir("/proc/self/fd"))
    for _ in range(20):
        assert _SHIPPED in read_identity("STEERING.md", ident)
        with pytest.raises(OSError):
            read_identity("STEERING.md", ident, strict=True)
        with pytest.raises(OSError):
            read_regular(ident / "STEERING.local.md")
    assert len(os.listdir("/proc/self/fd")) == before


def test_crlf_and_cr_layers_read_as_lf(ident):
    (ident / "STEERING.md").write_bytes(b"# Steering\r\n\r\nShipped rule.\r\n")
    (ident / "STEERING.local.md").write_bytes(b"---\r\rlocal rule\r")
    text = read_identity("STEERING.md", ident)
    assert "\r" not in text
    assert text == "# Steering\n\nShipped rule.\n\n---\n\nlocal rule\n"


# ── P3b: the layers read_identity composes, and the shared block splitter ──

_LAYER_STATES = {
    "shipped only": ("# S\n\nShipped.\n", None),
    "local only": (None, "---\n\nmine\n"),
    "local only, replace": (None, REPLACE_MARKER + "\nmine\n"),
    "append": ("# S\n\nShipped.\n", "---\n\nrule one\n\n---\n\nrule two\n"),
    "replace": ("# S\n\nShipped.\n", REPLACE_MARKER + "\n# S\n\nmine\n"),
    "blank local": ("# S\n\nShipped.\n", "\n\n"),
    "bom and crlf": ("# S\r\n\r\nShipped.\r\n", "﻿---\r\n\r\nrule\r\n"),
}


@pytest.mark.parametrize("state", sorted(_LAYER_STATES))
def test_read_layers_compose_to_exactly_what_read_identity_returns(ident, state):
    shipped, local = _LAYER_STATES[state]
    if shipped is not None:
        (ident / "STEERING.md").write_bytes(shipped.encode("utf-8"))
    if local is not None:
        (ident / "STEERING.local.md").write_bytes(local.encode("utf-8"))
    pair = read_layers("STEERING.md", ident)
    assert compose("STEERING.md", *pair) == read_identity("STEERING.md", ident)
    assert (pair[0] is None) == (shipped is None)
    assert (pair[1] is None) == (local is None)
    assert all("\r" not in t for t in pair if t is not None)


def test_read_layers_never_opens_the_shipped_file_under_a_replace_layer(ident):
    (ident / "STEERING.md").mkdir()  # reading it would raise IsADirectoryError
    (ident / "STEERING.local.md").write_text(REPLACE_MARKER + "\nmy rules\n", encoding="utf-8")
    assert read_layers("STEERING.md", ident) == ("", REPLACE_MARKER + "\nmy rules\n")


def test_read_layers_with_nothing_present_and_for_a_name_with_no_layer(ident):
    assert read_layers("CONVERSATION.md", ident) == (None, None)
    with pytest.raises(ValueError):
        read_layers("SOUL.md", ident)


def test_split_blocks_cuts_only_at_whole_separator_lines():
    text = "pre\n---\nrule one\n  ---  \nrule two\n--- not a separator\n"
    assert split_blocks(text) == ["pre", "rule one", "rule two\n--- not a separator"]
    assert split_blocks("") == [""]


@pytest.mark.parametrize(
    ("text", "structure"),
    [
        ("## Heading\nbody", True),
        ("  # indented heading", True),
        ("rule\n_[a note]_", True),
        ("rule with <!-- a comment -->", True),
        ("Never bluff; check #5175 first.", False),
        ("a rule\nover two lines", False),
        ("", False),
    ],
)
def test_is_structure_matches_any_structure_line(text, structure):
    assert is_structure(text) is structure


def test_every_shipped_steering_block_is_structure():
    """A replace layer carries the shipped sections as its own text, and the
    session-start hook may leave out a heading-less block there as if it were a
    captured rule (#5175). Every shipped block keeps a heading, so none is."""
    shipped = (_ROOT / "src/genesis/identity/STEERING.md").read_text()
    blocks = [b for b in split_blocks(shipped.strip()) if b.strip()]
    assert blocks and all(is_structure(b) for b in blocks)


def test_the_steering_writer_refuses_what_is_structure(tmp_path):
    """The writer and the hook share one predicate: a rule the writer accepts is
    never structure, so the hook may always leave it out."""
    ident = tmp_path / "identity"
    ident.mkdir()
    loader = IdentityLoader(ident)
    assert loader.add_steering_rule("Check the issue before fixing it.")
    assert not loader.add_steering_rule("rule\n## Heading")
    assert not loader.add_steering_rule("rule <!-- x -->")
