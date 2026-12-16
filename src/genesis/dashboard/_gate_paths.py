"""Where the approval gate's files live, and what touching a path would do
to what the gate loads.

Shared by every dashboard route that writes, moves or removes files (the file
browser, the config editor, the settings page) and by the identity layer save,
so each judges the gate's lookup chain the same way.
"""

from __future__ import annotations

import os
from pathlib import Path

from genesis.util.resolve import resolve_refusing_loops


def _resolve_or_none(path: Path) -> Path | None:
    """``path.resolve()``, or None when it cannot be resolved (a symlink loop)."""
    try:
        return resolve_refusing_loops(path)
    except (OSError, RuntimeError):
        return None


def _gate_files() -> list[Path]:
    """The files the approval gate loads: its policy and both overlay spots."""
    from genesis._config_overlay import _user_config_dir
    from genesis.autonomy.cli_policy import _CONFIG_PATH

    name = _CONFIG_PATH.with_suffix(".local.yaml").name
    return [_CONFIG_PATH, _CONFIG_PATH.with_suffix(".local.yaml"), _user_config_dir() / name]


_MAX_LINK_HOPS = 40  # the kernel's own limit on links followed in one lookup


def _lookup_entries(path: Path, hops: list[int] | None = None) -> set[Path] | None:
    """Every directory entry the loader passes through to open *path*: each
    component of it, and of every symlink followed on the way, named with its
    parent directory resolved. Moving any directory that holds one of these
    breaks the lookup, even when the final file lives somewhere else entirely
    (a symlinked overlay, a linked config directory). None when the chain
    cannot be followed (a loop).

    The walk takes the parts as spelled, never ``abspath``: the kernel follows
    ``link`` in ``link/../x`` before going up, while a textual collapse drops
    ``link`` and the directory it points into. ``current`` is always fully
    resolved, so ``..`` is its parent, exactly as the kernel takes it."""
    hops = hops if hops is not None else [0]
    entries: set[Path] = set()
    raw = path if path.is_absolute() else Path.cwd() / path
    current = Path(raw.anchor)
    for part in raw.parts[1:]:
        if part == ".":
            continue
        if part == "..":
            current = current.parent
            continue
        entry = current / part
        entries.add(entry)
        try:
            link = current / os.readlink(entry)
        except OSError:
            link = None  # not a link (or unreadable as one): a plain entry
        if link is not None:
            hops[0] += 1
            if hops[0] > _MAX_LINK_HOPS:
                return None
            followed = _lookup_entries(link, hops)
            resolved = _resolve_or_none(entry)
            if followed is None or resolved is None:
                return None
            entries |= followed
            current = resolved
        else:
            current = entry
    return entries


def _touches_gate(path: Path) -> bool:
    """*path* is one of the approval gate's files, or a directory holding one.
    The browser never writes, creates, deletes or renames them: the gate is
    changed on the settings page, which asks before turning it off.

    "Holding" means on the loader's lookup path, not only above the resolved
    file: a user overlay that is a symlink to a file elsewhere disappears from
    ``_resolve_overlay_path`` when the directory holding the LINK is renamed."""
    target = _resolve_or_none(path)
    if target is None:
        return True  # unresolvable: refuse rather than guess
    for gate in _gate_files():
        entries = _lookup_entries(gate)
        if entries is None:
            continue  # a looping link: the loader cannot read it either
        resolved = _resolve_or_none(gate)
        if resolved is not None:
            entries.add(resolved)
        if any(target == entry or entry.is_relative_to(target) for entry in entries):
            return True
    return False


def created_by_mkdir(path: Path) -> list[Path]:
    """The directories ``path.mkdir(parents=True)`` would create, deepest first.

    A write site judges each of them with ``_touches_gate``: creating a
    missing ancestor (an uploads root, say) can make a dormant overlay link
    that runs through it readable. The walk is on the resolved path, the one
    mkdir acts on, so a dangling link's missing target is listed too; a path
    that cannot be resolved is returned as is, which ``_touches_gate`` refuses."""
    resolved = _resolve_or_none(path)
    if resolved is None:
        return [path]
    created = []
    while not os.path.lexists(resolved) and resolved != resolved.parent:
        created.append(resolved)
        resolved = resolved.parent
    return created


def on_gate_chain(entry: Path) -> bool:
    """Replacing or removing *entry* (the entry itself, a link as a link)
    would change what the gate loads: it, or the file it resolves to, is one
    of the gate's files or on the loader's lookup path to one
    (``_touches_gate``), or the entry is itself a link that lookup passes
    through. *entry* is named with its parent directory resolved, as
    ``_lookup_entries`` names entries."""
    if _touches_gate(entry):
        return True
    return any(entry in (_lookup_entries(gate) or set()) for gate in _gate_files())
