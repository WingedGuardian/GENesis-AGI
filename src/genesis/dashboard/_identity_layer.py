"""Layered identity editing, shared by the dashboard's two editors (#2862).

CONVERSATION.md and STEERING.md are never written in place: an edit is stored
as the ``<stem>.local.md`` layer that makes the file resolve to it
(``identity.paths.layer_for``), under the identity directory's lock. Reads
return the resolved text with a version a save must send back. A stale save
is refused, preserving edits made while the editor was open.

Both functions return ``(body, status)`` for the route to send as JSON.
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path

from genesis.dashboard._gate_paths import created_by_mkdir, on_gate_chain, wakes_gate
from genesis.identity import paths as identity_paths

logger = logging.getLogger(__name__)

GATE_REFUSAL = {
    "error": "the approval gate's policy files are changed on the settings page, not via an identity file save"
}
STAGING_REFUSAL = {
    "error": "the missing staging directory this save would create is on the path the "
    "approval gate loads its policy through; fix that link first"
}


def layer_key(name: str) -> str | None:
    """The resolver's own key for *name* when it is a LAYER identity file
    (CONVERSATION.md, STEERING.md): a path is then built from that key, never
    from the request string."""
    for key, policy in identity_paths.POLICY.items():
        if key == name and policy == identity_paths.LAYER:
            return key
    return None


def identity_dir() -> Path:
    """The identity directory of the checkout this server runs (the config editor's)."""
    from genesis.dashboard.routes import config as config_routes

    return config_routes._IDENTITY_DIR.resolve()


def layer_of(target: Path) -> str | None:
    """The resolver's key when *target* is CONVERSATION.md or STEERING.md in the
    server's identity directory, else None."""
    if target.parent != identity_dir():
        return None
    return layer_key(target.name)


def holds_identity_dir(path: Path) -> bool:
    """*path* is the server's identity directory or a directory above it.

    Renaming one would take the layer files out from under the file browser's
    guards and let them be edited in place, then renamed back.
    """
    return identity_dir().is_relative_to(path)


def is_local_layer(target: Path) -> bool:
    """A ``<stem>.local.md`` in the server's identity directory: written only via its layer."""
    return target.parent == identity_dir() and target.name.endswith(".local.md")


def is_layer(name: str) -> bool:
    """Whether *name* is a LAYER identity file (CONVERSATION.md, STEERING.md)."""
    return layer_key(name) is not None


def version(text: str | None) -> str:
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def read_layer(identity_dir: Path, name: str) -> tuple[dict, int]:
    """The resolved text of *name*, its version, and the local file it saves to."""
    local = identity_paths.local_path(name, identity_dir)
    try:
        # The non-blocking regular-file reads first, so a symlink or FIFO at the
        # shipped or local path is refused before the resolver opens it.
        identity_paths.read_regular(identity_dir / name)
        identity_paths.read_regular(local)
        content = identity_paths.read_identity(name, identity_dir, strict=True)
    except Exception as exc:
        logger.error("Failed to read identity file %s: %s", name, exc, exc_info=True)
        return {"name": name, "content": "(failed to read file)"}, 500
    if content is None:
        return {"error": "not found"}, 404
    return {"name": name, "path": str(local), "content": content, "version": version(content)}, 200


def save_layer(
    identity_dir: Path, name: str, content: str, base_version: object
) -> tuple[dict, int]:
    """Save an edit to *name* into its local layer; the tracked file is never written."""
    if base_version is None:
        return {"error": f"{name} needs the version it was opened at; reload the page"}, 400
    shipped = identity_dir / name
    local = identity_paths.local_path(name, identity_dir)
    # The save replaces <stem>.local.md: refused, for every caller, when that
    # entry (parent resolved, leaf as a link) is one of the gate's files or on
    # its lookup path, such as a user overlay linked to it, present or dangling.
    try:
        on_chain = on_gate_chain(local.parent.resolve() / local.name)
    except (OSError, RuntimeError):
        on_chain = True  # unresolvable: refuse rather than guess
    if on_chain:
        return dict(GATE_REFUSAL), 403
    try:
        with identity_paths.locked(identity_dir):
            # The atomic writer stages in a directory it creates on first use;
            # creating it can wake a dormant gate lookup link that walks through it.
            staging = local.parent / identity_paths.STAGING_DIR
            if any(wakes_gate(d) for d in created_by_mkdir(staging)):
                return dict(STAGING_REFUSAL), 403
            # Regular-file reads first: a symlink or FIFO is refused before the
            # resolver opens it, so the lock is never held across a blocking read.
            existing = identity_paths.read_regular(local)
            default = identity_paths.read_regular(shipped)
            current = identity_paths.read_identity(name, identity_dir, strict=True)
            if base_version != version(current):
                return {
                    "error": f"{name} changed since you opened it; reload it and edit again"
                }, 409
            if content == current:
                # Nothing changed: write nothing, and the layer keeps its kind.
                layer, saved = existing or "", current
            else:
                # A replace layer stays one while the owner keeps its note (ruling
                # e35396ac): a save never lets shipped changes back in.
                pinned = existing is not None and identity_paths.is_replace(existing)
                try:
                    layer = identity_paths.layer_for(name, default, content, pinned=pinned)
                except ValueError:
                    return {
                        "error": f"an empty {name} would drop every shipped line; remove text selectively",
                    }, 422
                if layer or existing is not None:
                    identity_paths.write_atomic(local, layer)
                saved = identity_paths.read_identity(name, identity_dir, strict=True)
    except Exception as exc:
        logger.error("Failed to save identity layer %s: %s", name, exc, exc_info=True)
        return {"error": "write failed"}, 500
    logger.info("Dashboard saved %s into %s (%d chars)", name, local.name, len(layer))
    return {
        "status": "ok",
        "name": name,
        "path": str(local),
        "version": version(saved),
        "content": saved,
        "replaced": identity_paths.is_replace(layer),
    }, 200
