"""Confirm which local file belongs to an existing knowledge source key."""

from __future__ import annotations

import argparse
import json
import stat
import sys
from pathlib import Path

from genesis.knowledge.file_sources import (
    FileSourceError,
    _claim_token,
    _manifest_records,
    _matching_claim,
    _publish_claim,
    _unique_json_object,
    open_verified_file,
)
from genesis.knowledge.manifest import _TEXT_EXTENSIONS, ManifestManager
from genesis.knowledge.processors.registry import build_default_registry


def _regular_file(path: Path) -> bool:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(mode):
        raise FileSourceError("The retained artifact is not a regular file.")
    return True


def _legacy_evidence(manifest: ManifestManager, source: str, key: str) -> str:
    from genesis.knowledge.tree_index import _INDICES_DIR

    records = _manifest_records(manifest, strict=True)
    if key in records:
        record = records[key]
        if (not isinstance(record, dict) or record.get("source") != source
                or not isinstance(record.get("extracted_path"), str)
                or not isinstance(record.get("unit_ids", []), list)):
            raise FileSourceError("The legacy manifest record does not match the supplied source.")
    tree_path = _INDICES_DIR / f"{key}.json"
    has_tree = _regular_file(tree_path)
    if has_tree:
        tree = json.loads(tree_path.read_text(), object_pairs_hook=_unique_json_object)
        if (not isinstance(tree, dict) or tree.get("source") != source
                or not isinstance(tree.get("doc_id"), str) or not isinstance(tree.get("tree"), dict)
                or not isinstance(tree.get("indexed_at"), str)):
            raise FileSourceError("The legacy tree record does not match the supplied source.")
    if key in records:
        return "manifest"
    if has_tree:
        return "tree"
    if _regular_file(manifest.sources_dir / f"{key}.md"):
        return "extracted"
    try:
        for path in manifest.originals_dir.iterdir():
            if path.stem == key and path.suffix.lower() in _TEXT_EXTENSIONS and _regular_file(path):
                return "original"
    except FileNotFoundError:
        pass
    raise FileSourceError("No saved legacy record or complete artifact matches the source key.")


def reconcile_file_origin(
    manifest: ManifestManager, source: str, file: Path, *, apply: bool = False,
) -> dict:
    """Preview or explicitly confirm one legacy file origin for the operator."""
    registry = build_default_registry()
    if registry.get_url_processor(source) is not None or registry.get_processor(source) is None:
        raise FileSourceError("Supply the original source spelling of a supported local file.")
    try:
        if not file.is_absolute() or file.resolve(strict=True) != file:
            raise FileSourceError("Supply the canonical absolute path to the original file.")
        key = manifest.source_hash(source)
        claim = manifest.root / "file-origins" / key
        token = _claim_token(source, file)
        with open_verified_file(file, root=Path(file.anchor)):
            pass
        if _matching_claim(claim, token):
            status, evidence = "already_reconciled", "claim"
        else:
            evidence = _legacy_evidence(manifest, source, key)
            status = "preview"
            if apply:
                status = "reconciled" if _publish_claim(claim, token) else "already_reconciled"
    except (OSError, UnicodeError, json.JSONDecodeError, RuntimeError):
        raise FileSourceError("The file or its legacy evidence could not be verified.") from None
    return {
        "status": status, "source": source, "origin": str(file), "key": key, "evidence": evidence,
        "document_path_key": source == str(file) and file.suffix.lower() == ".pdf",
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", required=True, help="Exact existing source spelling")
    parser.add_argument("--file", required=True, type=Path, help="Canonical absolute original file path")
    parser.add_argument("--apply", action="store_true", help="Confirm this pairing and record the origin claim")
    args = parser.parse_args(argv)
    try:
        result = reconcile_file_origin(ManifestManager(), args.source, args.file, apply=args.apply)
    except FileSourceError as exc:
        print(f"Reconciliation refused: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
