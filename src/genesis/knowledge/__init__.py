"""Knowledge ingestion pipeline — content processing, distillation, and orchestration."""

from dataclasses import dataclass, field

#: The quality flag of a credential unit that could not be stored (by reason).
CREDENTIAL_NOT_STORED = "credential_unit_not_stored:"
RETRY_UNAVAILABLE = "credential_retry_unavailable"


@dataclass
class IngestResult:
    """Result of a single source ingestion."""

    source: str
    source_type: str
    units_created: int
    unit_ids: list[str] = field(default_factory=list)
    quality_flags: list[str] = field(default_factory=list)
    error: str | None = None
    tree_index_doc_id: str | None = None
