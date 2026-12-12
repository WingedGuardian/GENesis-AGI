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

import fcntl
import hashlib
import json
import logging
import os
import tempfile
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from genesis.knowledge.file_sources import FileSourceError, open_verified_file
from genesis.util.atomic import atomic_write_text

if TYPE_CHECKING:
    from genesis.knowledge.credential_retry import RetryReceipt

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

    def ensure_dirs(self) -> None:
        """Create directory structure on first use."""
        self.sources_dir.mkdir(parents=True, exist_ok=True)
        self.originals_dir.mkdir(parents=True, exist_ok=True)

    def _load(self, *, strict: bool = False) -> dict[str, dict]:
        try:
            manifest = json.loads(self.manifest_path.read_text())
            if not isinstance(manifest, dict):
                raise ValueError("Knowledge manifest must be a JSON object")
            return manifest
        except FileNotFoundError:
            return {}
        except (ValueError, OSError):
            if strict:
                raise
            logger.warning("Corrupt manifest.json — cannot read sources")
            return {}

    @contextmanager
    def _edit(self):
        """Serialize brief edits and reread to preserve other processes' entries."""
        self.ensure_dirs()
        fd = os.open(self.root / "manifest.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield self._load(strict=True)
        finally:
            os.close(fd)

    def _save(self, manifest: dict) -> None:
        atomic_write_text(self.manifest_path, json.dumps(manifest, indent=2, default=str))

    @staticmethod
    def source_hash(source: str) -> str:
        """Deterministic hash for a source path or URL."""
        return hashlib.sha256(source.encode()).hexdigest()[:16]

    def has_source(self, source: str) -> bool:
        """Check if a source has already been ingested."""
        entry = self._load().get(self.source_hash(source))
        return entry is not None and not entry.get("tombstoned")

    def has_unchanged_source(self, source: str, content_hash: str, *, ingest_options: str | None = None) -> bool:
        """True iff the source is already ingested AND its stored ``content_hash``
        matches (i.e. the content has NOT changed since the last ingest).

        A source that is unknown, or a pre-existing entry with no stored
        ``content_hash``, reads as *changed* (returns False) so it re-distills
        exactly once and then stabilizes."""
        entry = self._load().get(self.source_hash(source))
        if entry is None:
            return False
        stored = entry.get("content_hash")
        return (
            stored is not None and stored == content_hash and not entry.get("incomplete")
            and (
                entry.get("ingest_options") == ingest_options
                or (not entry.get("retry_generation") and entry.get("ingest_options") is None)
            )
        )

    def source_record(self, source: str, *, include_tombstone: bool = False) -> dict | None:
        entry = self._load(strict=True).get(self.source_hash(source))
        if entry is not None and entry.get("tombstoned") and not include_tombstone:
            return None
        return entry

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
        ingest_options: str | None = None,
        incomplete: bool = False,
        retry_generation: str | None = None,
        generation_unit_ids: list[str] | None = None,
    ) -> None:
        """Register a source in the manifest.

        ``content_hash`` (optional) fingerprints the extracted text so a later
        re-ingest can tell whether the content CHANGED (re-distill) or is
        unchanged (serve cache) via ``has_unchanged_source``. Additive JSON key —
        entries written before this existed carry no ``content_hash`` and read as
        *changed* the first time (re-distill once, then stabilize).

        ``generation_unit_ids`` (incomplete entries only) names the units this
        generation's own writes returned, apart from the IDs it carried over.
        It survives a failed receipt save, so recovery can retire only them.
        """
        with self._edit() as manifest:
            entry = self._source_entry(
                source, source_type, extracted_path, original_path, unit_ids or [], content_hash,
                ingest_options, incomplete, retry_generation,
            )
            if incomplete and generation_unit_ids is not None:
                entry["generation_unit_ids"] = list(generation_unit_ids)
            manifest[self.source_hash(source)] = entry
            self._save(manifest)

    def add_generation_units(self, source: str, retry_generation: str, unit_ids: list[str]) -> None:
        """Record a rebuild attempt's stored units on the incomplete generation it replaces."""
        with self._edit() as manifest:
            entry = manifest.get(self.source_hash(source))
            if entry is None or not entry.get("incomplete") or entry.get("retry_generation") != retry_generation:
                return
            for field in ("unit_ids", "generation_unit_ids"):
                entry[field] = list(dict.fromkeys([*entry.get(field, []), *unit_ids]))
            self._save(manifest)

    def units_owned_elsewhere(self, source: str) -> set[str]:
        """Unit IDs other live sources own. Strict: an unreadable manifest raises."""
        key = self.source_hash(source)
        return {
            unit_id for h, entry in self._load(strict=True).items()
            if h != key and not entry.get("tombstoned") for unit_id in entry.get("unit_ids", [])
        }

    @staticmethod
    def _source_entry(
        source, source_type, extracted_path, original_path, unit_ids, content_hash,
        ingest_options, incomplete, retry_generation,
    ) -> dict:
        entry = {
            "source": source,
            "source_type": source_type,
            "extracted_path": str(extracted_path),
            "original_path": str(original_path) if original_path else None,
            "unit_ids": unit_ids,
            "content_hash": content_hash,
            "ingested_at": datetime.now(UTC).isoformat(),
        }
        if ingest_options is not None:
            entry["ingest_options"] = ingest_options
        if incomplete:
            entry["incomplete"] = True
        if retry_generation is not None:
            entry["retry_generation"] = retry_generation
        return entry

    def project_retry(self, receipt: RetryReceipt, unit_ids: list[str]) -> tuple[str | None, bool]:
        """Reconcile a receipt against the same locked manifest snapshot."""
        key = self.source_hash(receipt.source)
        incomplete = bool(receipt.pending)
        with self._edit() as manifest:
            entry = manifest.get(key)
            same = entry is not None and entry.get("retry_generation") == receipt.generation
            if receipt.projected and not same:
                raise RuntimeError("Knowledge manifest generation changed during retry")
            tombstoned = same and entry.get("tombstoned")
            if (tombstoned or receipt.unit_ids) and not unit_ids:
                if not tombstoned:
                    manifest[key] = {"retry_generation": receipt.generation, "tombstoned": True}
                    self._save(manifest)
                return None, True
            if not same or entry.get("tombstoned"):
                manifest[key] = entry = self._source_entry(
                    receipt.source, receipt.source_type, receipt.extracted_path, receipt.original_path,
                    unit_ids, receipt.content_hash, receipt.options, incomplete, receipt.generation,
                )
            else:
                entry["unit_ids"] = unit_ids
                entry["incomplete"] = incomplete
                if not incomplete:
                    entry.pop("generation_unit_ids", None)
            self._save(manifest)
            return entry.get("pageindex_doc_id"), False

    def add_unit_ids(self, source: str, unit_ids: list[str]) -> None:
        """Append unit IDs to an existing source entry."""
        h = self.source_hash(source)
        with self._edit() as manifest:
            if h in manifest:
                existing = manifest[h].get("unit_ids", [])
                manifest[h]["unit_ids"] = existing + unit_ids
                self._save(manifest)

    def remove_unit(self, unit_id: str) -> bool:
        removed, _ = self.remove_unit_with_tombstones(unit_id)
        return removed

    def remove_unit_with_tombstones(self, unit_id: str) -> tuple[bool, list[tuple[str, str]]]:
        """Drop a knowledge ``unit_id`` from its source entries.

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

        A pending receipt keeps only a hidden generation marker to distinguish
        a deletion from an interrupted first projection. Physical artifacts
        are left in place and re-ingest can replace them.

        Returns whether an entry changed and the source generations tombstoned.
        """
        if not self.manifest_path.is_file():
            return False, []
        removed = False
        tombstones = []
        with self._edit() as manifest:
            for h, entry in list(manifest.items()):
                unit_ids = entry.get("unit_ids", [])
                if unit_id not in unit_ids:
                    continue
                remaining = [u for u in unit_ids if u != unit_id]
                if remaining:
                    entry["unit_ids"] = remaining
                elif entry.get("incomplete") and entry.get("retry_generation"):
                    tombstones.append((entry["source"], entry["retry_generation"]))
                    manifest[h] = {"retry_generation": entry["retry_generation"], "tombstoned": True}
                else:
                    del manifest[h]
                removed = True
            if removed:
                self._save(manifest)
        return removed, tombstones

    def get_units_for_source(self, source: str) -> list[str]:
        """Get all knowledge unit IDs produced from a source."""
        manifest = self._load()
        h = self.source_hash(source)
        entry = manifest.get(h)
        return entry.get("unit_ids", []) if entry else []

    def add_tree_index(self, source: str, *, doc_id: str) -> None:
        """Associate a PageIndex doc_id with an existing source entry."""
        h = self.source_hash(source)
        with self._edit() as manifest:
            if h in manifest and not manifest[h].get("tombstoned"):
                manifest[h]["pageindex_doc_id"] = doc_id
                self._save(manifest)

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
            for h, entry in manifest.items() if not entry.get("tombstoned")
        ]
