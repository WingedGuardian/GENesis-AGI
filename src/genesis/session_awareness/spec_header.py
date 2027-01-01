"""Spec files: what counts as one, how its header is read, and the one writer.

A spec is a file, and the file is its own record: nothing registers it, so
there is no step a session can forget. This module answers three questions
the spec list, the header command and their tests share:

- **What is a spec?** A ``.md`` file directly in the specs folder whose name
  ends ``-design.md``, or that carries at least three of the five spec section
  headings, unless it is a companion (a name with a second dot before ``.md``:
  an analysis report, a pre-amendment copy, a tickets file).
- **What does its header say?** Fields are read ONE LINE AT A TIME, never as
  one YAML document. MEASURED 2026-12-30: a whole-header YAML load failed on
  30 of 66 spec headers on one install and silently shortened another, while a
  line scan read a status word from all 66. A line that is not valid YAML
  must not hide the field on the next line.
- **How is a field changed?** ``set_field`` rewrites exactly one line, leaves
  every other byte as it was, and replaces the file in one step, so a reader
  never sees half of it and the spec's body hash (which skips the header)
  never moves.

Standard library only: the header command runs under a bare interpreter.
"""

from __future__ import annotations

import fcntl
import os
import re
import secrets
import stat
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from genesis.env import genesis_home, output_dir, specs_dir

STATUS_WORDS = ("draft", "approved", "dropped", "superseded")
SECTION_HEADINGS = (
    "decided",
    "ruled out",
    "acceptance",
    "definition of verified",
    "premise checks",
)
SPEC_HEADING_THRESHOLD = 3

_FIELD_LINE = re.compile(r"^([A-Za-z_][A-Za-z0-9_.-]*):(.*)$")
_SETTABLE_FIELD = re.compile(r"^[a-z][a-z0-9_]*$")
_TOPIC = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_HEADING = re.compile(r"^##[ \t]+(?:\d+\.[ \t]*)?(.*?)[ \t]*$")
_FENCE = re.compile(r" {0,3}(`{3,}(?=[^`]*$)|~{3,})(.*)$")
_VERIFIED = re.compile(r"^(\d{4}-\d{2}-\d{2})(?:T(\d{2}):(\d{2})Z)?[ \t]+(\S.*?)[ \t]*$")

_LOCK_NAME = ".spec_header.lock"
_TMP_SUFFIX = ".spec-header.tmp"
_TMP_MAX_AGE_S = 86400


class SpecHeaderError(Exception):
    """A header write the command refuses, with the reason in the message."""


# ── Reading ───────────────────────────────────────────────────────────────────


def _lines(text: str) -> list[str]:
    """The file's lines with any trailing CR removed, for matching only."""
    return [line[:-1] if line.endswith("\r") else line for line in text.split("\n")]


def header_bounds(text: str) -> tuple[int, int] | None:
    """``(0, closing_index)`` of the header's two ``---`` lines, or None.

    A header is the lines between a first line that is exactly ``---`` and the
    next line that is exactly ``---``. A first ``---`` with no closing one is
    no header.
    """
    # Walks line by line and stops at the closing `---`: the spec list calls
    # this for every plan file, and splitting a whole long plan to read its
    # first few lines dominated the list's build time.
    pos, i = 0, 0
    while True:
        end = text.find("\n", pos)
        line = text[pos:] if end < 0 else text[pos:end]
        if line.endswith("\r"):
            line = line[:-1]
        if i == 0 and line != "---":
            return None
        if i > 0 and line == "---":
            return 0, i
        if end < 0:
            return None
        pos, i = end + 1, i + 1


def _strip_quotes(value: str) -> str:
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]
    return value


def read_fields(text: str) -> dict[str, str]:
    """Every top-level header field, first occurrence winning, read per line."""
    bounds = header_bounds(text)
    if bounds is None:
        return {}
    fields: dict[str, str] = {}
    for line in _lines(text)[1 : bounds[1]]:
        m = _FIELD_LINE.match(line)
        if m and m.group(1) not in fields:
            fields[m.group(1)] = _strip_quotes(m.group(2).strip())
    return fields


def _bare_name(word: str) -> str:
    return os.path.basename(word.strip("`'\"").rstrip(".,;:!?)`'\""))


