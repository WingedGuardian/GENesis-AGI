"""General-purpose file browser routes.

Provides directory listing, file read/write/create/rename/delete for the
dashboard.  Restricted to an allowlist of root directories for security.
"""

from __future__ import annotations

import contextlib
import errno
import logging
import os
import re
import stat
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

from flask import Response, jsonify, make_response, request, send_file
from werkzeug.datastructures import FileStorage

from genesis.dashboard import _identity_layer as identity_layer
from genesis.dashboard import _tracked_edit as tracked_edit
from genesis.dashboard._blueprint import blueprint
from genesis.dashboard._gate_paths import _resolve_or_none, _touches_gate, created_by_mkdir
from genesis.dashboard.auth import (
    api_mutation_auth_disabled,
    has_internal_bearer,
    has_verified_credential,
    is_authenticated,
)
from genesis.security.credential_names import (
    CREDENTIAL_FILE_NAMES as _BLOCKED_NAMES,
)
from genesis.security.credential_names import (
    is_credential_component as _is_credential_component,
)
from genesis.security.credential_names import (
    names_a_secret as _names_a_secret,
)
from genesis.util.resolve import resolve_refusing_loops

logger = logging.getLogger(__name__)

# ── Allowed roots ─────────────────────────────────────────────────────

_HOME = Path.home()
_ALLOWED_ROOTS: list[Path] = [
    _HOME / "genesis",
    _HOME / ".genesis",
    _HOME / ".claude",
]

# Files that must never be read or written via the browser: _BLOCKED_NAMES,
# imported above from genesis.security.credential_names (shared with locate).



_MAX_FILE_SIZE = 2 * 1024 * 1024  # 2 MB read/write limit
_MAX_UPLOAD_SIZE = 50 * 1024 * 1024  # 50 MB upload limit
_UPLOAD_DIR = _HOME / ".genesis" / "uploads"

# Sanitize filenames: allow alphanumeric, dots, hyphens, underscores, spaces.
_SAFE_FILENAME_RE = re.compile(r"[^a-zA-Z0-9._\- ]")
_MAX_FILENAME_LEN = 255


def _sanitize_filename(name: str) -> str:
    """Sanitize an uploaded filename to prevent path traversal."""
    name = Path(name).name
    name = _SAFE_FILENAME_RE.sub("_", name)
    name = name.strip(". ")
    if len(name) > _MAX_FILENAME_LEN:
        stem = Path(name).stem[: _MAX_FILENAME_LEN - len(Path(name).suffix) - 1]
        name = stem + Path(name).suffix
    return name or "unnamed"


def _deduplicate_filename(directory: str, name: str) -> str:
    """If *name* already exists in *directory*, append -1, -2, etc."""
    if not _directory_entry_exists(directory, name):
        return name
    stem = Path(name).stem
    suffix = Path(name).suffix
    counter = 1
    while _directory_entry_exists(directory, f"{stem}-{counter}{suffix}"):
        counter += 1
    return f"{stem}-{counter}{suffix}"


def _directory_entry_exists(directory: str, filename: str) -> bool:
    """Test occupancy of *filename* in the upload *directory*, including dangling links.

    The candidate is normalised and proven to lie inside the uploads root, and
    directly inside *directory*, BEFORE it reaches the filesystem; anything else
    raises ``PermissionError``, which the upload route reports as a 400
    "Could not save file" with nothing written.
    ``lstat`` needs only search permission on the directory, so a write-and-search
    only uploads directory still deduplicates.
    """
    candidate = os.path.normpath(os.path.join(directory, filename))
    if not candidate.startswith(os.path.realpath(_UPLOAD_DIR).rstrip(os.sep) + os.sep):
        raise PermissionError("upload name leaves the uploads directory")
    if os.path.dirname(candidate) != directory:
        raise PermissionError("upload name is not a plain file name")
    try:
        os.lstat(candidate)
    except FileNotFoundError:
        return False
    return True


def _sanitize_relpath(relpath: str | None) -> list[str]:
    """Split a client-supplied relative path into traversal-safe segments.

    Used by folder uploads to preserve directory structure under the uploads
    root. Each segment is reduced to its basename, run through the filename
    charset filter, and stripped of leading/trailing dots/spaces — so empty,
    ``.``, and ``..`` segments collapse away and can never escape the base
    directory. Returns ``[]`` for empty/invalid input.
    """
    segments: list[str] = []
    for raw in re.split(r"[\\/]+", relpath or ""):
        seg = _SAFE_FILENAME_RE.sub("_", Path(raw).name).strip(". ")
        if seg and len(seg) <= _MAX_FILENAME_LEN:
            segments.append(seg)
    return segments


#: SQLite databases and the sidecars a live connection keeps beside them.
#:
#: These must never be opened by a file route, and the reason is not privacy —
#: it is that OPENING ONE CORRUPTS IT. POSIX releases every record lock a process
#: holds on a file the moment that process closes ANY descriptor to it, not
#: merely the descriptor that took the lock. SQLite's unix VFS defers its own
#: closes to defend against this but cannot see a descriptor opened by other
#: code in the same process — and these routes run inside genesis-server, which
#: holds SQLite's locks on the live database.
#:
#: So a single read drops the server's lock. The next short-lived opener then
#: takes an exclusive lock, concludes it is the last connection, checkpoints its
#: partial view into the main file and unlinks the -wal/-shm, while the server
#: keeps writing through descriptors whose directory entries are gone. MEASURED:
#: an in-process open/close of a live ``-shm`` took its locks 2 -> 0, and the
#: same mechanism malformed a production database in under two minutes.
#:
#: NOT AN AUTH QUESTION. An authenticated read performs the identical open and
#: drops the identical locks — the owner browsing data/ in the dashboard's own
#: Files tab would do it. Authentication changes who can trigger it, never what
#: it does, so the block belongs on the FILE, not on the caller.
#:
#: NOTHING HERE OPENS OR STATS THE CALLER'S PATH, and that constraint is the
#: design rather than an implementation detail. It was learned the expensive way.
#: Earlier revisions added an identity check (comparing inodes against
#: ``/proc/self/fd``) and a content probe (reading the SQLite magic). The content
#: probe OPENED the live database inside the server — the exact operation this
#: guard exists to prevent — and was reachable whenever the identity check failed
#: open, which it does when ``/proc`` is unreadable and when the configured
#: database has no extension. Review REPRODUCED the consequence: a second process
#: acquired the previously-blocked write lock immediately after that probe
#: closed. A guard whose fallback performs the harm is worse than a guard with a
#: known gap, so both layers were removed rather than patched again.
#:
#: What remains cannot misfire, because it never touches the file:
#:   1. the CONFIGURED database path and everything beside it — read from config
#:      rather than guessed, so it covers the main database under any name
#:      including no extension at all, plus every sidecar;
#:   2. a name-suffix rule, for databases living elsewhere.
#:
#: STATED GAP, because pretending otherwise is what produced the removed code: a
#: database OUTSIDE the data directory under a name the suffix rule does not
#: recognise is NOT covered. MEASURED by walking the three allowed roots and
#: reading the SQLite magic — **211 SQLite files, 22 of them uncovered**, and
#: that is a LOWER bound because the walk skipped ``.git``/``.venv`` and
#: swallowed permission errors. The managed browser profile's ``Cookies``,
#: ``History`` and ``Web Data`` are three of the 22, not the whole of it; an
#: earlier draft of this note said three, which understated the gap by a factor
#: of seven. A HARDLINK to the configured database defeats BOTH rules and is a
#: 23rd shape the enumeration cannot see at all.
#:
#: Closing that needs a registry of the databases the server actually opens,
#: which two independent reviewers converged on and which is tracked separately.
#: It is deliberately NOT approximated here with a third heuristic.
#:
#: Accepted cost, stated: an archived database copy matching a suffix is blocked
#: even though opening one cannot affect the live file's locks. These are binary
#: files a text route would mangle anyway.

#: Bound on the rename guard's directory walk. A rename is a rare, interactive
#: operation, so the cost only ever lands on a human who asked for it; the bound
#: exists so a pathological tree cannot stall a request thread, not to save time
#: on the common case.
_RENAME_SCAN_MAX_ENTRIES = 20_000
_RENAME_SCAN_MAX_GIT_CANDIDATES = 16

#: Latch so an unreadable database config warns ONCE per process rather than on
#: every request. Measured: 50 requests produced 50 warnings, each with a full
#: traceback — which buries the signal it exists to raise.
_identity_failure_logged = False

