"""Universal document validation, streaming upload handling, and extraction.

Coordinates Phase 1A extractors (`PDFExtractor`, `DOCXExtractor`,
`PPTXExtractor`, `TXTExtractor`) behind a single upload-processing pipeline
while keeping temporary file cleanup, size caps, and content checks strict.
"""

from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import tempfile
from typing import Any

from fastapi import UploadFile

from backend.document_models import DocumentProcessingError, StudyMaterial
from backend.extractors import (
    DOCXExtractor,
    DocumentExtractor,
    PDFExtractor,
    PPTXExtractor,
    TXTExtractor,
)
from backend.pdf_processor import (
    CHUNK_SIZE_BYTES,
    MAX_FILE_SIZE_BYTES,
    cleanup_temp_file,
)

# Stateless Phase 1A extractors keyed by canonical lowercase file extension.
_EXTENSION_EXTRACTORS: dict[str, DocumentExtractor] = {
    ".pdf": PDFExtractor(),
    ".docx": DOCXExtractor(),
    ".pptx": PPTXExtractor(),
    ".txt": TXTExtractor(),
}

SUPPORTED_EXTENSIONS: tuple[str, ...] = tuple(_EXTENSION_EXTRACTORS.keys())


def sanitize_document_filename(raw_filename: str | None) -> str:
    """Return a safe display filename stripped of directory traversal segments."""
    if not raw_filename:
        return "study_material"

    # Strip both Windows and POSIX path components before character sanitization.
    name_only = PureWindowsPath(raw_filename).name
    name_only = PurePosixPath(name_only).name
    cleaned = re.sub(r"[^A-Za-z0-9._ -]", "_", name_only).strip()
    return cleaned or "study_material"


def normalize_mime_type(content_type: str | None) -> str:
    """Normalize declared HTTP Content-Type by stripping optional parameters."""
    if not content_type:
        return ""
    return content_type.split(";", 1)[0].strip().lower()


def select_extractor(filename: str, content_type: str | None = None) -> DocumentExtractor:
    """Select and validate the extractor matching extension and declared MIME type."""
    extension = Path(filename).suffix.lower()
    extractor = _EXTENSION_EXTRACTORS.get(extension)
    if extractor is None:
        supported_label = ", ".join(SUPPORTED_EXTENSIONS)
        raise DocumentProcessingError(
            f"Unsupported file type '{extension or 'none'}'. Supported formats: {supported_label}.",
            status_code=400,
        )

    normalized_mime = normalize_mime_type(content_type)
    if normalized_mime and normalized_mime not in extractor.allowed_mime_types:
        raise DocumentProcessingError(
            f"Unsupported content type '{normalized_mime}' for {extractor.file_type.upper()} files.",
            status_code=400,
        )

    return extractor


def extract_document_file(
    file_path: Path,
    safe_filename: str,
    content_type: str | None = None,
) -> StudyMaterial:
    """Validate format/content and extract a file on disk into StudyMaterial."""
    extractor = select_extractor(safe_filename, content_type)
    return extractor.process_file(file_path, original_filename=safe_filename)


async def save_document_upload_to_temp_file(upload_file: UploadFile, suffix: str) -> Path:
    """Stream an UploadFile to a temporary file while enforcing the 10 MB limit."""
    temp_file = tempfile.NamedTemporaryFile(
        prefix="examforge_",
        suffix=suffix,
        delete=False,
    )
    temp_path = Path(temp_file.name)
    total_bytes = 0

    try:
        while True:
            chunk = await upload_file.read(CHUNK_SIZE_BYTES)
            if not chunk:
                break

            total_bytes += len(chunk)
            if total_bytes > MAX_FILE_SIZE_BYTES:
                raise DocumentProcessingError(
                    "File size exceeds the 10 MB upload limit.",
                    status_code=413,
                )

            temp_file.write(chunk)

        temp_file.close()

        if total_bytes == 0:
            format_label = suffix.lstrip(".").upper() or "document"
            raise DocumentProcessingError(
                f"The uploaded {format_label} file is empty (0 bytes).",
                status_code=400,
            )

        return temp_path
    except Exception:
        temp_file.close()
        cleanup_temp_file(temp_path)
        raise


async def process_uploaded_document(upload_file: UploadFile) -> StudyMaterial:
    """Validate, stream to temp storage, extract StudyMaterial, and clean up."""
    safe_filename = sanitize_document_filename(upload_file.filename)
    extractor = select_extractor(safe_filename, upload_file.content_type)
    suffix = Path(safe_filename).suffix.lower() or f".{extractor.file_type}"

    temp_path: Path | None = None
    try:
        temp_path = await save_document_upload_to_temp_file(upload_file, suffix=suffix)
        return extractor.process_file(temp_path, original_filename=safe_filename)
    finally:
        cleanup_temp_file(temp_path)
        await upload_file.close()


def _build_upload_message(material: StudyMaterial) -> tuple[bool, str]:
    """Derive extraction success boolean and user-facing message."""
    if material.extraction_status == "empty" or material.character_count == 0:
        warning_text = (
            material.extraction_warnings[0]
            if material.extraction_warnings
            else f"No extractable text was found in this {material.file_type.upper()} document."
        )
        return False, warning_text

    if material.extraction_status == "failed":
        warning_text = (
            material.extraction_warnings[0]
            if material.extraction_warnings
            else f"Failed to extract text from this {material.file_type.upper()} document."
        )
        return False, warning_text

    if material.extraction_status == "partial" and material.extraction_warnings:
        joined_warnings = " ".join(material.extraction_warnings)
        return True, f"Text extracted with warnings: {joined_warnings}"

    return True, "Text extracted successfully."


def build_upload_response_payload(
    material: StudyMaterial,
    upload_id: str | None = None,
    upload_expires_at: str | None = None,
) -> dict[str, Any]:
    """Build client-safe JSON payload preserving legacy PDF upload response fields."""
    success, message = _build_upload_message(material)
    return {
        "success": success,
        "upload_id": upload_id,
        "upload_expires_at": upload_expires_at,
        "material_id": material.material_id,
        "filename": material.original_filename,
        "file_type": material.file_type,
        "file_size": material.file_size,
        "extracted_text": material.extracted_text,
        "character_count": material.character_count,
        "extracted_character_count": material.character_count,
        "word_count": material.word_count,
        "total_pages_or_slides": material.total_pages_or_slides,
        "total_pages": material.total_pages_or_slides,
        "extraction_status": material.extraction_status,
        "extraction_warnings": list(material.extraction_warnings),
        "message": message,
    }
