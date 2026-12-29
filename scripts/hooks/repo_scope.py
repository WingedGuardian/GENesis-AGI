"""Which repositories are Genesis's own: ``public``, ``own``, ``other`` or ``unknown``.

Genesis's process gates (branch-only commits, review rounds, the merge rules) exist
for Genesis's own repositories. A session also commits to repositories that are not
Genesis's (a profile README, a scratch repo), where the reviewers those gates wait
for never run. This module names a repository's class from a DECLARED list in
``~/.genesis/config/genesis.yaml``, never from a path, a marker file or an env var
a session could set:

* ``public``  -- the repository NAME equals ``github.public_repo``, under any owner
  (a same-named fork stays in scope; ``github.user`` is not needed for this).
* ``own``     -- ``github.private_repo`` (by name, under any owner), or a
  ``github.companion_repos`` entry: ``owner/repo`` matches exactly, a bare ``repo``
  matches that name under any owner (widening own is the safe direction).
* ``other``   -- POSITIVELY proven to be neither.
* ``unknown`` -- anything else: an unreadable or malformed config, an unparseable
  slug or remote, a read that failed or ran out of time.

Rule 1 relaxes only on ``other``, and the review budget is dropped on ``own`` or
``other``, so both mean "proven not public" and every doubt must land on ``unknown``. Match
case-insensitively, ignoring a ``.git`` suffix. Stdlib only, apart from the lazy
``yaml`` import every reader of this config already makes; a missing ``yaml`` reads
as an unreadable config, which is ``unknown``.

Test seams: ``_TEST_CANONICAL_PUBLIC_REPO`` (``owner/repo``; blank = undeterminable,
the same meaning the push guard gives it) and ``_TEST_COMPANION_REPOS`` (comma
list). When the first is set, the config file is not read at all.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from typing import NamedTuple
from urllib.parse import urlsplit

PUBLIC, OWN, OTHER, UNKNOWN = "public", "own", "other", "unknown"

#: One path component of a GitHub owner or repository name.
_PART = r"[A-Za-z0-9._-]+"
_NAME_RE = re.compile(rf"^{_PART}$")
_SLUG_RE = re.compile(rf"^({_PART})/({_PART})$")

#: Remote URL prefixes that are filesystem paths (see ``is_local_remote_url``).
#: Deliberately a short closed set: any other spelling (including a bare relative
#: path) is not local, so a miss here never turns a GitHub remote into ``other``.
#:
#: The set EXCLUDES two spellings that look like paths but carry a host: gh parses
#: ``//host/owner/repo`` and ``file://host/owner/repo`` to that host (MEASURED on
#: gh 2.100 — both resolved the public repo's PRs). Hence ``file:///`` (empty
#: host) rather than ``file://``, and a lone leading ``/`` checked separately.
_LOCAL_REMOTE_PREFIXES = ("./", "../", "file:///")

#: URL schemes a GitHub remote can use. Anything else is unparseable, so unknown.
_URL_SCHEMES = frozenset({"ssh", "https", "http", "git", "git+ssh", "ssh+git"})

#: The same branch-target keys ``review_enforcement_commit._has_possibly_github_remote``
#: reads, plus the RAW remote URLs: ``git remote -v`` lists URLs after ``insteadOf``
#: and ``pushInsteadOf`` rewrites, the raw values are before them, and classifying
#: both means a rewrite in either direction cannot hide the public repo (MEASURED
#: with git 2.43: the listing shows the rewritten URL, the config the written one).
#: It also reads the url.*.insteadof/pushinsteadof rules themselves: a raw branch
#: target URL beside any rewrite rule is unknown (see ``classify_remotes``).
_CONFIG_KEYS = (
    r"^(remote\..*\.(url|pushurl)|branch\..*\.(remote|pushremote)|remote\.pushdefault"
    r"|url\..*\.(insteadof|pushinsteadof))$"
)

#: Environment that points git or gh at a repository other than the one the remotes
#: describe. ``GH_REPO`` retargets gh; the ``GIT_DIR`` family retargets git.
_REPO_SELECTING_ENV = ("GH_REPO", "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR")


class _Scope(NamedTuple):
    public_name: str
    own_slugs: frozenset[str]
    own_names: frozenset[str]


def _note(message: str) -> None:
    print(f"repo_scope: {message}", file=sys.stderr)


def _clean(value: str) -> str:
    v = value.strip().lower().rstrip("/")
    return v.removesuffix(".git")


def _normalize_slug(value: str) -> str | None:
    """``owner/repo`` (lower-cased), or None. Accepts a ``github.com/`` prefix."""
    if not isinstance(value, str):
        return None
    v = _clean(value)
    for prefix in ("https://github.com/", "http://github.com/", "github.com/"):
        if v.startswith(prefix):
            v = _clean(v[len(prefix) :])
            break
    return v if _SLUG_RE.match(v) else None


def _companions(raw: object) -> tuple[frozenset[str], frozenset[str]] | None:
    """(exact slugs, bare names), or None when the list is malformed."""
    if raw is None:
        return frozenset(), frozenset()
    if not isinstance(raw, list):
        return None
    slugs, names = set(), set()
    for entry in raw:
        if not isinstance(entry, str):
            return None
        v = _clean(entry)
        if _NAME_RE.match(v):
            names.add(v)
        elif _SLUG_RE.match(v):
            slugs.add(v)
        else:
            return None
    return frozenset(slugs), frozenset(names)


def _load() -> _Scope | None:
    """The declared repositories, or None when they cannot be determined."""
    seam = os.environ.get("_TEST_CANONICAL_PUBLIC_REPO")
    if seam is not None:
        public = _normalize_slug(seam)
        if public is None:
            return None
        raw = [e for e in os.environ.get("_TEST_COMPANION_REPOS", "").split(",") if e.strip()]
        companions = _companions(raw)
        if companions is None:
            return None
        return _Scope(public.split("/")[1], *companions)
    try:
        import yaml  # lazy: the genesis venv has pyyaml; absence → None → unknown.

        with open(os.path.expanduser("~/.genesis/config/genesis.yaml")) as fh:
            cfg = yaml.safe_load(fh) or {}
        gh = cfg.get("github") or {}
        if not isinstance(gh, dict):
            return None
    except Exception:  # noqa: BLE001 — undeterminable is None, and None is unknown.
        return None
    public = gh.get("public_repo")
    if not isinstance(public, str) or not _NAME_RE.match(_clean(public)):
        return None  # empty, a slug where a name belongs, `$X`, ...: unknown (W1)
    companions = _companions(gh.get("companion_repos"))
    if companions is None:
        _note("github.companion_repos is malformed; every repository reads as unknown")
        return None
    own_names = set(companions[1])
    private = gh.get("private_repo")
    # Absent, null or blank: no private fork. Anything else must NAME the fork, or
    # the fork could read as `other`: a non-string (YAML reads `private_repo: 123`
    # as an int) or a slug where a name belongs is unknown. The fork matches by
    # NAME under any owner, like a bare companion: `github.user` may be blank, the
    # example's placeholder or a display name, and the fork must not read as
    # `other` because of it. Widening own is the safe direction.
    if private is not None and not (isinstance(private, str) and not private.strip()):
        if not isinstance(private, str) or not _NAME_RE.match(_clean(private)):
            _note("github.private_repo is malformed; every repository reads as unknown")
            return None
        own_names.add(_clean(private))
    return _Scope(_clean(public), companions[0], frozenset(own_names))


def public_name() -> str | None:
    """The public repository's name (lower-cased), or None when undeterminable."""
    scope = _load()
    return scope.public_name if scope else None