_SQLITE_DB_SUFFIXES = (".db", ".db3", ".sqlite", ".sqlite3")
_SQLITE_SIDECAR_SUFFIXES = ("-wal", "-wal2", "-shm", "-journal")
#: SQLite's multi-database master journal: ``<db>-mj<8 hex><8 hex>``.
_MASTER_JOURNAL_RE = re.compile(r"-mj[0-9a-f]{4,}$", re.IGNORECASE)


def _is_sqlite_artifact(name: str) -> bool:
    """Is *name* a SQLite database, or a sidecar of one?

    Name-based and therefore incomplete by construction — see the note above.
    Covers databases outside the configured data directory; the authoritative
    check for the configured one is :func:`_in_configured_database_area`.
    """
    lowered = name.lower()
    lowered = _MASTER_JOURNAL_RE.sub("", lowered)
    for sidecar in _SQLITE_SIDECAR_SUFFIXES:
        if lowered.endswith(sidecar):
            lowered = lowered[: -len(sidecar)]
            break
    return lowered.endswith(_SQLITE_DB_SUFFIXES)


def _configured_db_identity() -> tuple[Path | None, Path | None]:
    """Resolve the configured database once: ``(db_path, area)``.

    ``area`` is the directory whose whole contents are refused, or None when
    directory-scoping would be too broad to apply (see below). ``db_path`` is
    None when config cannot be read at all.

    THIS TOUCHES THE FILESYSTEM. ``Path.resolve()`` is realpath — it walks and
    stats every component. An earlier revision of this module claimed the
    configured-area check was "pure path arithmetic"; MEASURED, it is 265.5 us
    per call against 30.3 us for the arithmetic alone. That is why the result is
    computed ONCE and handed to the rename walk rather than recomputed per
    child, where it cost ~5.3s at the 20,000-entry scan bound.

    DIRECTORY-SCOPING IS ONLY APPLIED WHERE IT IS MEANINGFUL: when the
    database's parent lies STRICTLY INSIDE an allowed root. Anywhere else,
    refusing "everything beside the database" refuses an entire allowed root:

    * ``~/genesis/genesis.db`` — the parent IS a root, so everything beside it
      is everything in that root.
    * ``~/genesis.db`` — the parent is an ANCESTOR of all three roots, so it
      denies all of them at once. Review (Devin) found this one after the first
      was fixed, which is the tell: the first fix answered the INSTANCE
      (``parent == root``) and left the class. The predicate below answers the
      class, so a third arrangement of the same shape cannot appear.

    Where scoping does not apply, ``area`` is None and the database's sidecars
    are covered by an ANCHORED name prefix instead.

    A RELATIVE configured path is resolved, not refused, and that is deliberate.
    ``genesis.env.genesis_db_path`` returns the configured value unresolved, and
    the server opens the database by resolving that same relative value from
    that same working directory — and THIS CODE RUNS IN THAT PROCESS. So
    ``resolve()`` here names the same file the server has open, by construction.
    An earlier revision of this function refused relative paths as "meaningless";
    review EXECUTED it and found the opposite: identity went ``(None, None)``,
    the name rule missed a database called ``store``, and ``_is_allowed``
    returned True FOR THE LIVE DATABASE — turning a 403 into a fail-open on the
    one file this module exists to protect.

    Failing to establish identity returns ``(None, None)`` and is LOGGED rather
    than silent. The name rule still runs behind it, so this declines to add a
    reason rather than opening anything — but an install whose config cannot be
    read is running with the authoritative half of this guard switched off, and
    that should not be discoverable only by reading the source.
    """
    global _identity_failure_logged
    try:
        from genesis.env import genesis_db_path

        db_path = resolve_refusing_loops(genesis_db_path())
    except Exception:
        # This is inside the try on purpose: it raises on a symlink loop, and an
        # earlier revision left
        # it outside, so the documented "(None, None) on failure" contract
        # became a 500 out of every route.
        if not _identity_failure_logged:
            _identity_failure_logged = True
            logger.warning(
                "file routes: configured database path unreadable — the name "
                "rule is now the only database check, so a database under an "
                "unrecognised name is NOT protected. Logged once per process.",
                exc_info=True,
            )
        return (None, None)

    parent = db_path.parent
    strictly_inside_a_root = any(
        parent != root and parent.is_relative_to(root)
        for root in _resolved_allowed_roots()
    )
    area: Path | None = parent if strictly_inside_a_root else None
    return (db_path, area)


def _in_configured_database_area(
    resolved: Path, identity: tuple[Path | None, Path | None] | None = None
) -> bool:
    """Is *resolved* the configured database, or anything beside it?

    The one AUTHORITATIVE check here: the path comes from config, not from a
    guess about names, so it covers the main database under any spelling —
    including the extensionless form ``genesis.env`` explicitly supports — and
    every sidecar it keeps in the same directory, present or future.

    Directory-scoped where it can be. A database keeps company: ``-wal``,
    ``-shm``, ``-journal``, master journals, pre-restore copies. Enumerating
    those by name is the approach that kept coming up short, and a dedicated
    data directory holds nothing a file browser needs to open anyway.

    Pass *identity* to reuse one resolution across many calls; the rename walk
    does, because resolving per child is what made it slow.
    """
    db_path, area = identity if identity is not None else _configured_db_identity()
    if db_path is None:
        return False
    if resolved == db_path:
        return True
    if area is not None:
        return resolved.is_relative_to(area)
    # The database sits directly in an allowed root, so "the directory beside
    # it" is the whole root and cannot be refused wholesale. Cover its sidecars
    # by their own name — NOT a new guess about what a database looks like, but
    # the configured name plus whatever SQLite appends to it.
    #
    # ANCHORED on the separator, and that is not fussiness. A bare
    # `startswith(db_path.name)` matches every CONTINUATION of the name: with a
    # database called `x`, review EXECUTED it and found `xyz.txt`,
    # `xtra-notes.md` and `xylophone.py` all blocked — the same over-blocking
    # the directory exemption above exists to undo, reintroduced three lines
    # later and spread across a whole allowed root. Every real sidecar is
    # `<name>-wal`, `<name>-shm`, `<name>-journal`, `<name>-mj<hex>` or a
    # `<name>.`-prefixed copy, so anchoring loses none of them.
    if resolved.parent != db_path.parent:
        return False
    return resolved.name == db_path.name or resolved.name.startswith(
        (db_path.name + "-", db_path.name + ".")
    )


def _directory_rename_refusal(directory: Path) -> str | None:
    """Return the reason a directory with protected descendants cannot move.

    Used by the rename guard: moving a directory relocates its contents without
    ever opening them, so the leaf-name checks in :func:`_is_allowed` cannot see
    it. Walks rather than globbing one level, because ``data/`` could be renamed
    by way of its parent.

    Bounded at ``_RENAME_SCAN_MAX_ENTRIES`` and fails CLOSED on the bound: a
    directory too large to scan is refused rather than waved through, since the
    only thing being refused is a rename the operator can perform another way.

    Uses ``os.scandir`` rather than ``Path.rglob``. That is not a style choice:
    ``rglob`` SILENTLY OMITS directories it cannot descend into, so this function
    could return False having never looked at part of the tree while its
    docstring claimed to fail closed. Review named the case — if the server holds
    ``tree/private/live.db`` and ``private`` loses search permission, renaming
    ``tree`` was permitted and relocated a live database. An unreadable subtree
    now refuses, which is what "fails closed" has to mean.

    Classifies database children by name. A HEAD entry can additionally identify
    a candidate Git administrative directory with a nonstandard name. An earlier revision
    consulted ``/proc/self/fd`` per child — O(entries x
    descriptors), measured at ~6s for 5,000 files against 300 descriptors on a
    request thread — and then read each one's header, which meant a rename
    request could itself drop the server's locks. Walking a directory is not a
    reason to touch every file in it.

    The configured-database identity is resolved ONCE, before the walk, and
    reused for every child. Resolving it per child is realpath per child —
    MEASURED at 265.5 us, i.e. ~5.3s at the entry bound — which is the same
    per-child-filesystem-work mistake in a cheaper disguise, in the function
    whose own docstring condemns it.
    """
    identity = _configured_db_identity()
    seen = 0
    git_candidates = 0
    stack = [directory]
    while stack:
        current = stack.pop()
        # Iterate the scandir handle DIRECTLY rather than materialising it with
        # `list(it)` first. The bound below is what makes this safe on a hostile
        # tree, and a bound checked after the allocation is not a bound: review
        # (Devin) pointed out that a directory of a million entries built a
        # million `DirEntry` objects before the counter reached 20,001 and
        # refused. The OSError handler now wraps the ITERATION too, because
        # scandir can raise part-way through, not only at open.
        try:
            with os.scandir(current) as it:
                for entry in it:
                    seen += 1
                    if seen > _RENAME_SCAN_MAX_ENTRIES:
                        return "Directory is too large to inspect safely"
                    if _is_git_metadata(Path(entry.name)):
                        return "Directory contains Git metadata"
                    if entry.name.upper() == "HEAD" and _has_git_admin_layout(current):
                        git_candidates += 1
                        if git_candidates > _RENAME_SCAN_MAX_GIT_CANDIDATES:
                            return "Directory contains too many Git metadata candidates to inspect safely"
                        if _probe_git_admin_directory(current):
                            return "Directory contains Git metadata"
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                    except OSError:
                        return "Directory could not be inspected safely"
                    if _is_sqlite_artifact(entry.name) or _in_configured_database_area(
                        Path(entry.path), identity
                    ):
                        return "Directory contains a live database"
        except OSError:
            # Cannot inspect it, so cannot clear it. Refuse.
            return "Directory could not be inspected safely"
    return None


