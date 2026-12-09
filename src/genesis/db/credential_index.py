"""Canonical SQLite keys and FTS tag text for outbound credential checks."""

from __future__ import annotations

import json

CREDENTIAL_DOMAIN = "reference.credentials"
_CREDENTIAL_TAGS = frozenset((CREDENTIAL_DOMAIN, "credentials"))
# Python str.strip() whitespace, including older keys padded before canonical writes.
_SQL_WHITESPACE = "char(9,10,11,12,13,28,29,30,31,32,133,160,5760,8192,8193,8194,8195,8196,8197,8198,8199,8200,8201,8202,8232,8233,8239,8287,12288)"
_PROJECT_KEY = f"lower(trim(project_type, {_SQL_WHITESPACE}))"
_DOMAIN_KEY = f"lower(trim(domain, {_SQL_WHITESPACE}))"
CREDENTIAL_WHERE = f"{_PROJECT_KEY} = 'reference' AND {_DOMAIN_KEY} = ?"
CREDENTIAL_LOOKUP_INDEX = (
    f"CREATE INDEX IF NOT EXISTS idx_knowledge_units_credential_key "
    f"ON knowledge_units({_PROJECT_KEY}, {_DOMAIN_KEY}, id)"
)


def tag_values(tags):
    """Decode list or space-separated tags. None indicates an unexpected shape."""
    if tags is None:
        return ()
    if isinstance(tags, str):
        try:
            tags = json.loads(tags)
        except (ValueError, RecursionError):
            tags = tags.split()
        if isinstance(tags, str):
            tags = [tags]
    return tags if isinstance(tags, (list, tuple, set, frozenset)) else None


def contains_credential_tag(tags) -> bool:
    return any(str(tag).strip().lower() in _CREDENTIAL_TAGS for tag in tags)


def normalize_indexed_tags(raw: str | None) -> str | None:
    """Give exact credential tags ASCII token boundaries in the FTS copy."""
    if not raw or not contains_credential_tag(tag_values(raw) or ()):
        return raw
    try:
        decoded = json.loads(raw)
    except (ValueError, RecursionError):
        # These are already separate tags under the whitespace-delimited format.
        return " ".join(raw.split())
    if isinstance(decoded, str):
        return json.dumps(decoded.strip().lower())
    indexed = [
        tag.strip().lower() if isinstance(tag, str) and tag.strip().lower() in _CREDENTIAL_TAGS else tag
        for tag in decoded
    ]
    return json.dumps(indexed)
