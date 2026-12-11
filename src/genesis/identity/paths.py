"""Where an identity file's text comes from: the one resolver every reader uses.

Stdlib only: the SessionStart hook loads this module by file path before the
genesis package is importable (``scripts/genesis_session_context.py``).

Three policies (#2862):

* SEED (SOUL, VOICE): the per-install ``<name>`` if present, else the shipped
  ``<name>.example``.
* LAYER (CONVERSATION, STEERING): the shipped ``<name>`` plus the per-install
  ``<stem>.local.md``, appended after a ``---`` separator. A local file whose
  first line is ``<!-- genesis: replace -->`` replaces the shipped text, and
  the result opens with a line saying so.
* PLAIN (every other name): ``<name>`` as it stands.
"""

from __future__ import annotations

import errno
import fcntl
import os
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

SEED = "seed"
LAYER = "layer"
PLAIN = "plain"

POLICY = {
    "SOUL.md": SEED,
    "VOICE.md": SEED,
    "CONVERSATION.md": LAYER,
    "STEERING.md": LAYER,
}

REPLACE_MARKER = "<!-- genesis: replace -->"
#: A line that is this once stripped separates two blocks (two steering rules).
SEPARATOR = "---"
_LAYER_SEPARATOR = f"\n\n{SEPARATOR}\n\n"
#: A line that could pass for file structure: a heading, an HTML comment (the
#: replace marker is one), or a `_[` note like the resolver's own. The steering
#: writer refuses a rule with one, so a block with one is never a captured rule.
STRUCTURE_LINE = re.compile(r"^\s*(#|_\[)|<!--")


def sources(name: str, identity_dir: Path) -> list[Path]:
    """The existing files ``read_identity`` composes for *name*, in order."""
    # exists(), not is_file(): a directory or other non-file in a file's place
    # is present, so reading it raises and the caller reports it as unreadable.
    path = identity_dir / name
    policy = POLICY.get(name, PLAIN)
    if policy == SEED:
        example = identity_dir / f"{name}.example"
        return [path] if path.exists() else [example] if example.exists() else []
    found = [path] if path.exists() else []
    if policy == LAYER:
        local = local_path(name, identity_dir)
        try:
            local.stat()
        except (FileNotFoundError, NotADirectoryError):
            return found
        except OSError:
            # A failed probe cannot establish absence. Let the read report
            # the failure with this path, including an inaccessible symlink.
            pass
        found.append(local)
    return found


def local_path(name: str, identity_dir: Path) -> Path:
    """The per-install layer file for a LAYER *name*: ``<stem>.local.md``."""
    return identity_dir / f"{Path(name).stem}.local.md"