def _auth_or_403():
    """Return a 403 response tuple if not authenticated, else None.

    Mirrors ``references.py``. Every route in this module reaches the operator's
    filesystem — read, write, rename, delete, download, upload — and the module
    previously carried no auth check at all: the blueprint gate exempts
    ``/api/*`` and the app-level gate exempts GET, so a password-protected
    install served its filesystem to any anonymous caller that could reach the
    port.

    ``is_authenticated`` is deliberate, and it is the only credential predicate
    this module could use: it returns True when no password is configured, so
    this gate is INERT on a passwordless install and no operator loses access
    they had.

    What that leaves uncovered, stated plainly rather than implied away. The
    credential vocabulary in ``_is_allowed`` is a DISCLOSURE control — it
    governs which paths are addressable, so it narrows what a passwordless
    install hands out, and it does nothing whatever for the write routes. On an
    install with no password, ``write``/``create``/``rename``/``delete``/
    ``upload`` remain open to anyone who can reach the port, and an ordinary
    non-credential path is the one that matters there: ``~/.claude`` holds hook
    configuration, ``~/genesis`` holds the source the server imports. That
    exposure is a property of choosing not to configure a credential, it
    predates this gate, and nothing in this module can close it — the operator
    has declined to supply the thing a gate would check.

    The operator's mutation kill switch (``GENESIS_DASHBOARD_API_AUTH=off``)
    reopens the MUTATING routes here exactly as it does at the app-level
    mutation gate, so the documented escape hatch still restores a legacy
    machine caller. Reads stay behind this gate whatever the switch says: the
    switch was never a disclosure control.
    """
    if is_authenticated() or has_internal_bearer():
        return None
    if request.method not in ("GET", "HEAD", "OPTIONS") and api_mutation_auth_disabled():
        return None
    return jsonify({"error": "authentication required"}), 403


def _is_allowed(path: Path) -> bool:
    """Check that *path* resolves inside an allowed root and isn't blocked.

    CONTAINMENT IS CHECKED FIRST, and that ordering is load-bearing rather than
    stylistic: every later check returns False on a match, so reordering cannot
    change the verdict — but it does change what this function TOUCHES. The
    directory test below stats the path, the configured-database check realpaths
    the configured value, and the rename guard walks the tree. Doing any of that
    to a path not yet proven to lie inside an allowed root is filesystem work on
    unvalidated input, which is what CodeQL's py/path-injection flagged here.
    Reject out-of-root paths before touching the filesystem at all.

    (An earlier revision of this docstring said "nothing here opens or STATS the
    caller's path". That was false — ``resolve()`` and ``is_dir()`` both stat it.
    The SAFETY argument survives, because a stat takes no POSIX lock and opens no
    descriptor, which is the property this guard actually needs; the absoluteness
    did not, and a reader who believed it would conclude the ordering was moot
    and reorder it.)

    A path that cannot be resolved (a symlink loop) is refused, never a 500.
    """
    resolved = _resolve_or_none(path)
    if resolved is None:
        return False
    root = next(
        (
            r
            for r in _resolved_allowed_roots()
            if resolved.is_relative_to(r)
        ),
        None,
    )
    if root is None:
        return False
    if resolved.name.lower() in _BLOCKED_NAMES:
        return False
    # The name rules below judge only the components AT OR BELOW the allowed
    # root. Its ancestors are the install's own layout (a home directory, a
    # deployment path), not something a caller chose, and judging them would
    # lock the operator out of every root at once on an install whose home
    # happened to carry a matching name.
    below = resolved.relative_to(root).parts
    # Neither trash is browsable; restore goes through its own CLI. The Genesis
    # trash renames every item to the fixed leaf ``item``, so the name rules
    # below could not see what a trashed file was; the worktree trash holds
    # archives whose contents those rules never see either. Judged on the
    # RESOLVED path, like everything here: a trashed symlink named as
    # ``<trash>/<entry>/item`` is its target, which every route then reads or
    # changes exactly as if the target had been named (and refuses if it is in
    # a trash). One spelling, so what is checked is what is acted on.
    if _in_a_trash(resolved):
        return False
    # Block paths containing "secret" in any component (except dir names "secrets"/".secrets")
    if any(_names_a_secret(part) for part in below):
        return False
    # Same idea for credential-bearing names, anchored — see
    # ``_is_credential_component``. This half is what narrows DISCLOSURE on a
    # PASSWORDLESS install: the route gate reduces to a no-op there by design,
    # so without this the files remained readable on exactly the configuration
    # where they were found being served. It is not a substitute for that gate
    # and does nothing for the write routes — see ``_auth_or_403``.
    if any(_is_credential_component(part) for part in below):
        return False
    # DIRECTORIES ARE EXEMPT from both database rules, and this is checked BEFORE
    # them. A directory cannot be opened as a database, so it cannot trigger the
    # lock loss this guards. Blocking one bought nothing and cost real function:
    # the configured data directory is itself "inside the configured database
    # area", so `file_list` returned 403 for it and the whole directory became
    # unbrowsable — every ordinary file in it too, though listing a directory
    # opens nothing. Review (Devin) reported it against the default path.
    #
    # What a directory can still reach is bounded by the callers, not by trust:
    # `file_delete` refuses directories outright, `file_read` and `file_download`
    # require `is_file()`, and `file_rename` has the recursive
    # rename guard. So exempting one grants listing and
    # renaming-when-empty-of-databases, and nothing that opens a file.
    #
    # Stated limit: a not-yet-existing path cannot be told apart from a file
    # here, so creating a NEW directory with a database-shaped name, or one
    # inside the database area, is still refused. Narrow, and the caller can
    # rename into it afterwards.
    try:
        if resolved.is_dir():
            return True
    except OSError:
        pass
    # PRIMARY: the configured database and everything beside it. Authoritative
    # rather than heuristic — the path comes from config, so it covers the main
    # database under any name (including none) and every sidecar.
    if _in_configured_database_area(resolved):
        return False
    # SECONDARY: name, for databases living elsewhere. Checked on the RESOLVED
    # name, so a SYMLINK cannot smuggle one through under an innocent-looking
    # path. A HARDLINK still can: a second name for the same inode, created
    # outside these routes, is indistinguishable from an ordinary file by both
    # rules here — it defeats the name rule by being named anything, and the
    # configured-area rule by living anywhere. That needs the registry (#2235),
    # not another guess.
    return not _is_sqlite_artifact(resolved.name)


_SECRETS_FILE_NAME = "secrets.env"  # pragma: allowlist secret — a file name, not a value


