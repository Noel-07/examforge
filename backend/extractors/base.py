"""Abstract base interface, ZIP archive security checks, and extraction contracts."""

from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any
import zipfile

from backend.document_models import (
    ALLOWED_EXTRACTION_STATUSES,
    DocumentProcessingError,
    MAX_ZIP_COMPRESSION_RATIO,
    MAX_ZIP_ENTRY_COUNT,
    MAX_ZIP_UNCOMPRESSED_BYTES,
    StudyMaterial,
)

ZIP_MAGIC_PREFIXES = (b"PK\x03\x04", b"PK\x05\x06")


@dataclass(frozen=True)
class RawExtractionOutput:
    """Consistent extraction payload returned by every DocumentExtractor."""

    total_pages_or_slides: int
    extracted_text: str
    structured_content: dict[str, Any]
    extraction_status: str
    extraction_warnings: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if (
            isinstance(self.total_pages_or_slides, bool)
            or not isinstance(self.total_pages_or_slides, int)
            or self.total_pages_or_slides < 0
        ):
            raise ValueError("total_pages_or_slides must be a non-negative integer.")
        if not isinstance(self.extracted_text, str):
            raise ValueError("extracted_text must be a string.")
        if not isinstance(self.structured_content, dict):
            raise ValueError("structured_content must be a dictionary.")

        normalized_status = (self.extraction_status or "").strip().lower()
        if normalized_status not in ALLOWED_EXTRACTION_STATUSES:
            raise ValueError(
                f"Invalid extraction_status '{self.extraction_status}'. "
                f"Allowed: {sorted(ALLOWED_EXTRACTION_STATUSES)}."
            )
        object.__setattr__(self, "extraction_status", normalized_status)

        if isinstance(self.extraction_warnings, (str, bytes)) or not isinstance(
            self.extraction_warnings, Sequence
        ):
            raise ValueError("extraction_warnings must be a sequence of strings.")
        object.__setattr__(
            self,
            "extraction_warnings",
            tuple(str(w).strip() for w in self.extraction_warnings if str(w).strip()),
        )


def validate_ooxml_zip_archive(
    file_path: Path,
    required_entry: str,
    format_label: str,
    header_bytes: bytes | None = None,
) -> tuple[str, ...]:
    """Validate OOXML ZIP signature, entry count, expansion ceiling, and structure."""
    prefix = header_bytes if header_bytes is not None else DocumentExtractor._read_header_bytes(file_path, 16)
    if not any(prefix.startswith(sig) for sig in ZIP_MAGIC_PREFIXES):
        raise DocumentProcessingError(
            f"Invalid file content. The uploaded file is not a valid {format_label} archive.",
            status_code=400,
        )

    compressed_file_size = max(1, file_path.stat().st_size)
    warnings: list[str] = []

    try:
        with zipfile.ZipFile(file_path, "r") as archive:
            infos = archive.infolist()
            if len(infos) > MAX_ZIP_ENTRY_COUNT:
                raise DocumentProcessingError(
                    f"{format_label} archive contains too many entries ({len(infos)}).",
                    status_code=400,
                )

            total_uncompressed = 0
            entry_names: set[str] = set()
            has_macro = False

            for info in infos:
                if info.flag_bits & 0x1:
                    raise DocumentProcessingError(
                        f"Password-protected or encrypted {format_label} files are not supported.",
                        status_code=400,
                    )

                normalized_entry = info.filename.replace("\\", "/")
                parts = PurePosixPath(normalized_entry).parts
                if normalized_entry.startswith("/") or ".." in parts:
                    raise DocumentProcessingError(
                        f"Unsafe archive entry path detected inside {format_label} file.",
                        status_code=400,
                    )

                total_uncompressed += max(0, int(info.file_size))
                if total_uncompressed > MAX_ZIP_UNCOMPRESSED_BYTES:
                    raise DocumentProcessingError(
                        f"{format_label} archive exceeds the maximum uncompressed size limit.",
                        status_code=413,
                    )

                entry_names.add(normalized_entry)
                if normalized_entry.lower().endswith("vbaproject.bin"):
                    has_macro = True

            if (
                total_uncompressed > 1024 * 1024
                and (total_uncompressed / compressed_file_size) > MAX_ZIP_COMPRESSION_RATIO
            ):
                raise DocumentProcessingError(
                    f"{format_label} archive exceeded safe compression ratio limits.",
                    status_code=400,
                )

            if required_entry not in entry_names:
                raise DocumentProcessingError(
                    f"Invalid {format_label} document structure (missing '{required_entry}').",
                    status_code=400,
                )

            if has_macro:
                warnings.append(
                    "Embedded macro binary detected and ignored; macros are never executed."
                )
    except DocumentProcessingError:
        raise
    except (zipfile.BadZipFile, OSError, ValueError) as exc:
        raise DocumentProcessingError(
            f"Unable to read {format_label} file. The archive is corrupted or malformed.",
            status_code=400,
        ) from exc

    return tuple(warnings)


class DocumentExtractor(ABC):
    """Base interface implemented by format-specific study material extractors."""

    file_type: str
    allowed_extensions: tuple[str, ...]
    allowed_mime_types: frozenset[str]

    @abstractmethod
    def validate_file_content(
        self,
        file_path: Path,
        header_bytes: bytes | None = None,
    ) -> None:
        """Verify binary signature or container structure before extraction."""

    @abstractmethod
    def extract(self, file_path: Path) -> RawExtractionOutput:
        """Extract text, structural metadata, status, and warnings from `file_path`."""

    @staticmethod
    def _read_header_bytes(file_path: Path, max_bytes: int = 1024) -> bytes:
        with file_path.open("rb") as handle:
            return handle.read(max_bytes)

    def process_file(
        self,
        file_path: Path | str,
        original_filename: str | None = None,
        material_id: str | None = None,
    ) -> StudyMaterial:
        """Validate a document on disk and build a standardized StudyMaterial."""
        resolved_path = Path(file_path)
        if not resolved_path.is_file():
            raise DocumentProcessingError("Uploaded document file was not found.", status_code=400)

        file_size = resolved_path.stat().st_size
        if file_size == 0:
            raise DocumentProcessingError(
                f"The uploaded {self.file_type.upper()} file is empty (0 bytes).",
                status_code=400,
            )

        header = self._read_header_bytes(resolved_path)
        self.validate_file_content(resolved_path, header_bytes=header)
        raw_output = self.extract(resolved_path)

        display_name = (original_filename or resolved_path.name).strip() or f"document.{self.file_type}"
        return StudyMaterial.from_extraction(
            material_id=material_id,
            original_filename=display_name,
            file_type=self.file_type,
            file_size=file_size,
            total_pages_or_slides=raw_output.total_pages_or_slides,
            extracted_text=raw_output.extracted_text,
            structured_content=raw_output.structured_content,
            extraction_status=raw_output.extraction_status,
            extraction_warnings=raw_output.extraction_warnings,
        )
