"""Common immutable document representation and exceptions for ExamForge AI (Phase 1A).

Defines `StudyMaterial` as the standardized internal model produced by all
document extractors (`PDFExtractor`, `DOCXExtractor`, `PPTXExtractor`,
`TXTExtractor`) without coupling extractors to FastAPI routes or AI providers.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
import re
from types import MappingProxyType
from typing import Any
import uuid

ALLOWED_FILE_TYPES = frozenset({"pdf", "docx", "pptx", "txt"})
ALLOWED_EXTRACTION_STATUSES = frozenset({"success", "partial", "empty", "failed"})

# Archive expansion safeguards for OOXML formats (.docx, .pptx).
MAX_ZIP_UNCOMPRESSED_BYTES = 50 * 1024 * 1024  # 50 MB decompressed ceiling
MAX_ZIP_ENTRY_COUNT = 2000
MAX_ZIP_COMPRESSION_RATIO = 100


class DocumentProcessingError(Exception):
    """Error raised when a document fails format, security, or extraction checks."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


def _freeze_mapping(value: Any) -> Any:
    """Recursively freeze dict/list structures so StudyMaterial stays immutable."""
    if isinstance(value, Mapping):
        return MappingProxyType({str(k): _freeze_mapping(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_mapping(item) for item in value)
    return value


def _unfreeze_value(value: Any) -> Any:
    """Convert frozen mapping/tuple payloads back to plain JSON-safe dicts/lists."""
    if isinstance(value, Mapping):
        return {str(k): _unfreeze_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_unfreeze_value(item) for item in value]
    return value


def generate_material_id() -> str:
    """Generate a unique internal identifier for an extracted StudyMaterial."""
    return f"mat-{uuid.uuid4().hex[:16]}"


@dataclass(frozen=True)
class StudyMaterial:
    """Immutable, standardized representation of extracted study material."""

    material_id: str
    original_filename: str
    file_type: str
    file_size: int
    extraction_timestamp: str
    total_pages_or_slides: int
    extracted_text: str
    structured_content: Mapping[str, Any]
    character_count: int
    word_count: int
    extraction_status: str
    extraction_warnings: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.material_id, str) or not self.material_id.strip():
            raise ValueError("material_id must be a non-empty string.")
        if not isinstance(self.original_filename, str) or not self.original_filename.strip():
            raise ValueError("original_filename must be a non-empty string.")

        normalized_type = (self.file_type or "").strip().lower()
        if normalized_type not in ALLOWED_FILE_TYPES:
            raise ValueError(
                f"Invalid file_type '{self.file_type}'. Allowed: {sorted(ALLOWED_FILE_TYPES)}."
            )
        object.__setattr__(self, "file_type", normalized_type)

        if isinstance(self.file_size, bool) or not isinstance(self.file_size, int) or self.file_size < 0:
            raise ValueError("file_size must be a non-negative integer.")
        if (
            isinstance(self.total_pages_or_slides, bool)
            or not isinstance(self.total_pages_or_slides, int)
            or self.total_pages_or_slides < 0
        ):
            raise ValueError("total_pages_or_slides must be a non-negative integer.")

        if not isinstance(self.extracted_text, str):
            raise ValueError("extracted_text must be a string.")
        if (
            isinstance(self.character_count, bool)
            or not isinstance(self.character_count, int)
            or self.character_count < 0
        ):
            raise ValueError("character_count must be a non-negative integer.")
        if (
            isinstance(self.word_count, bool)
            or not isinstance(self.word_count, int)
            or self.word_count < 0
        ):
            raise ValueError("word_count must be a non-negative integer.")

        normalized_status = (self.extraction_status or "").strip().lower()
        if normalized_status not in ALLOWED_EXTRACTION_STATUSES:
            raise ValueError(
                f"Invalid extraction_status '{self.extraction_status}'. "
                f"Allowed: {sorted(ALLOWED_EXTRACTION_STATUSES)}."
            )
        object.__setattr__(self, "extraction_status", normalized_status)

        if not isinstance(self.extraction_timestamp, str) or not self.extraction_timestamp.strip():
            raise ValueError("extraction_timestamp must be a non-empty ISO timestamp string.")

        if not isinstance(self.structured_content, Mapping):
            raise ValueError("structured_content must be a mapping.")
        object.__setattr__(self, "structured_content", _freeze_mapping(self.structured_content))

        if isinstance(self.extraction_warnings, (str, bytes)) or not isinstance(
            self.extraction_warnings, Sequence
        ):
            raise ValueError("extraction_warnings must be a sequence of strings.")
        warnings_tuple = tuple(
            str(item).strip() for item in self.extraction_warnings if str(item).strip()
        )
        object.__setattr__(self, "extraction_warnings", warnings_tuple)

    @classmethod
    def from_extraction(
        cls,
        *,
        original_filename: str,
        file_type: str,
        file_size: int,
        total_pages_or_slides: int,
        extracted_text: str,
        structured_content: Mapping[str, Any] | None = None,
        extraction_status: str = "success",
        extraction_warnings: Sequence[str] = (),
        material_id: str | None = None,
        extraction_timestamp: str | None = None,
    ) -> "StudyMaterial":
        """Build a validated StudyMaterial with computed character and word counts."""
        text = extracted_text or ""
        char_count = len(text)
        word_count = len(re.findall(r"\S+", text))
        timestamp = extraction_timestamp or datetime.now(timezone.utc).isoformat()
        return cls(
            material_id=material_id or generate_material_id(),
            original_filename=original_filename,
            file_type=file_type,
            file_size=file_size,
            extraction_timestamp=timestamp,
            total_pages_or_slides=total_pages_or_slides,
            extracted_text=text,
            structured_content=structured_content or {},
            character_count=char_count,
            word_count=word_count,
            extraction_status=extraction_status,
            extraction_warnings=tuple(extraction_warnings),
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize StudyMaterial into a plain JSON-compatible dictionary."""
        return {
            "material_id": self.material_id,
            "original_filename": self.original_filename,
            "file_type": self.file_type,
            "file_size": self.file_size,
            "extraction_timestamp": self.extraction_timestamp,
            "total_pages_or_slides": self.total_pages_or_slides,
            "extracted_text": self.extracted_text,
            "structured_content": _unfreeze_value(self.structured_content),
            "character_count": self.character_count,
            "word_count": self.word_count,
            "extraction_status": self.extraction_status,
            "extraction_warnings": list(self.extraction_warnings),
        }