def _is_viewer_secrets_file(path: Path | str, resolved: Path) -> bool:
    """Is this the install's own ``secrets.env``, opened by the owner's lever?

    The ONE exception to the credential rules in :func:`_is_allowed`, and only
    for list, read and write (download, rename, delete and create never ask).
    Every condition must hold, and each check is cheap before the next:

    * the resolved leaf AND the configured path are named exactly
      ``secrets.env`` (case-sensitive) — any other credential name
      (``.env``, ``credentials.json``, ``*secret*``) never reaches the lever;
    * the ``file_viewer_secrets`` lever is ``on`` (read live, degrades to off);
    * the caller PROVED it is the operator (``has_verified_credential``), as
      the dedicated secrets route requires before it reveals a value — on a
      passwordless install nothing can prove that, so the lever stays inert;
    * the resolved path is the file ``genesis.env.secrets_path()`` names,
      after resolving symlinks. This resolved-path pin is what guarantees the
      target: whatever the caller typed, only that one file is ever opened;
    * the path as the caller spelled it, normalised LEXICALLY
      (``normpath``/``abspath``, no symlink resolution), is that file's
      configured or resolved spelling. This refuses a symlink named
      ``secrets.env`` in another directory (even one pointing at the real
      file) and any ``secrets.env`` elsewhere. Being lexical, it does NOT
      refuse every symlink inside the typed path: ``<root>/lnk/../secrets.env``
      normalises to ``<root>/secrets.env`` and passes, but it still reaches
      only the configured file, because of the resolved-path pin above;
    * the containment, trash and parent-component rules of ``_is_allowed``
      still hold; only the leaf's own name is exempted. ``_is_allowed``'s
      configured-database-area rule (and its SQLite-name rule) is NOT
      re-applied here. That rule keeps the viewer from opening a live SQLite
      database, its sidecars or anything in its data directory; the lever's
      target is one dotenv file pinned by path, never a database, so skipping
      the rule cannot open a database even if the file sat in that area;
    * the configured path lies inside one of the viewer's allowed roots. When
      the resolver names a file outside them (for example a home-config
      location such as ``~/.config/genesis/secrets.env``), the lever has no
      effect at all and the file stays unreachable through the viewer;
    * it is a regular file.
    """
    # Exact and case-sensitive: the temp files a write leaves are git-ignored only
    # by the case-sensitive ``secrets.env.*`` rule, so ``SECRETS.ENV`` never qualifies.
    if resolved.name != _SECRETS_FILE_NAME:
        return False
    from genesis.dashboard.file_viewer_secrets_config import secrets_visible

    if not secrets_visible():
        return False
    try:
        if not has_verified_credential():
            return False
    except Exception:
        return False
    try:
        from genesis.env import secrets_path

        configured = Path(secrets_path())
    except Exception:
        logger.warning("file routes: secrets path unresolvable — secrets.env stays refused", exc_info=True)
        return False
    if configured.name != _SECRETS_FILE_NAME:
        return False
    configured_resolved = _resolve_or_none(configured)
    if configured_resolved is None or resolved != configured_resolved:
        return False
    spelled = os.path.normpath(os.path.abspath(os.fspath(path)))
    if spelled not in {
        os.path.normpath(os.path.abspath(os.fspath(configured))),
        os.fspath(configured_resolved),
    }:
        return False
    root = next((r for r in _resolved_allowed_roots() if resolved.is_relative_to(r)), None)
    if root is None or _in_a_trash(resolved):
        return False
    parents = resolved.relative_to(root).parts[:-1]
    if any(_names_a_secret(part) or _is_credential_component(part) for part in parents):
        return False
    try:
        return stat.S_ISREG(os.lstat(resolved).st_mode)
    except OSError:
        return False


_NOT_UTF8 = "content is not valid UTF-8 text"


def _utf8_or_none(content: str) -> bytes | None:
    """*content* as UTF-8, or None when it cannot be encoded.

    JSON can carry a lone surrogate (``"\\ud800"``), which Python decodes into
    a ``str`` that has no UTF-8 form. Every write route checks this first and
    answers 400, instead of letting the encode raise into an unhandled 500.
    """
    try:
        return content.encode("utf-8")
    except UnicodeEncodeError:
        return None


def _secrets_replace_refusal(target: Path) -> tuple[str, int] | None:
    """Why the secrets file must not be REPLACED as it stands, or None.

    The atomic write swaps in a new inode, which needs only the directory's
    write permission. Two things a plain in-place write would have honoured
    are lost that way, so the write is refused instead:

    * a read-only file (the operator's "do not edit"): ``write_text`` would
      fail on it, the replace would silently succeed — 403;
    * a file with another hard link: the other name would keep the OLD
      contents, e.g. a rotated-out key staying live — 409.
    """
    if not os.access(target, os.W_OK):
        return "secrets.env is read-only; make it writable to edit it here. Not written.", 403
    try:
        links = os.stat(target).st_nlink
    except OSError:
        return None  # the write itself reports a vanished file
    if links > 1:
        return (
            "secrets.env has another hard link; replacing it would leave the old "
            "contents under that other name. Not written.",
            409,
        )
    return None


def _secrets_content_refusal(content: str) -> str | None:
    """Why *content* must not replace the secrets file, or None when it may.

    The credential self-heal's own definition of a corrupt ``secrets.env``
    (``cred_integrity.validate_bytes`` with the ``secrets_env`` target's
    ``required_keys``/``min_keys``): writing such a file would blank every
    credential, and the self-heal would then restore a backup over it, reverting
    legitimate edits too. The reason returned names the check only, never a
    key or a value.
    """
    from genesis.guardian.cred_integrity import DEFAULT_TARGETS, validate_bytes

    target = next((t for t in DEFAULT_TARGETS if t.name == "secrets_env"), None)
    if target is None:
        # Fail closed: without the self-heal's definition nothing vouches for it.
        return "the credential integrity check is unavailable"
    if (data := _utf8_or_none(content)) is None:
        return "content is not valid UTF-8"
    result = validate_bytes(target.kind, data, target.required_keys, target.min_keys)
    if result.ok:
        return None
    return {
        "empty": "the content is empty",
        "nul_bytes": "the content contains NUL bytes",
        "parse_error": "the content holds no KEY=value line",
        "missing_keys": "a required key is missing",
    }.get(result.status, "the content failed the credential integrity check")


#: A leftover temp file older than this is from a write that died (SIGKILL, OOM,
#: power loss) — no live write takes anywhere near this long.
_STALE_TEMP_AGE_S = 5 * 60

#: ``tempfile.mkstemp`` names: 8 characters from this alphabet between our
#: prefix and suffix (CPython's ``_RandomNameSequence``).
_MKSTEMP_RANDOM = r"[a-z0-9_]{8}"


#: Marks a temp file as this module's own. The stale-temp sweep deletes only
#: names carrying it, so an owner's ``secrets.env.original.tmp`` or any other
#: hand-made backup is never mistaken for a leftover of a killed write.
_TEMP_TAG = "genesis-viewer"


def _temp_prefix(target: Path) -> str:
    # ``secrets.env.genesis-viewer.`` — NOT a leading dot. The repo's
    # ``.gitignore`` rule ``secrets.env.*`` matches the temp name; a
    # dot-prefixed name would not, and a temp a killed write left behind would
    # then be an untracked, un-ignored copy of every credential in the checkout.
    return f"{target.name}.{_TEMP_TAG}."


def _sweep_stale_temps(target: Path) -> None:
    """Remove temp files an earlier, killed write of *target* left behind.

    Only names this module itself creates
    (``<name>.genesis-viewer.<8 mkstemp chars>.tmp``), only regular files
    (never a symlink) owned by this process's user or the target's owner, and only ones untouched for
    :data:`_STALE_TEMP_AGE_S`, so a concurrent live write is never disturbed.
    Best-effort: a failure here never blocks the write.
    """
    pattern = re.compile(re.escape(_temp_prefix(target)) + _MKSTEMP_RANDOM + r"\.tmp")
    cutoff = time.time() - _STALE_TEMP_AGE_S
    try:
        siblings = list(os.scandir(target.parent))
    except OSError:
        return
    # A write gives its temp the target's owner before the rename, so a temp a
    # killed write left behind belongs to this process's user or the target's.
    owners = {os.geteuid()}
    with contextlib.suppress(OSError):
        owners.add(os.stat(target).st_uid)
    for entry in siblings:
        if not pattern.fullmatch(entry.name):
            continue
        try:
            st = entry.stat(follow_symlinks=False)
            if stat.S_ISREG(st.st_mode) and st.st_uid in owners and st.st_mtime < cutoff:
                os.unlink(entry.path)
                logger.warning("file viewer: removed a stale secrets temp file: %s", entry.path)
        except OSError:
            continue


_ACL_XATTR = "system.posix_acl_access"

#: Errors that mean "this filesystem or this caller cannot carry that
#: attribute" rather than "something is broken".
_XATTR_UNSUPPORTED = frozenset(
    e for e in (
        getattr(errno, "ENOTSUP", None),
        getattr(errno, "EOPNOTSUPP", None),
        errno.EPERM,
        errno.EACCES,
        getattr(errno, "ENODATA", None),
    ) if e is not None
)


#: A ``getxattr`` of the ACL failing with these means "no ACL here".
_XATTR_ABSENT = frozenset(
    e for e in (
        getattr(errno, "ENODATA", None),
        getattr(errno, "ENOTSUP", None),
        getattr(errno, "EOPNOTSUPP", None),
    ) if e is not None
)


