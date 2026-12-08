"""On-disk manifest for knowledge source provenance tracking.

Maintains a mapping from ingested sources to their extracted text files
and knowledge unit IDs. Enables re-distillation, audit trails, and
source deduplication.

Directory structure:
    ~/.genesis/knowledge/
    ├── sources/     — extracted text as markdown (always kept)
    ├── originals/   — original source files (text-based, <10MB only)
    └── manifest.json
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
from contextlib import ExitStack
from datetime import UTC, datetime
from pathlib import Path

from genesis.knowledge.file_sources import FileSourceError, open_verified_file

logger = logging.getLogger(__name__)

_KNOWLEDGE_ROOT = Path.home() / ".genesis" / "knowledge"
_SOURCES_DIR = _KNOWLEDGE_ROOT / "sources"
_ORIGINALS_DIR = _KNOWLEDGE_ROOT / "originals"
_MANIFEST_PATH = _KNOWLEDGE_ROOT / "manifest.json"

# Only keep originals for text-based files under this size
_MAX_ORIGINAL_SIZE = 10 * 1024 * 1024  # 10MB
_TEXT_EXTENSIONS = {".txt", ".md", ".rst", ".csv", ".json", ".yaml", ".yml", ".toml", ".html"}


class ManifestManager:
    """Manages the knowledge source manifest and on-disk storage."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = root or _KNOWLEDGE_ROOT
        self.sources_dir = self.root / "sources"
        self.originals_dir = self.root / "originals"
        self.manifest_path = self.root / "manifest.json"
        self._manifest: dict[str, dict] | None = None

    def ensure_dirs(self) -> None:
        """Create directory structure on first use."""
        self.sources_dir.mkdir(parents=True, exist_ok=True)
        self.originals_dir.mkdir(parents=True, exist_ok=True)

    def _load(self) -> dict[str, dict]:
        if self._manifest is not None:
            return self._manifest
        if self.manifest_path.exists():
            try:
                self._manifest = json.loads(self.manifest_path.read_text())
            except (json.JSONDecodeError, OSError):
                logger.warning("Corrupt manifest.json — starting fresh")
                self._manifest = {}
        else:
            self._manifest = {}
        return self._manifest

    def _save(self) -> None:
        manifest = self._load()
        self.ensure_dirs()
        tmp = self.manifest_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(manifest, indent=2, default=str))
        tmp.replace(self.manifest_path)

    @staticmethod
    def source_hash(source: str) -> str:
        """Deterministic hash for a source path or URL."""
        return hashlib.sha256(source.encode()).hexdigest()[:16]

    def has_source(self, source: str) -> bool:
        """Check if a source has already been ingested."""
        return self.source_hash(source) in self._load()

    def has_unchanged_source(self, source: str, content_hash: str) -> bool:
        """True iff the source is already ingested AND its stored ``content_hash``
        matches (i.e. the content has NOT changed since the last ingest).

        A source that is unknown, or a pre-existing entry with no stored
        ``content_hash``, reads as *changed* (returns False) so it re-distills
        exactly once and then stabilizes."""
        entry = self._load().get(self.source_hash(source))
        if entry is None:
            return False
        stored = entry.get("content_hash")
        return stored is not None and stored == content_hash

    def save_extracted_text(self, source: str, text: str, source_type: str) -> Path:
        """Save extracted text to sources/ directory. Returns the file path."""
        self.ensure_dirs()
        h = self.source_hash(source)
        filename = f"{h}.md"
        path = self.sources_dir / filename
        path.write_text(text)
        return path

    def save_original(self, source: str, source_path: Path, *, suffix: str | None = None) -> Path | None:
        """Copy the canonical source to originals/ if text-based and small enough.

        Returns the copied path, or None if skipped.
        """
        source_path = source_path.absolute()
        if suffix is None:
            suffix = source_path.suffix
        if suffix.lower() not in _TEXT_EXTENSIONS:
            return None
        try:
            with open_verified_file(source_path, root=Path(source_path.anchor)) as (original, size):
                if size > _MAX_ORIGINAL_SIZE:
                    return None
                content = original.read(_MAX_ORIGINAL_SIZE + 1)
        except FileSourceError:
            return None
        except OSError as exc:
            logger.warning("Could not read optional knowledge original (%s)", exc.errno)
            return None
        if len(content) > _MAX_ORIGINAL_SIZE:
            return None
        with ExitStack() as cleanup:
            try:
                root = self.root.resolve() / self.originals_dir.name
                if root.resolve() != root:
                    return None
                path = root / f"{self.source_hash(source)}{suffix}"
                destination = os.path.realpath(path)
                if not destination.startswith(f"{root}{os.sep}") or destination != str(path):
                    return None
                self.ensure_dirs()
                staged = cleanup.enter_context(tempfile.NamedTemporaryFile(dir=root, delete=False))
            except (OSError, RuntimeError) as exc:
                logger.warning("Could not prepare optional knowledge original (%s)", type(exc).__name__)
                return None
            temporary = Path(staged.name)
            try:
                staged.write(content)
                staged.close()
                os.replace(temporary, destination)
            finally:
                temporary.unlink(missing_ok=True)
        return Path(destination)

    def add_source(
        self,
        source: str,
        *,
        source_type: str,
        extracted_path: Path,
        original_path: Path | None = None,
        unit_ids: list[str] | None = None,
        content_hash: str | None = None,
    ) -> None:
        """Register a source in the manifest.

        ``content_hash`` (optional) fingerprints the extracted text so a later
        re-ingest can tell whether the content CHANGED (re-distill) or is
        unchanged (serve cache) via ``has_unchanged_source``. Additive JSON key —
        entries written before this existed carry no ``content_hash`` and read as
        *changed* the first time (re-distill once, then stabilize).
        """
        manifest = self._load()
        h = self.source_hash(source)
        manifest[h] = {
            "source": source,
            "source_type": source_type,
            "extracted_path": str(extracted_path),
            "original_path": str(original_path) if original_path else None,
            "unit_ids": unit_ids or [],
            "content_hash": content_hash,
            "ingested_at": datetime.now(UTC).isoformat(),
        }
        self._save()

    def add_unit_ids(self, source: str, unit_ids: list[str]) -> None:
        """Append unit IDs to an existing source entry."""
        manifest = self._load()
        h = self.source_hash(source)
        if h in manifest:
            existing = manifest[h].get("unit_ids", [])
            manifest[h]["unit_ids"] = existing + unit_ids
            self._save()

    def remove_unit(self, unit_id: str) -> bool:
        """Drop a knowledge ``unit_id`` from whichever source entry owns it.

        Knowledge units are deleted one at a time (the dashboard DELETE route is
        per-unit), but the manifest tracks whole sources. We pop ``unit_id`` from
        its owning entry's ``unit_ids``; when that removes the source's LAST live
        unit, we delete the entire entry — a *tombstone* — so a future re-ingest
        is no longer short-circuited by the dedup gate (``has_unchanged_source``,
        which keys on the manifest entry), which would otherwise serve now-dead
        cached unit IDs forever.

        INVARIANT: only a transition-to-empty *via this method* tombstones an
        entry. A ``no_units_extracted`` source (``add_source`` with
        ``unit_ids=[]``) already has an empty list, contains no ``unit_id`` to
        match, and is therefore left untouched.

        The entry is removed even if it carries a ``pageindex_doc_id`` — keeping
        it would keep ``has_source`` True and re-block ingest, and the tree index
        is rebuilt (and its on-disk cache overwritten, keyed by ``source_hash``)
        on re-ingest. Physical artifacts (extracted text, originals) are left in
        place; re-ingest overwrites them and unlinking only adds failure modes.

        Returns True if a matching entry was found and mutated, else False
        (idempotent: a repeat delete of the same ``unit_id`` is a no-op).
        """
        manifest = self._load()
        for h, entry in list(manifest.items()):  # snapshot: we may del during loop
            unit_ids = entry.get("unit_ids", [])
            if unit_id not in unit_ids:
                continue
            remaining = [u for u in unit_ids if u != unit_id]
            if remaining:
                entry["unit_ids"] = remaining
            else:
                del manifest[h]  # last live unit gone → tombstone the source
            self._save()
            return True
        return False

    def get_units_for_source(self, source: str) -> list[str]:
        """Get all knowledge unit IDs produced from a source."""
        manifest = self._load()
        h = self.source_hash(source)
        entry = manifest.get(h)
        return entry.get("unit_ids", []) if entry else []

    def add_tree_index(self, source: str, *, doc_id: str) -> None:
        """Associate a PageIndex doc_id with an existing source entry."""
        manifest = self._load()
        h = self.source_hash(source)
        if h in manifest:
            manifest[h]["pageindex_doc_id"] = doc_id
            self._save()

    def get_tree_index_doc_id(self, source: str) -> str | None:
        """Look up the PageIndex doc_id for a source, if any."""
        manifest = self._load()
        h = self.source_hash(source)
        entry = manifest.get(h)
        return entry.get("pageindex_doc_id") if entry else None

    def list_sources(self) -> list[dict]:
        """List all ingested sources with metadata."""
        manifest = self._load()
        return [
            {"hash": h, **entry}
            for h, entry in manifest.items()
        ]