def _read_bytes(path: Path, flags: int) -> bytes:
    """The bytes of *path*, opened without blocking with extra *flags*; a FIFO, a
    directory or any other non-file raises OSError, and the descriptor is
    closed on every path."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | flags)
    try:
        mode = os.fstat(fd).st_mode
        if stat.S_ISDIR(mode):
            raise IsADirectoryError(errno.EISDIR, "Is a directory", str(path))
        if not stat.S_ISREG(mode):
            raise OSError(errno.EINVAL, "not a regular file", str(path))
        handle = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    try:
        with handle:
            return handle.read()
    except OSError as exc:
        # Every error names its file: a caller that has to search for the bad
        # one may block on the very FIFO that raised.
        if exc.filename is None:
            exc.filename = str(path)
        raise


def _read_text(path: Path) -> str:
    """The text of *path* as ``Path.read_text`` gave it (UTF-8, CRLF and CR read
    as LF), opened without blocking: a FIFO or other non-file raises OSError
    instead of hanging the reader (the reflection bridge calls this inside the
    event loop). Symlinks are followed, as before."""
    try:
        text = _read_bytes(path, 0).decode("utf-8")
    except UnicodeDecodeError as exc:
        exc.filename = str(path)  # see _read_bytes: callers name the file from it
        raise
    return text.replace("\r\n", "\n").replace("\r", "\n")


def is_replace(text: str) -> bool:
    """Whether a local layer's *text* opens with the replace marker (BOM ignored,
    CRLF and CR read as LF, as the resolver reads it)."""
    first = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").partition("\n")[0]
    return first.strip() == REPLACE_MARKER


def _replaces(local: Path) -> bool:
    """Whether the file *local* is a replace layer."""
    return is_replace(_read_text(local))


def effective_sources(name: str, identity_dir: Path) -> list[Path]:
    """The files whose text is actually in force for *name*: ``sources`` minus the
    shipped file a replace layer discards. What a pointer or a notice should name.

    An unreadable local file falls back to ``sources``: the read itself reports it.
    """
    found = sources(name, identity_dir)
    if POLICY.get(name) == LAYER and found and found[-1].name != name:
        try:
            if _replaces(found[-1]):
                return [found[-1]]
        except (OSError, UnicodeDecodeError):
            pass
    return found


def read_identity(name: str, identity_dir: Path, *, strict: bool = False) -> str | None:
    """The text a reader should use for *name*, or None when no file exists.

    If a local layer is unreadable, runtime readers still receive readable
    shipped text and a recovery notice. Editors use strict reads so a degraded
    result cannot become the basis of a write.
    """
    found = sources(name, identity_dir)
    if not found:
        return None
    if POLICY.get(name) != LAYER or found[-1].name == name:
        return _read_text(found[0])
    try:
        return compose(name, *read_layers(name, identity_dir))
    except (OSError, UnicodeDecodeError) as exc:
        if strict or len(found) < 2 or getattr(exc, "filename", None) != str(found[-1]):
            raise
        try:
            shipped = _read_text(found[0])
        except (OSError, UnicodeDecodeError):
            # Both are broken. Report the first failure as the strict reader
            # would have done, and do not claim the defaults are in effect.
            raise exc from None
        local = found[-1].absolute()
        return (
            f"## GENESIS ALERT: `{local.name}` could not be read\n\n"
            f"The shipped {name} remains in effect. Read {local} directly "
            "after repairing the local layer.\n\n"
            f"{shipped}"
        )


def read_layers(name: str, identity_dir: Path) -> tuple[str | None, str | None]:
    """The (shipped, local) texts of a LAYER *name*, read as ``read_identity``
    reads them, so ``compose(name, *read_layers(...))`` is its resolved text.

    None means that file is absent. Under a replace layer the shipped file is
    never opened (it may be unreadable, and its text is not in force) and reads
    as "" when present. Read errors propagate, as in ``read_identity``.
    """
    if POLICY.get(name) != LAYER:
        raise ValueError(f"{name} has no local layer")
    found = sources(name, identity_dir)
    shipped = bool(found) and found[0].name == name
    if not found or found[-1].name == name:
        return (_read_text(found[0]) if shipped else None), None
    local = _read_text(found[-1])
    if not shipped:
        return None, local
    return ("" if is_replace(local) else _read_text(found[0])), local


def split_blocks(text: str) -> list[str]:
    """*text* cut at every separator line: a line that is SEPARATOR once stripped,
    the rule the resolver's layer join uses too. The first block is whatever
    precedes the first separator (a preamble, or a hand-written file's text)."""
    blocks: list[str] = []
    current: list[str] = []
    for line in text.splitlines():
        if line.strip() == SEPARATOR:
            blocks.append("\n".join(current))
            current = []
        else:
            current.append(line)
    blocks.append("\n".join(current))
    return blocks


def is_structure(text: str) -> bool:
    """Whether any line of *text* is a STRUCTURE_LINE."""
    return any(STRUCTURE_LINE.search(line) for line in text.splitlines())


def _replace_note(name: str) -> str:
    return f"_[The shipped {name} is replaced by {Path(name).stem}.local.md.]_"


def compose(name: str, default: str | None, local: str | None) -> str | None:
    """A LAYER name's resolved text from its shipped text and its local layer.

    None for either means that file is absent.
    """
    if local is None:
        return default
    local = local.lstrip("\ufeff")
    first, _, rest = local.partition("\n")
    if first.strip() == REPLACE_MARKER:
        if default is None:
            return rest
        # Say so in the text itself: a replaced STEERING.md drops shipped hard
        # constraints, and git cannot show it (the local file is ignored).
        return f"{_replace_note(name)}\n\n{rest}"
    if not local.strip():
        return default
    if default is None or not default.strip():
        return local
    # Blank lines only: a layer that opens with an indented line (a code block,
    # a nested list item) keeps that indentation.
    body = re.sub(r"\A(?:[ \t]*\n)+", "", local).rstrip()
    # A local file that already opens with the separator needs no second one.
    sep = "\n\n" if body.partition("\n")[0].strip() == SEPARATOR else _LAYER_SEPARATOR
    return default.rstrip() + sep + body + "\n"


def layer_for(name: str, default: str | None, effective: str, *, pinned: bool = False) -> str:
    """The local-layer text that makes *name* resolve to *effective*.

    An edit that only adds after the shipped text becomes an append layer, so
    later shipped changes still arrive; any other edit becomes a replace layer
    (the resolved text then says so). A leading replace note, as a reader was
    shown it, is dropped first, and CRLF or a BOM is normalized. Text equal to
    the shipped file gives "". Empty text over a shipped file raises
    ValueError: an empty replace layer would drop every shipped line.

    *pinned* (the existing layer is a replace layer) keeps a replace a replace
    while the edit still opens with the replace note, as the reader was shown
    it: an unchanged save never lets shipped changes back in. Deleting the
    note is how the owner turns the pin off.
    """
    effective = effective.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    note = _replace_note(name)
    kept_note = effective.startswith(note)
    if kept_note:
        effective = effective[len(note):].lstrip("\n")
    if default is None:
        # No shipped file: the resolver shows the body alone, without a note, so a
        # pinned layer keeps its marker for when the shipped file comes back.
        return f"{REPLACE_MARKER}\n{effective}" if pinned and effective.strip() else effective
    default = default.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    if not effective.strip():
        raise ValueError(f"an empty {name} would drop every shipped line; remove text selectively")
    if pinned and kept_note:
        return f"{REPLACE_MARKER}\n{effective}"
    if effective.strip() == default.strip():
        return ""
    # An append: every shipped line unchanged (trailing whitespace aside), then
    # new lines after it. A `---` the owner typed before the addition, however
    # it is spaced or indented, is the separator the resolver adds anyway.
    shipped = default.rstrip().split("\n")
    edited = effective.split("\n")
    if len(edited) > len(shipped) and all(
        a.rstrip() == b.rstrip() for a, b in zip(shipped, edited, strict=False)
    ):
        added = edited[len(shipped):]
        while added and not added[0].strip():
            added.pop(0)
        if added and added[0].strip() == "---":
            added.pop(0)
            while added and not added[0].strip():
                added.pop(0)
        body = "\n".join(added).rstrip()
        if not body:
            return ""
        return "---\n\n" + body + "\n"
    return f"{REPLACE_MARKER}\n{effective}"


@contextmanager
def locked(identity_dir: Path) -> Iterator[None]:
    """Hold the identity directory's lock: every local-layer writer takes it."""
    fd = os.open(identity_dir, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def read_regular(path: Path) -> str | None:
    """The text of *path*, None when absent; never through a symlink or a non-file."""
    try:
        return _read_bytes(path, os.O_NOFOLLOW).decode("utf-8")
    except FileNotFoundError:
        return None


#: Where write_atomic stages: inside the identity directory (same filesystem, so
#: the swap is atomic), gitignored, and never listed by the identity backup,
#: which reads only the directory's own files.
STAGING_DIR = ".staging"


def write_atomic(path: Path, text: str) -> None:
    """Swap in *text* as a 0600 file, fsynced, staged in the private STAGING_DIR.

    The staging name is fixed per target, so a file left by a killed write is
    overwritten by the next one and nothing has to be swept. Callers hold
    ``locked``, so no two writes share a staging file.
    """
    staging = path.parent / STAGING_DIR
    with suppress(FileExistsError):
        staging.mkdir(mode=0o700)
    if not stat.S_ISDIR(staging.lstat().st_mode):
        raise OSError(f"{staging} is not a directory")
    tmp = staging / (path.name + ".tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            os.fchmod(out.fileno(), 0o600)  # a leftover keeps its old mode through O_TRUNC
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    finally:
        # Gone after a successful replace; a failed write leaves nothing behind.
        with suppress(OSError):
            os.unlink(tmp)
    dir_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)