def _strip_inherited_acl(fd: int) -> None:
    """Remove an access ACL the new temp file INHERITED from its directory.

    ``mkstemp`` creates the temp inside the target's directory, and a directory
    with a default ACL hands it an access ACL at creation. When the original
    file has none, keeping that inherited one would let the later ``fchmod``
    turn the original's group bits into its MASK, so a user the default ACL
    names could read credentials the original never showed them. "No ACL here"
    (ENODATA) and "this filesystem has none" (ENOTSUP/EOPNOTSUPP) are fine; any
    other failure refuses the write, fail-closed like the ACL copy.
    """
    try:
        os.removexattr(fd, _ACL_XATTR)
    except OSError as exc:
        if exc.errno in _XATTR_ABSENT:
            return
        raise OSError(
            exc.errno, "cannot remove an inherited ACL from the new copy; not written"
        ) from exc


def _copy_xattrs(source: Path, fd: int) -> None:
    """Copy *source*'s extended attributes, POSIX ACL included, onto *fd*.

    ``os.replace`` installs a NEW inode, which would otherwise drop the
    original's ACL and xattrs. Without the ACL, the group bits of the
    preserved mode (an ACL's MASK) would become plain owning-group access,
    which can WIDEN who reads the file. So an ACL that exists but cannot be
    copied raises, and the write is refused with the original untouched.
    Any other attribute the filesystem or this uid cannot carry (``security.*``
    without privilege, a filesystem without xattrs) is skipped: losing it
    never grants access. When the original has NO access ACL, one the temp
    inherited from a default ACL on the directory is removed
    (:func:`_strip_inherited_acl`).
    """
    if not hasattr(os, "listxattr"):
        return  # no xattr support on this platform: nothing to carry
    try:
        names = os.listxattr(os.fspath(source))
    except OSError as exc:
        if exc.errno in (errno.EPERM, errno.EACCES):
            # Cannot list, so cannot tell whether an ACL is there. Ask for the
            # ACL directly and refuse unless the answer is "there is none".
            try:
                os.getxattr(os.fspath(source), _ACL_XATTR)
            except OSError as probe:
                if probe.errno in _XATTR_ABSENT:
                    _strip_inherited_acl(fd)
                    return
                raise OSError(
                    probe.errno, "cannot read the file's ACL to keep it; not written"
                ) from probe
            raise OSError(
                exc.errno, "cannot list the file's attributes to keep its ACL; not written"
            ) from exc
        if exc.errno in _XATTR_UNSUPPORTED:
            _strip_inherited_acl(fd)
            return
        raise
    if _ACL_XATTR not in names:
        _strip_inherited_acl(fd)
    for name in names:
        try:
            os.setxattr(fd, name, os.getxattr(os.fspath(source), name))
        except OSError as exc:
            if name == _ACL_XATTR:
                raise OSError(
                    exc.errno, "cannot keep the file's ACL on the new copy; not written"
                ) from exc
            if exc.errno not in _XATTR_UNSUPPORTED:
                raise


@blueprint.record_once
def _sweep_secrets_temps_at_startup(_state) -> None:
    """Once, when the dashboard routes are registered on the server's app:
    remove the stale secrets temps a killed write left behind.

    Independent of the ``file_viewer_secrets`` setting: a temp holding a full
    credential copy must not outlive a write just because the setting was then
    turned off. The configured file's directory is swept, and the resolved
    file's too when a symlink puts it elsewhere. Same rules as the write-time sweep (:func:`_sweep_stale_temps`):
    our exact name pattern, regular files only, symlinks never followed, older
    than :data:`_STALE_TEMP_AGE_S`. Best-effort; never blocks startup.
    """
    try:
        from genesis.env import secrets_path

        configured = Path(secrets_path())
        if configured.name == _SECRETS_FILE_NAME:
            _sweep_stale_temps(configured)
            # A write replaces the RESOLVED file, so its temps sit beside that
            # file: sweep there too when a symlink puts it in another directory.
            resolved = _resolve_or_none(configured)
            if (
                resolved is not None
                and resolved.name == _SECRETS_FILE_NAME
                and resolved.parent != configured.parent
            ):
                _sweep_stale_temps(resolved)
    except Exception:
        logger.warning("file routes: startup sweep of secrets temps failed", exc_info=True)


class SecretsOwnershipError(OSError):
    """The new copy cannot carry the secrets file's owner and group."""

    MESSAGE = (
        "secrets.env not written: the server cannot give the new copy the file's "
        "owner and group, so its permissions could reach a different group."
    )

    def __init__(self) -> None:
        super().__init__(self.MESSAGE)