def parse_status(value: str | None) -> tuple[str | None, str | None]:
    """``(status word, replacement spec name)``; the word is None when unreadable.

    The first word counts and the rest is free text. A ``superseded`` status
    names its replacement as the next word, or the word after ``by``.
    """
    words = (value or "").split()
    if not words or words[0] not in STATUS_WORDS:
        return None, None
    word = words[0]
    replacement = None
    if word == "superseded" and len(words) > 1:
        after_by = words[2] if len(words) > 2 else ""
        is_by = words[1].lower().rstrip(":") == "by"
        replacement = _bare_name(after_by if is_by else words[1]) or None
    return word, replacement


@dataclass(frozen=True)
class Verified:
    """A ``verified`` value as read: whether it counts, and if so until when."""

    counts: bool
    reason: str | None = None
    # A linked pull request merged AFTER this instant takes the spec out of
    # `verified`. A date-only value covers its whole UTC day.
    deadline: datetime | None = None
    evidence: Path | None = None


def parse_verified(value: str | None) -> Verified:
    """Read a ``verified`` value: a UTC date or date-and-time, then an evidence path.

    The path is absolute or starts ``~/`` and must exist on this install.
    """
    if not value or not value.strip():
        return Verified(False, "empty")
    m = _VERIFIED.match(value.strip())
    if m is None:
        return Verified(False, "not a date followed by a path")
    try:
        day = date.fromisoformat(m.group(1))
    except ValueError:
        return Verified(False, f"not a real date: {m.group(1)}")
    if m.group(2) is not None:
        hour, minute = int(m.group(2)), int(m.group(3))
        if hour > 23 or minute > 59:
            return Verified(False, "not a real time")
        deadline = datetime(day.year, day.month, day.day, hour, minute, tzinfo=UTC)
    else:
        deadline = datetime(day.year, day.month, day.day, tzinfo=UTC) + timedelta(
            days=1, microseconds=-1
        )
    raw = m.group(4)
    if not (raw.startswith("/") or raw.startswith("~/")):
        return Verified(False, "evidence path is not absolute or ~/")
    evidence = Path(os.path.expanduser(raw))
    # stat() rather than is_file(): from Python 3.14 is_file() answers False for
    # every OSError, which would report an unreadable file as missing.
    try:
        mode = evidence.stat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        return Verified(False, "evidence file does not exist")
    except OSError:
        return Verified(False, "evidence file cannot be read")
    if not stat.S_ISREG(mode):
        return Verified(False, "evidence file does not exist")
    return Verified(True, None, deadline, evidence)


def count_spec_headings(text: str) -> int:
    """How many of the five spec section headings the text carries.

    Level-2 headings only, outside fenced code blocks, after an optional
    number prefix such as ``3.``, compared in any case.
    """
    found: set[str] = set()
    fence = ""
    for line in _lines(text):
        # Only a heading (`#`) or a fence (backticks or tildes, indented by up
        # to three spaces) changes anything; skip every other line unread.
        if line[:1] not in ("#", "`", "~", " "):
            continue
        m = _FENCE.match(line)
        if m and not fence:
            fence = m.group(1)
            continue
        if (
            m
            and m.group(1)[0] == fence[0]
            and len(m.group(1)) >= len(fence)
            and not m.group(2).strip()
        ):
            fence = ""
            continue
        if fence:
            continue
        h = _HEADING.match(line)
        if h:
            title = h.group(1).lower()
            for name in SECTION_HEADINGS:
                if title.startswith(name):
                    found.add(name)
    return len(found)


def is_companion(name: str) -> bool:
    """A name with a second dot before ``.md`` belongs to another spec."""
    return name.endswith(".md") and "." in name[:-3]


def classify(name: str, text: str | None) -> str:
    """``"spec"``, ``"companion"`` or ``"other"`` for a file in the specs folder.

    ``text`` is read only for a name the ``-design.md`` rule does not settle;
    pass None when it is not needed or could not be read.
    """
    if not name.endswith(".md"):
        return "other"
    if is_companion(name):
        return "companion"
    if name.endswith("-design.md"):
        return "spec"
    if text is not None and count_spec_headings(text) >= SPEC_HEADING_THRESHOLD:
        return "spec"
    return "other"


# ── Writing ───────────────────────────────────────────────────────────────────


def non_durable_places() -> dict[str, Path]:
    """Folders whose files do not stay: evidence there would vanish later."""
    return {
        "the held-verification folder": output_dir() / "pr-verifications" / "awaiting-review",
        "the Claude temp folder": genesis_home() / "cc-tmp",
        "a temporary folder (~/tmp)": Path.home() / "tmp",
        "a temporary folder (/tmp)": Path("/tmp"),  # noqa: S108 — refused, never written
        "the process temp folder": Path(tempfile.gettempdir()),
    }


