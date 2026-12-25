"""PDF validation and text extraction utilities for ExamForge AI.

Uses PyMuPDF (fitz) to validate uploaded PDF files, extract text safely from a
temporary file, and clean up temporary storage immediately after processing.
"""

from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
import re
import tempfile

import pymupdf
from fastapi import UploadFile

MAX_FILE_SIZE_BYTES = 10 * 1024 * 1024  # 10 MB
CHUNK_SIZE_BYTES = 64 * 1024  # 64 KB read chunks
ALLOWED_MIME_TYPES = {
    "application/pdf",
    "application/x-pdf",
    "application/octet-stream",
}
PDF_MAGIC_HEADER = b"%PDF-"


class PDFProcessingError(Exception):
    """Error raised when an uploaded PDF fails validation or extraction."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


@dataclass(frozen=True)
class PDFExtractionResult:
    """Structured result returned after processing an uploaded PDF."""

    success: bool
    filename: str
    total_pages: int
    extracted_text: str
    extracted_character_count: int
    message: str


def sanitize_filename(raw_filename: str | None) -> str:
    """Return a safe display filename without directory traversal segments."""
    if not raw_filename:
        return "document.pdf"

    # Strip both Windows and POSIX path components before cleaning characters.
    name_only = PureWindowsPath(raw_filename).name
    name_only = PurePosixPath(name_only).name
    cleaned = re.sub(r"[^A-Za-z0-9._ -]", "_", name_only).strip()
    return cleaned or "document.pdf"


def validate_upload_metadata(filename: str, content_type: str | None) -> None:
    """Validate the uploaded file extension and declared MIME type."""
    if not filename.lower().endswith(".pdf"):
        raise PDFProcessingError(
            "Invalid file type. Only .pdf files are accepted.",
            status_code=400,
        )

    if content_type and content_type.lower() not in ALLOWED_MIME_TYPES:
        raise PDFProcessingError(
            f"Unsupported content type '{content_type}'. Only PDF files are accepted.",
            status_code=400,
        )


async def save_upload_to_temp_file(upload_file: UploadFile) -> Path:
    """Stream an UploadFile to a temporary file while enforcing size and header checks."""
    temp_file = tempfile.NamedTemporaryFile(
        prefix="examforge_",
        suffix=".pdf",
        delete=False,
    )
    temp_path = Path(temp_file.name)
    total_bytes = 0
    header_buffer = bytearray()

    try:
        while True:
            chunk = await upload_file.read(CHUNK_SIZE_BYTES)
            if not chunk:
                break

            total_bytes += len(chunk)
            if total_bytes > MAX_FILE_SIZE_BYTES:
                raise PDFProcessingError(
                    "File size exceeds the 10 MB upload limit.",
                    status_code=413,
                )

            if len(header_buffer) < 1024:
                needed = 1024 - len(header_buffer)
                header_buffer.extend(chunk[:needed])

            temp_file.write(chunk)

        temp_file.close()

        if total_bytes == 0:
            raise PDFProcessingError(
                "The uploaded PDF file is empty (0 bytes).",
                status_code=400,
            )

        if PDF_MAGIC_HEADER not in bytes(header_buffer):
            raise PDFProcessingError(
                "Invalid file content. The uploaded file is not a valid PDF document.",
                status_code=400,
            )

        return temp_path
    except Exception:
        temp_file.close()
        cleanup_temp_file(temp_path)
        raise


def cleanup_temp_file(file_path: Path | None) -> None:
    """Delete a temporary file if it exists."""
    if file_path is not None and file_path.exists():
        file_path.unlink(missing_ok=True)


def extract_text_from_pdf_file(pdf_path: Path, safe_filename: str) -> PDFExtractionResult:
    """Extract readable text from a PDF on disk using PyMuPDF."""
    try:
        with pymupdf.open(stream=pdf_path.read_bytes(), filetype="pdf") as document:
            if document.needs_pass:
                raise PDFProcessingError(
                    "Password-protected PDFs are not supported.",
                    status_code=400,
                )

            total_pages = len(document)
            if total_pages == 0:
                return PDFExtractionResult(
                    success=False,
                    filename=safe_filename,
                    total_pages=0,
                    extracted_text="",
                    extracted_character_count=0,
                    message="The PDF contains no pages.",
                )

            page_texts: list[str] = []
            for page in document:
                text = page.get_text("text").strip()
                if text:
                    page_texts.append(text)

            extracted_text = "\n\n".join(page_texts)
            char_count = len(extracted_text)

            if char_count == 0:
                return PDFExtractionResult(
                    success=False,
                    filename=safe_filename,
                    total_pages=total_pages,
                    extracted_text="",
                    extracted_character_count=0,
                    message=(
                        "No extractable text was found in this PDF. "
                        "It may contain only blank pages or scanned images."
                    ),
                )

            return PDFExtractionResult(
                success=True,
                filename=safe_filename,
                total_pages=total_pages,
                extracted_text=extracted_text,
                extracted_character_count=char_count,
                message="Text extracted successfully.",
            )
    except PDFProcessingError:
        raise
    except (pymupdf.FileDataError, RuntimeError, ValueError) as exc:
        raise PDFProcessingError(
            "Unable to read the PDF file. It may be corrupted or malformed.",
            status_code=400,
        ) from exc


async def process_uploaded_pdf(upload_file: UploadFile) -> PDFExtractionResult:
    """Validate, temporarily save, extract text from, and clean up an uploaded PDF."""
    safe_filename = sanitize_filename(upload_file.filename)
    validate_upload_metadata(safe_filename, upload_file.content_type)

    temp_path: Path | None = None
    try:
        temp_path = await save_upload_to_temp_file(upload_file)
        return extract_text_from_pdf_file(temp_path, safe_filename)
    finally:
        cleanup_temp_file(temp_path)
        await upload_file.close()