def _write_preserving_mode(target: Path, content: str) -> None:
    """Replace *target* atomically, keeping its permission bits, owner, ACL and xattrs.

    Used for the secrets file only: a torn write there loses every credential
    the services load at their next start. The temp file is created 0600 by
    ``mkstemp`` in the same directory, under a name ``.gitignore`` covers, and
    given the original owner and group (verified: when they cannot be kept the
    temp is removed and :class:`SecretsOwnershipError` refuses the save, the
    original untouched), extended attributes and POSIX ACL (:func:`_copy_xattrs`;
    an ACL that cannot be kept refuses the write) and mode through its open
    descriptor before the rename, so the file is never wider than it was, not
    even for an instant, and no path-based chmod can be raced. The directory
    is fsynced after the rename so the new entry survives a power loss.
    """
    _sweep_stale_temps(target)
    st = os.stat(target)
    mode = stat.S_IMODE(st.st_mode)
    fd, tmp = tempfile.mkstemp(dir=os.fspath(target.parent), prefix=_temp_prefix(target), suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            # Owner first, and VERIFIED before any content is written: the
            # original's mode is about to be applied, and that mode is only safe
            # on the original's owner and group (0640 on the server's own group
            # could expose the file to a group the original never named). When
            # fchown is not permitted, the check below refuses the save.
            with contextlib.suppress(OSError):
                os.fchown(fh.fileno(), st.st_uid, st.st_gid)
            now = os.fstat(fh.fileno())
            if (now.st_uid, now.st_gid) != (st.st_uid, st.st_gid):
                raise SecretsOwnershipError
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
            _copy_xattrs(target, fh.fileno())
            # After the ACL copy: with an ACL the group bits ARE its mask, and
            # the original mode carries the original mask, so this changes nothing
            # an ACL granted and never widens it.
            os.fchmod(fh.fileno(), mode)
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    try:
        dir_fd = os.open(os.fspath(target.parent), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except OSError:
        # The file is already replaced; only the rename's durability is unconfirmed.
        logger.warning("file viewer: directory fsync after secrets write failed", exc_info=True)


def _worktree_trash_dir() -> Path:
    # Resolved as its writer resolves it (zero_drop_worker._default_trash_dir):
    # Path.home(), not GENESIS_HOME.
    return Path.home() / ".genesis" / "worktree-trash"


def _trash_stores() -> tuple[Path, ...]:
    """Both trash roots, resolved. A root that cannot be resolved (a symlink
    loop) is kept as spelled, so paths under it still count as in a trash
    instead of every request failing."""
    from genesis.trash import home_trash_root

    return tuple(
        _resolve_or_none(root) or root for root in (home_trash_root(), _worktree_trash_dir())
    )


def _in_a_trash(resolved: Path) -> bool:
    return any(resolved.is_relative_to(store) for store in _trash_stores())


_GATE_REFUSAL = {
    "error": "the approval gate's policy files are changed on the settings page, not via the browser"
}


def _resolved_allowed_roots() -> Iterator[Path]:
    for root in _ALLOWED_ROOTS:
        if (resolved := _resolve_or_none(root)) is not None:
            yield resolved


def _is_git_metadata(path: Path) -> bool:
    return any(part.lower() in {".git", ".gitattributes"} for part in path.parts)


def _entry_present(path: Path) -> bool:
    """Does a directory entry exist at *path*, of any type, link or not?

    Unlike ``os.path.lexists`` this does not read an inspection failure as
    absence: only "no such entry" is False, and any other ``OSError`` propagates
    so the caller refuses.
    """
    try:
        path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    return True


def _has_git_admin_layout(directory: Path) -> bool:
    """Does *directory* hold the entries Git requires of a Git directory?

    HEAD, plus ``commondir`` or both ``objects`` and ``refs``, judged by PRESENCE
    and never by type. Git checks ``objects`` and ``refs`` only with an access
    test, so a link to a store elsewhere and an executable regular file both pass
    it; a type check that follows links stopped seeing a real Git directory as
    soon as its ``objects`` link dangled. The HEAD check in
    :func:`_probe_git_admin_directory` decides the rest.
    """
    if not _entry_present(directory / "HEAD"):
        return False
    return _entry_present(directory / "commondir") or (
        _entry_present(directory / "objects") and _entry_present(directory / "refs")
    )


#: A superset of what Git's own HEAD check (``validate_headref``) accepts:
#: ``ref:``, any whitespace including newlines, then a name; or a 40-digit object
#: id in either case, followed by anything (Git parses only the id, and a
#: SHA-256 id begins with 40 hex digits too). MEASURED against
#: ``git rev-parse --resolve-git-dir`` 2.43: an uppercase id, ``ref:\nrefs/...``,
#: ``ref:refs/...`` and an id followed by other text are all accepted.
#: Broader than Git is the safe direction, since a match means "refuse".
_GIT_HEAD_SHAPE = re.compile(rb"\A(?:ref:\s*\S|[0-9a-fA-F]{40})")


def _probe_git_admin_directory(directory: Path) -> bool:
    """Is *directory*, which already has Git's administrative layout, live Git state?

    FAILS CLOSED. Exactly one outcome clears a directory: its HEAD is a readable
    regular file whose content is not a HEAD at all, i.e. an ordinary file that
    happens to be called HEAD. An unreadable HEAD, a link, a non-regular file or
    any HEAD-shaped content counts as Git state.

    No Git process is consulted. An earlier revision asked
    ``git rev-parse --resolve-git-dir`` and read its exit status as the answer,
    but Git exits 128 both for "not a Git directory" and for "could not read
    it", and so accepted writes to the ``config`` of a repository whose HEAD was
    unreadable. With the HEAD reading as broad as Git's own check, a yes from
    Git implies a HEAD-shaped HEAD, so Git could only ever add a shortcut, never
    a different answer.
    """
    return not _is_readable_git_lookalike(directory)


def _is_readable_git_lookalike(directory: Path) -> bool:
    """Is *directory*'s HEAD a readable regular file that is plainly not a HEAD?

    Opened without following a link and without blocking, so a link or a FIFO
    swapped in after the layout check is refused rather than followed or waited on.
    """
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(directory / "HEAD", flags)
    except OSError:
        return False
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return False
        content = os.read(fd, 256)
    except OSError:
        return False
    finally:
        os.close(fd)
    return _GIT_HEAD_SHAPE.match(content) is None


def _inside_git_admin_directory(path: Path, resolved: Path) -> bool:
    """Does *resolved* lie inside any Git administrative directory?

    ONE QUESTION for the whole class: a path is Git metadata when some directory
    containing it, judged by REAL path, is a Git directory. That covers a
    ``.git`` directory, the separate directory a ``.git`` FILE or
    ``--separate-git-dir`` points to, a linked worktree's and a submodule's
    administrative directory, and a bare repository, whatever they are named and
    whether or not anything still points at them. The layout pre-check asks
    only that HEAD and ``commondir``, or HEAD, ``objects`` and ``refs``, EXIST
    as entries of any type; Git requires at least that much, so a directory Git
    would accept is never skipped, and a dangling ``objects`` link cannot hide
    one either.

    Every ancestor is judged, including those above the allowed root: a root
    that lies inside a Git directory is all metadata. The candidates are the
    ancestors of the REAL path, so a link anywhere along the way is judged by
    where it lands, plus the real locations of the lexical path's ancestors, so
    a link stored inside a Git directory is refused too.

    Fails closed: an ancestor that cannot be inspected counts as metadata.
    """
    directories = {resolved, *resolved.parents}
    if path != resolved:
        for directory in path.absolute().parents:
            canonical = _resolve_or_none(directory)
            if canonical is not None:
                directories.add(canonical)
    try:
        return any(
            _has_git_admin_layout(directory) and _probe_git_admin_directory(directory)
            for directory in directories
        )
    except OSError:
        return True


def _sanitize_path(
    raw: str | None, *, mutation: bool = False, secrets_ok: bool = False
) -> tuple[Path | None, tuple | None]:
    """Resolve and validate a user-supplied path.

    Returns ``(resolved_path, None)`` on success, or
    ``(None, (error_dict, status_code))`` on failure. Centralizes path
    canonicalization + allowlist validation so user input never reaches
    filesystem operations without sanitization.

    ``secrets_ok`` is passed by the read and write routes only: it lets the
    install's own ``secrets.env`` through when :func:`_is_viewer_secrets_file`
    says the owner's lever allows it. Every other route leaves it False.
    """
    if not raw:
        return None, ({"error": "path required"}, 400)
    path = Path(raw)
    resolved = _resolve_or_none(path)
    if resolved is None:
        return None, ({"error": "Path cannot be resolved"}, 400)
    if not _is_allowed(resolved) and not (secrets_ok and _is_viewer_secrets_file(path, resolved)):
        return None, ({"error": "Path not allowed"}, 403)
    if mutation and (
        _is_git_metadata(path) or _is_git_metadata(resolved) or _inside_git_admin_directory(path, resolved)
    ):
        return None, ({"error": "Git metadata cannot be changed through the file browser"}, 403)
    return resolved, None


def _checked_rename_source(path: Path) -> str | None:
    """Recheck the exact source pathname used by the filesystem calls."""
    canonical = os.path.realpath(path)
    if canonical != os.fspath(path):
        return None
    for allowed in _resolved_allowed_roots():
        root = os.fspath(allowed)
        if canonical == root:
            return root
        if canonical.startswith(root.rstrip(os.sep) + os.sep):
            return canonical
    return None


def _file_info(p: Path) -> dict:
    """Return metadata dict for a single path."""
    try:
        st = p.stat()
    except OSError:
        return {"name": p.name, "error": "stat failed"}

    return {
        "name": p.name,
        "path": str(p),
        "is_dir": p.is_dir(),
        "size": st.st_size if not p.is_dir() else None,
        "modified": st.st_mtime,
        "permissions": stat.filemode(st.st_mode),
    }


# ── Routes ────────────────────────────────────────────────────────────


@blueprint.route("/api/genesis/files")
def file_list():
    """List directory contents.

    Query params:
        path – absolute directory path (default: ~/genesis)
    """
    if (resp := _auth_or_403()) is not None:
        return resp
    raw_path = request.args.get("path", str(_HOME / "genesis"))
    target = _resolve_or_none(Path(raw_path))
    if target is None:
        return jsonify({"error": "Path cannot be resolved"}), 400

    # Allow listing the home directory for navigation between roots,
    # but do NOT add _HOME to _ALLOWED_ROOTS (that would expose ~/.ssh etc.
    # to read/write/delete endpoints). Only file_list gets this exception.
    if target != _HOME.resolve() and not _is_allowed(target):
        return jsonify({"error": "Path not allowed"}), 403

    if not target.is_dir():
        return jsonify({"error": "Not a directory"}), 400

    try:
        entries = sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
    except PermissionError:
        return jsonify({"error": "Permission denied"}), 403

    items = []
    stores = _trash_stores()
    for entry in entries:
        # Skip hidden files except known safe directories
        if entry.name.startswith(".") and entry.name not in (".claude", ".genesis"):
            continue
        if entry.name.lower() in _BLOCKED_NAMES and not (
            (r := _resolve_or_none(entry)) is not None and _is_viewer_secrets_file(entry, r)
        ):
            continue
        # Not browsable, so not listed either: a trash, or a link into one. A
        # link that cannot be resolved (a loop) is no trash; it is listed and
        # _file_info reports it.
        if (r := _resolve_or_none(entry)) is not None and any(
            r.is_relative_to(store) for store in stores
        ):
            continue
        items.append(_file_info(entry))

    return jsonify(
        {
            "path": str(target),
            "parent": str(target.parent)
            if target != target.parent and target.resolve() != _HOME.resolve()
            else None,
            "entries": items,
        }
    )


@blueprint.route("/api/genesis/files/read")
def file_read():
    """Read a file's content.

    Query params:
        path – absolute file path

    Every response, success or refusal, carries ``Cache-Control: no-store``:
    a read returns file contents (with the secrets lever on, every
    credential), and no browser disk cache or proxy may keep a copy.
    """
    resp = make_response(_file_read_response())
    resp.headers["Cache-Control"] = "no-store"
    resp.headers["Pragma"] = "no-cache"
    return resp


def _file_read_response():
    if (resp := _auth_or_403()) is not None:
        return resp
    target, err = _sanitize_path(request.args.get("path"), secrets_ok=True)
    if err:
        return jsonify(err[0]), err[1]
    if target.name == _SECRETS_FILE_NAME:
        # Only the lever's one file reaches here under this name; every other
        # secrets.env is refused by _BLOCKED_NAMES in _sanitize_path.
        logger.warning("file viewer: secrets file read: %s (remote %s)", target, request.remote_addr)
    if (layer := identity_layer.layer_of(target)) is not None:
        # CONVERSATION/STEERING: the text sessions read, saved into the local layer.
        body, status = identity_layer.read_layer(identity_layer.identity_dir(), layer)
        if status == 200 and len(body["content"].encode("utf-8")) > _MAX_FILE_SIZE:
            return jsonify({"error": f"File too large (>{_MAX_FILE_SIZE // 1024}KB)"}), 413
        if status == 200:
            body.update(path=str(target), size=len(body["content"]), mode="markdown",
                        writable=True, layered=True)
        return jsonify(body), status
    if not target.is_file():
        return jsonify({"error": "Not a file"}), 404
    if target.stat().st_size > _MAX_FILE_SIZE:
        return jsonify({"error": f"File too large (>{_MAX_FILE_SIZE // 1024}KB)"}), 413

    try:
        content = target.read_text(encoding="utf-8", errors="replace")
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500

    # Guess syntax mode for Ace editor
    suffix = target.suffix.lower()
    mode_map = {
        ".py": "python",
        ".js": "javascript",
        ".ts": "typescript",
        ".json": "json",
        ".yaml": "yaml",
        ".yml": "yaml",
        ".md": "markdown",
        ".html": "html",
        ".css": "css",
        ".sh": "sh",
        ".bash": "sh",
        ".toml": "toml",
        ".sql": "sql",
        ".xml": "xml",
    }

    return jsonify(
        {
            "path": str(target),
            "name": target.name,
            "content": content,
            "size": len(content),
            "mode": mode_map.get(suffix, "text"),
            # A local layer is written only through its shipped file's name; the
            # secrets file is writable only when its write route would accept it.
            "writable": os.access(target, os.W_OK)
            and not identity_layer.is_local_layer(target)
            and not (target.name == _SECRETS_FILE_NAME and _secrets_replace_refusal(target)),
        }
    )


@blueprint.route("/api/genesis/files/write", methods=["PUT"])
def file_write():
    """Write content to a file.

    JSON body: {path: str, content: str}
    """
    if (resp := _auth_or_403()) is not None:
        return resp
    data = request.get_json(silent=True) or {}
    content = data.get("content")

    target, err = _sanitize_path(data.get("path"), mutation=True, secrets_ok=True)
    if err:
        return jsonify(err[0]), err[1]
    if not isinstance(content, str):
        return jsonify({"error": "content required"}), 400
    if _touches_gate(target):
        return jsonify(_GATE_REFUSAL), 403
    is_secrets_file = target.name == _SECRETS_FILE_NAME
    if identity_layer.is_local_layer(target):
        return jsonify({"error": "edit the shipped file; its local layer is written for you"}), 403
    if (encoded := _utf8_or_none(content)) is None:
        return jsonify({"error": _NOT_UTF8}), 400
    if len(encoded) > _MAX_FILE_SIZE:
        return jsonify({"error": "Content too large"}), 413
    if (layer := identity_layer.layer_of(target)) is not None:
        # Before the existence check: the local layer can exist without the shipped file.
        body, status = identity_layer.save_layer(
            identity_layer.identity_dir(), layer, content, data.get("version")
        )
        if status == 200:
            body["size"] = len(content)
        return jsonify(body), status
    if not target.exists():
        return jsonify({"error": "File not found — use create endpoint"}), 404

    if is_secrets_file and (blocked := _secrets_replace_refusal(target)) is not None:
        logger.warning(
            "file viewer: secrets file write refused (%s), file untouched: %s (remote %s)",
            blocked[0], target, request.remote_addr,
        )
        return jsonify({"error": blocked[0]}), blocked[1]

    if is_secrets_file and (refusal := _secrets_content_refusal(content)) is not None:
        logger.warning(
            "file viewer: secrets file write refused (%s), file untouched: %s (remote %s)",
            refusal, target, request.remote_addr,
        )
        return jsonify({"error": f"secrets.env not written: {refusal}"}), 422

    try:
        if is_secrets_file:
            _write_preserving_mode(target, content)
        else:
            target.write_text(content, encoding="utf-8")
    except SecretsOwnershipError:
        logger.warning(
            "file viewer: secrets file write refused (owner/group cannot be kept), "
            "file untouched: %s (remote %s)", target, request.remote_addr,
        )
        return jsonify({"error": SecretsOwnershipError.MESSAGE}), 409
    except Exception as exc:
        if is_secrets_file:
            logger.warning(
                "file viewer: secrets file write FAILED (%s): %s (remote %s)",
                type(exc).__name__, target, request.remote_addr,
            )
        return jsonify({"error": str(exc)}), 500
    if is_secrets_file:
        logger.warning("file viewer: secrets file written: %s (remote %s)", target, request.remote_addr)

    result = {"status": "ok", "path": str(target), "size": len(content)}
    from genesis.dashboard.routes import config as config_routes

    if tracked_edit.dirties_server_checkout(target, config_routes._REPO_ROOT):
        result["warning"] = tracked_edit.TRACKED_WARNING
    return jsonify(result)


@blueprint.route("/api/genesis/files/create", methods=["POST"])
def file_create():
    """Create a new file or directory.

    JSON body: {path: str, is_dir: bool (default false), content: str (optional)}
    """
    if (resp := _auth_or_403()) is not None:
        return resp
    data = request.get_json(silent=True) or {}
    is_dir = data.get("is_dir", False)

    target, err = _sanitize_path(data.get("path"), mutation=True)
    if err:
        return jsonify(err[0]), err[1]
    if _touches_gate(target):
        return jsonify(_GATE_REFUSAL), 403
    if target.exists():
        return jsonify({"error": "Already exists"}), 409
    if identity_layer.is_local_layer(target) or identity_layer.layer_of(target) is not None:
        return jsonify({"error": "this identity file is edited in place only through its layer"}), 403

    # Parent must exist and be allowed
    if not target.parent.is_dir():
        return jsonify({"error": "Parent directory does not exist"}), 400
    content = data.get("content", "")
    # Checked BEFORE the file is opened: a failed encode inside write_text
    # would leave an empty file behind and surface as a 500.
    if not is_dir and (not isinstance(content, str) or _utf8_or_none(content) is None):
        return jsonify({"error": _NOT_UTF8}), 400

    try:
        if is_dir:
            target.mkdir(parents=False)
        else:
            target.write_text(content, encoding="utf-8")
    except Exception as exc:
        return jsonify({"error": str(exc)}), 500

    return jsonify({"status": "ok", "path": str(target)}), 201


@blueprint.route("/api/genesis/files/rename", methods=["POST"])
def file_rename():
    """Rename or move a file/directory.

    JSON body: {path: str, new_name: str}
    """
    if (resp := _auth_or_403()) is not None:
        return resp
    data = request.get_json(silent=True) or {}
    new_name = data.get("new_name")

    source, err = _sanitize_path(data.get("path"), mutation=True)
    if err:
        return jsonify(err[0]), err[1]
    if not new_name:
        return jsonify({"error": "new_name required"}), 400

    if "/" in new_name or "\\" in new_name:
        return jsonify({"error": "new_name must be a filename, not a path"}), 400
    checked_source = _checked_rename_source(source)
    if checked_source is None:
        return jsonify({"error": "Path not allowed"}), 403
    if not os.path.exists(checked_source):
        return jsonify({"error": "Source not found"}), 404

    # `_is_allowed` inspects a LEAF name, so it cannot see that a directory
    # contains the live database. Renaming that directory does not open the
    # file — it is outside the "never open a database" rule — but the outcome is
    # the same loss: the server keeps writing through descriptors whose
    # directory entry has moved, and the next connection creates a fresh empty
    # database at the original path. MEASURED reachable (200) before this guard.
    if os.path.isdir(checked_source) and (reason := _directory_rename_refusal(source)):
        return jsonify({"error": reason}), 403

    dest = source.parent / new_name
    if _touches_gate(source) or _touches_gate(dest):
        return jsonify(_GATE_REFUSAL), 403
    if identity_layer.holds_identity_dir(source) or any(
        identity_layer.is_local_layer(p) or identity_layer.layer_of(p) is not None for p in (source, dest)
    ):
        return jsonify({"error": "a local identity layer is not renamed via the browser"}), 403
    checked_dest, err = _sanitize_path(str(dest), mutation=True)
    if err:
        return jsonify(err[0]), 403
    # Rename operates in the source directory. An existing symlink also
    # occupies its name, regardless of whether its target exists.
    if checked_dest != dest or checked_dest == source.parent:
        return jsonify({"error": "Destination already exists"}), 409
    checked_path = os.path.realpath(checked_dest)
    source_prefix = os.fspath(source.parent).rstrip(os.sep) + os.sep
    if not checked_path.startswith(source_prefix):
        return jsonify({"error": "Path not allowed"}), 403
    if checked_path != os.fspath(dest) or os.path.exists(checked_path):
        return jsonify({"error": "Destination already exists"}), 409

    try:
        os.rename(checked_source, checked_path)
    except Exception:
        logger.exception("Failed to rename %s", source)
        return jsonify({"error": "Rename failed"}), 500

    return jsonify({"status": "ok", "old_path": str(source), "new_path": str(dest)})


@blueprint.route("/api/genesis/files/delete", methods=["DELETE"])
def file_delete():
    """Move a file to the Genesis trash (not directories, for safety).

    Query params: path – absolute file path
    """
    if (resp := _auth_or_403()) is not None:
        return resp
    target, err = _sanitize_path(request.args.get("path"), mutation=True)
    if err:
        return jsonify(err[0]), err[1]
    if not target.exists():
        return jsonify({"error": "Not found"}), 404
    if target.is_dir():
        return jsonify({"error": "Cannot delete directories via browser — use terminal"}), 400
    if _touches_gate(target):
        return jsonify(_GATE_REFUSAL), 403
    if identity_layer.is_local_layer(target) or identity_layer.layer_of(target) is not None:
        # The shipped file is tracked; its local layer is written under the
        # identity lock. Edit the shipped file's text instead.
        return jsonify({"error": "this identity file is edited, not deleted, via the browser"}), 403

    from genesis.trash import TrashRefused, trash

    # Deletes go to the Genesis trash (#2926); it refuses, with the file left in
    # place, anything it cannot take (another volume, the Claude Code temp volume).
    try:
        stone = trash(target, reason="dashboard file browser delete", caller="dashboard.files.delete")
    except TrashRefused as exc:
        return jsonify({"error": str(exc)}), 409
    except Exception:
        logger.exception("Failed to delete %s", target)
        return jsonify({"error": "Delete failed"}), 500

    return jsonify({"status": "ok", "path": str(target), "trash_entry": stone.entry_id})


@blueprint.route("/api/genesis/files/download")
def file_download():
    """Download a file as an attachment.

    Query params:
        path – absolute file path
    """
    if (resp := _auth_or_403()) is not None:
        return resp
    target, err = _sanitize_path(request.args.get("path"))
    if err:
        return jsonify(err[0]), err[1]
    if (layer := identity_layer.layer_of(target)) is not None:
        # The text sessions read, as the editor shows it, not the shipped file alone.
        body, status = identity_layer.read_layer(identity_layer.identity_dir(), layer)
        if status != 200:
            return jsonify(body), status
        return Response(
            body["content"],
            mimetype="application/octet-stream",
            headers={"Content-Disposition": f'attachment; filename="{layer}"'},
        )
    if not target.is_file():
        return jsonify({"error": "Not a file"}), 404
    if target.stat().st_size > _MAX_UPLOAD_SIZE:
        return jsonify({"error": f"File too large (>{_MAX_UPLOAD_SIZE // (1024 * 1024)}MB)"}), 413

    try:
        return send_file(
            target,
            as_attachment=True,
            download_name=target.name,
            mimetype="application/octet-stream",
        )
    except FileNotFoundError:
        return jsonify({"error": "File no longer exists"}), 404


@blueprint.route("/api/genesis/files/upload", methods=["POST"])
def file_upload():
    """Upload a file to ~/.genesis/uploads/ via multipart form.

    No processing or knowledge base involvement — just filesystem storage.
    """
    if (resp := _auth_or_403()) is not None:
        return resp
    if "file" not in request.files:
        return jsonify({"error": "No file provided"}), 400

    file = request.files["file"]
    if not file.filename:
        return jsonify({"error": "Empty filename"}), 400

    # Pre-check content length before saving to disk
    if request.content_length and request.content_length > _MAX_UPLOAD_SIZE:
        return jsonify({"error": f"File too large (>{_MAX_UPLOAD_SIZE // (1024 * 1024)}MB)"}), 413

    # Optional folder upload: ``relpath`` carries the file's path within a
    # dropped directory (e.g. "Project/data/notes.txt"). All segments are
    # sanitized to be traversal-safe; the leading ones become subdirectories
    # under the uploads root, the last is the filename. Absent/flat uploads
    # fall back to the file's own name (unchanged single-file behavior).
    rel_segments = _sanitize_relpath(request.form.get("relpath"))
    if rel_segments:
        *subdirs, base_name = rel_segments
    else:
        subdirs, base_name = [], _sanitize_filename(file.filename)
    # base_name is always non-empty here (_sanitize_relpath keeps only truthy
    # segments; _sanitize_filename defaults to "unnamed").

    dest_dir = _UPLOAD_DIR.joinpath(*subdirs)

    # Validate BEFORE any filesystem write. Two guards: containment to the
    # uploads root (defends even if sanitization ever regresses — resolve()
    # works on not-yet-created paths) and the leaf/component guard (blocked
    # names like secrets.env, "secret" in any path part, allowlist). Dedup
    # only appends a numeric suffix, so checking the pre-dedup name is correct
    # and avoids creating directories for a request we're about to reject.
    candidate = dest_dir / base_name
    resolved_dir = _resolve_or_none(dest_dir)
    _, blocked = _sanitize_path(str(candidate), mutation=True)
    if (
        resolved_dir is None
        or not resolved_dir.is_relative_to(_UPLOAD_DIR.resolve())
        or blocked is not None
    ):
        return jsonify({"error": "Path not allowed"}), 403
    # A gate overlay may be a dangling link into the uploads dir: creating its
    # target would create the overlay, and could turn the gate off silently.
    # Each gate check is on a path this request actually creates: every
    # directory mkdir may make (the uploads root itself included), every
    # subdirectory, then the final, deduplicated file name.
    created = [
        *created_by_mkdir(dest_dir),
        *(_UPLOAD_DIR.joinpath(*subdirs[: i + 1]) for i in range(len(subdirs))),
    ]
    if any(_touches_gate(path) for path in created):
        return jsonify(_GATE_REFUSAL), 403

    return _save_upload(file, resolved_dir, subdirs, base_name)


def _save_upload(file: FileStorage, resolved_dir: Path, subdirs: list[str], base_name: str):
    # Create the validated destination and write. Guard the filesystem ops: a
    # relpath subdir can collide with an existing file (FileExistsError), and
    # writes can fail (disk full, permissions) — return a clean error, not a
    # 500 stack trace.
    try:
        resolved_dir.mkdir(parents=True, exist_ok=True)
        safe_name = _deduplicate_filename(os.fspath(resolved_dir), base_name)
        dest = resolved_dir / safe_name
        checked_dest, blocked = _sanitize_path(str(dest), mutation=True)
        if blocked is not None:
            return jsonify(blocked[0]), blocked[1]
        if checked_dest.parent != resolved_dir or checked_dest != dest:
            return jsonify({"error": "Path not allowed"}), 403
        # The gate check is on the exact entry this request creates (the final,
        # deduplicated name); the create-only open below never follows a link.
        if _touches_gate(checked_dest):
            return jsonify(_GATE_REFUSAL), 403
        checked_path = os.path.realpath(checked_dest)
        upload_prefix = os.path.realpath(_UPLOAD_DIR).rstrip(os.sep) + os.sep
        if not checked_path.startswith(upload_prefix) or checked_path != os.fspath(dest):
            return jsonify({"error": "Path not allowed"}), 403
        # Save and verify size (content_length can be spoofed, so double-check)
        with open(checked_path, "xb") as output:
            file.save(output)
            output.flush()
            file_size = os.fstat(output.fileno()).st_size
    except OSError as exc:
        logger.warning(
            "Upload failed for %r: %s", request.form.get("relpath") or file.filename, exc
        )
        return jsonify({"error": "Could not save file"}), 400

    if file_size > _MAX_UPLOAD_SIZE:
        os.unlink(checked_path)
        return jsonify({"error": f"File too large (>{_MAX_UPLOAD_SIZE // (1024 * 1024)}MB)"}), 413

    rel_display = "/".join([*subdirs, safe_name])
    logger.info("File uploaded: %s (%d bytes)", rel_display, file_size)

    return jsonify(
        {
            "path": str(_UPLOAD_DIR.joinpath(*subdirs, safe_name)),
            "filename": rel_display,
            "size": file_size,
        }
    )