def _held_or_temporary(path: Path) -> str | None:
    """Why ``path`` is not durable evidence, or None.

    A held closing document is deleted when the owner releases it, and the
    temporary folders are swept; a ``verified`` line pointing there would stop
    counting by itself later.
    """
    try:
        resolved = path.resolve()
    except OSError:
        return "evidence path cannot be resolved"
    for label, place in non_durable_places().items():
        try:
            if resolved.is_relative_to(place.resolve()):
                return f"evidence is under {label}, which does not keep files"
        except OSError:
            continue
    # The older name for a held closing document; a validator moves these into
    # the held-verification folder when it finds them.
    try:
        legacy = (output_dir() / "validator-runs").resolve()
    except OSError:
        legacy = None
    if legacy and resolved.parent == legacy and resolved.name.startswith("awaiting-review-"):
        return "evidence is a held closing document, which is moved and then deleted"
    return None


def check_value(field: str, value: str) -> None:
    """Refuse a value the header command must not write (spec AM-2)."""
    if not _SETTABLE_FIELD.fullmatch(field):
        raise SpecHeaderError(f"not a header field name: {field!r}")
    if "\n" in value or "\r" in value:
        raise SpecHeaderError("a header value is one line")
    if field == "status" and parse_status(value)[0] is None:
        raise SpecHeaderError(f"status must start with one of: {', '.join(STATUS_WORDS)}")
    if field == "verified":
        v = parse_verified(value)
        if not v.counts:
            raise SpecHeaderError(f"verified would not count: {v.reason}")
        reason = _held_or_temporary(v.evidence)
        if reason:
            raise SpecHeaderError(reason)


def apply_field(text: str, field: str, value: str | None) -> str:
    """The text with one header field set (or removed when ``value`` is None).

    A field is its line plus any indented or ``- `` child lines under it (a
    nested ``pinned:`` block). Setting replaces the first such block with one
    line; removing drops every block of that field, so a duplicate cannot start
    counting once the first is gone. Every other byte stays. With no header, one
    is added above the body, which the body hash skips.

    A file with CR line endings is refused: the spec-analyze body-hash recipe
    does not strip CR, so it cannot see such a file's header and any header
    write would move the hash (plan PC-1).
    """
    if "\r" in text:
        raise SpecHeaderError(
            "the file has CR line endings; the body-hash recipe cannot see its header"
        )
    lines = text.split("\n")
    bounds = header_bounds(text)
    if bounds is None:
        if lines and lines[0] == "---":
            raise SpecHeaderError(
                "the header has no closing --- line; fix it before setting a field"
            )
        if value is None:
            return text
        return f"---\n{field}: {value}\n---\n" + text
    end = bounds[1]
    blocks: list[tuple[int, int]] = []
    i = 1
    while i < end:
        m = _FIELD_LINE.match(lines[i])
        # A child line is indented, or a `- ` list item under a key with no
        # value of its own; blank lines between children stay in the block.
        opens_list = bool(m) and not m.group(2).strip()

        def is_child(line: str, opens_list: bool = opens_list) -> bool:
            return line[:1] in (" ", "\t") or (opens_list and line.startswith("- "))

        j = i + 1
        while j < end:
            if is_child(lines[j]):
                j += 1
                continue
            k = j
            while k < end and lines[k] == "":
                k += 1
            if k > j and k < end and is_child(lines[k]):
                j = k
                continue
            break
        if m and m.group(1) == field:
            blocks.append((i, j))
        i = j if m else i + 1
    if value is None:
        for start, stop in reversed(blocks):
            del lines[start:stop]
        return "\n".join(lines)
    if blocks:
        start, stop = blocks[0]
        lines[start:stop] = [f"{field}: {value}"]
        return "\n".join(lines)
    lines.insert(end, f"{field}: {value}")
    return "\n".join(lines)


def _sweep_leftover_temps(folder: Path, now: float) -> None:
    """Remove this command's own temp files left by a killed run, after a day."""
    try:
        entries = list(os.scandir(folder))
    except OSError:
        return
    for e in entries:
        if e.name.startswith(".") and e.name.endswith(_TMP_SUFFIX):
            try:
                if now - e.stat(follow_symlinks=False).st_mtime > _TMP_MAX_AGE_S:
                    os.unlink(e.path)
            except OSError:
                continue