def own_repos() -> tuple[frozenset[str], frozenset[str]] | None:
    """The declared own repositories, lower-cased, as ``(exact owner/repo slugs,
    bare repo names)``: exact ``owner/repo`` companions, then the private fork and
    bare companions, matched by name under any owner. Kept apart so no caller tests a slug against a
    bare name; for "is this repository own?" use ``classify_slug(...) == "own"``.
    None when the declaration cannot be read, as for ``classify_slug``'s
    ``unknown``."""
    scope = _load()
    return (scope.own_slugs, scope.own_names) if scope else None


def _classify(slug: str | None, scope: _Scope) -> str:
    if slug is None:
        return UNKNOWN
    name = slug.split("/")[1]
    if name == scope.public_name:
        return PUBLIC
    if slug in scope.own_slugs or name in scope.own_names:
        return OWN
    return OTHER


def classify_slug(slug: str) -> str:
    """Classify a resolved ``owner/repo``."""
    scope = _load()
    return _classify(_normalize_slug(slug), scope) if scope else UNKNOWN


def is_local_remote_url(url: str) -> bool:
    """Whether ``url`` is a filesystem path gh cannot resolve to any host."""
    if url.startswith(_LOCAL_REMOTE_PREFIXES):
        return True
    return url.startswith("/") and not url.startswith("//")


def _url_slug(url: str) -> str | None:
    """The ``owner/repo`` a remote URL names, on any host, or None."""
    if "://" in url:
        try:
            parts = urlsplit(url)
            parts.port  # noqa: B018 — raises on a malformed port
        except ValueError:
            return None
        if parts.scheme.lower() not in _URL_SCHEMES or not parts.hostname:
            return None
        path = parts.path
    else:
        # scp form: [user@]host:path. A host never contains a slash.
        host, sep, path = url.partition(":")
        if not sep or not host or "/" in host or " " in url:
            return None
    return _normalize_slug(path.lstrip("/"))


def _url_class(url: str, scope: _Scope) -> str:
    if is_local_remote_url(url):
        return OTHER
    return _classify(_url_slug(url), scope)