class _FolderLock:
    def __init__(self, folder: Path):
        self._path = folder / _LOCK_NAME
        self._fh = None

    def __enter__(self):
        self._fh = open(self._path, "a")  # noqa: SIM115 — held for the block
        fcntl.flock(self._fh, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        self._fh.close()


def _write_temp(folder: Path, name: str, data: bytes, mode: int) -> Path:
    tmp = folder / f".{name}.{secrets.token_hex(4)}{_TMP_SUFFIX}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view) :]
        os.fsync(fd)
    finally:
        os.close(fd)
    os.chmod(tmp, mode)
    return tmp


def resolve_spec(name: str, folder: Path | None = None) -> Path:
    """The spec file a command names: a bare file name in the specs folder."""
    folder = folder or specs_dir()
    if not name or os.path.basename(name) != name:
        raise SpecHeaderError("name the spec by its file name alone, without a folder")
    path = folder / name
    if path.is_symlink():
        raise SpecHeaderError(f"{name} is a symlink; the command writes only real files")
    if not path.is_file():
        raise SpecHeaderError(f"no such spec in {folder}: {name}")
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise SpecHeaderError(f"cannot read {name}: {exc}") from exc
    if classify(name, text) != "spec":
        raise SpecHeaderError(f"{name} is not a spec (a -design.md name, or three spec sections)")
    return path


def set_field(name: str, field: str, value: str | None, *, folder: Path | None = None) -> bool:
    """Set one header field of one spec; ``value=None`` removes it.

    Returns True when the file changed. Refuses, and writes nothing, when the
    file's identity or bytes changed between the read and the replace. That
    narrows the window in which another writer's edit could be lost to the
    instant between that last check and the replace; a writer that does not
    take the folder lock cannot be excluded entirely.
    """
    folder = folder or specs_dir()
    if not folder.is_dir():
        raise SpecHeaderError(f"the specs folder does not exist: {folder}")
    if value is not None:
        check_value(field, value)
    elif not _SETTABLE_FIELD.fullmatch(field):
        raise SpecHeaderError(f"not a header field name: {field!r}")
    with _FolderLock(folder):
        _sweep_leftover_temps(folder, time.time())
        path = resolve_spec(name, folder)
        before = os.lstat(path)
        data = path.read_bytes()
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise SpecHeaderError(f"{name} is not UTF-8") from exc
        new = apply_field(text, field, value)
        if new == text:
            return False
        tmp = _write_temp(folder, name, new.encode("utf-8"), before.st_mode & 0o7777)
        try:
            # The bytes as well as the identity: a same-size edit inside one
            # timestamp tick keeps mtime, size and inode alike.
            now = os.lstat(path)
            if now.st_ino != before.st_ino or path.read_bytes() != data:
                raise SpecHeaderError(
                    f"{name} changed while it was being written; nothing was written"
                )
            os.replace(tmp, path)
        finally:
            if tmp.exists():
                tmp.unlink()
    return True


def new_spec(
    topic: str, title: str, *, folder: Path | None = None, today: date | None = None
) -> Path:
    """Create ``<today>-<topic>-design.md`` in the specs folder, refusing an existing name."""
    folder = folder or specs_dir()
    if not _TOPIC.fullmatch(topic):
        raise SpecHeaderError(
            "the topic is lower-case letters, digits and hyphens, starting with a letter or digit"
        )
    if not title.strip() or "\n" in title or "\r" in title:
        raise SpecHeaderError("the title is one non-empty line")
    try:
        folder.mkdir(parents=True, exist_ok=True)  # the first spec on an install
    except OSError as exc:
        raise SpecHeaderError(f"the specs folder cannot be created: {folder} ({exc})") from exc
    day = (today or datetime.now(UTC).date()).isoformat()
    name = f"{day}-{topic}-design.md"
    body = f"---\nstatus: draft\nupdated: {day}\n---\n\n# {title.strip()}\n"
    with _FolderLock(folder):
        _sweep_leftover_temps(folder, time.time())
        tmp = _write_temp(folder, name, body.encode("utf-8"), 0o644)
        try:
            # A hard link to the final name refuses an existing file, and a run
            # killed before it leaves no partial spec under the real name.
            os.link(tmp, folder / name)
        except FileExistsError as exc:
            raise SpecHeaderError(f"{name} already exists") from exc
        finally:
            tmp.unlink()
    return folder / name