def _legacy_remote_files(repo_dir: str, deadline) -> bool:
    """Whether git's legacy remote files exist (``$GIT_COMMON_DIR/remotes/*`` or
    ``branches/*``). git still resolves a remote from them, and neither ``git remote
    -v`` nor ``git config`` lists them (MEASURED, git 2.43), so a repository that has
    any cannot be proven ``other``. ``git init`` leaves an EMPTY ``branches/``;
    only entries count. Any failure to tell counts as present."""
    try:
        common = subprocess.run(
            ["git", "-C", repo_dir, "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            timeout=deadline.timeout(3.0),
            check=False,
        )
        if common.returncode != 0 or not common.stdout.strip():
            return True
        base = os.path.join(repo_dir, common.stdout.strip())
        return any(
            os.path.isdir(os.path.join(base, sub)) and os.listdir(os.path.join(base, sub))
            for sub in ("remotes", "branches")
        )
    except Exception:  # noqa: BLE001 — cannot tell: treat as present, so unknown.
        return True


def classify_remotes(repo_dir: str | None, deadline) -> str:
    """Classify the repository at ``repo_dir`` by every URL git may push or fetch.

    ``deadline`` is a ``review_deadline.Deadline``; each git read takes at most 3 s
    of what is left, and running out is ``unknown``. Any URL naming the public repo
    gives ``public``; else any URL that does not parse gives ``unknown`` (it could be
    the public repo, and ``own`` drops the review budget); else any naming an own
    repo gives ``own``; else ``other`` (a repository with no remote included).
    """
    if not repo_dir or any(os.environ.get(v, "").strip() for v in _REPO_SELECTING_ENV):
        return UNKNOWN
    scope = _load()
    if scope is None:
        return UNKNOWN
    try:
        listed = subprocess.run(
            ["git", "-C", repo_dir, "remote", "-v"],
            capture_output=True,
            text=True,
            timeout=deadline.timeout(3.0),
            check=False,
        )
        config = subprocess.run(
            # -z: NUL-terminated records, "key\nvalue", so a value holding a
            # newline cannot forge a record (MEASURED, git 2.43).
            ["git", "-C", repo_dir, "config", "-z", "--get-regexp", _CONFIG_KEYS],
            capture_output=True,
            text=True,
            timeout=deadline.timeout(3.0),
            check=False,
        )
    except Exception:  # noqa: BLE001 — a timeout or an expired deadline: cannot tell.
        return UNKNOWN
    if listed.returncode != 0:
        return UNKNOWN
    if _legacy_remote_files(repo_dir, deadline):
        return UNKNOWN
    # `git config --get-regexp` exits 1 when nothing matches; anything else is an error.
    if config.returncode not in (0, 1) or (config.returncode == 1 and config.stdout.strip()):
        return UNKNOWN
    urls: list[str] = []
    rewrites = branch_urls = False
    names: set[str] = set()
    for line in listed.stdout.splitlines():
        if not line.strip():
            continue
        name, sep, rest = line.partition("\t")
        if not sep:
            return UNKNOWN
        names.add(name.strip())
        urls.append(rest.rsplit(" (", 1)[0].strip())
    for record in config.stdout.split("\0"):
        if not record.strip():
            continue
        key, sep, value = record.partition("\n")
        value = value.strip()
        if not sep:
            return UNKNOWN
        if (
            key.startswith("remote.")
            and key.endswith(("url", "pushurl"))
            and key != "remote.pushdefault"
        ):
            urls.append(value)
            continue
        if key.startswith("url."):
            rewrites = True
            continue
        # A branch target: "." is this repository; a listed remote NAME resolves to
        # URLs already collected. Anything else is a URL in its own right, or a name
        # git does not list, which cannot be resolved here.
        if not value or value == "." or value in names:
            continue
        if ":" in value or "/" in value:
            urls.append(value)
            branch_urls = True
        else:
            return UNKNOWN
    # `git remote -v` lists a remote's URLs after insteadOf/pushInsteadOf, but a
    # raw URL in a branch target is rewritten only when git uses it, and
    # `ls-remote --get-url` applies insteadOf without pushInsteadOf (MEASURED, git
    # 2.43). Rather than model the rewrite, a raw branch-target URL beside any
    # rewrite rule is unknown, as the push guard's `_no_url_rewrite_rules` does.
    if rewrites and branch_urls:
        return UNKNOWN
    # An empty listed URL gives gh nothing to resolve (one global `remote.origin.*`
    # key lists a URL-less origin in every repository); see the same skip in
    # review_enforcement_commit._has_possibly_github_remote.
    classes = {_url_class(url, scope) for url in urls if url}
    for verdict in (PUBLIC, UNKNOWN, OWN):
        if verdict in classes:
            return verdict
    return OTHER
