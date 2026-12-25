"""PDF document extractor reusing the Stage 2 PyMuPDF extraction pipeline."""

from pathlib import Path
from typing import Any

import pymupdf

from backend.document_models import DocumentProcessingError
from backend.extractors.base import DocumentExtractor, RawExtractionOutput
from backend.pdf_processor import (
    ALLOWED_MIME_TYPES as PDF_ALLOWED_MIME_TYPES,
    PDF_MAGIC_HEADER,
    PDFProcessingError,
    extract_text_from_pdf_file,
)


class PDFExtractor(DocumentExtractor):
    """Extracts text and per-page metadata from PDF documents via PyMuPDF."""

    file_type = "pdf"
    allowed_extensions = (".pdf",)
    allowed_mime_types = frozenset(PDF_ALLOWED_MIME_TYPES)

    def validate_file_content(
        self,
        file_path: Path,
        header_bytes: bytes | None = None,
    ) -> None:
        header = header_bytes if header_bytes is not None else self._read_header_bytes(file_path, 1024)
        if PDF_MAGIC_HEADER not in header:
            raise DocumentProcessingError(
                "Invalid file content. The uploaded file is not a valid PDF document.",
                status_code=400,
            )

    def extract(self, file_path: Path) -> RawExtractionOutput:
        try:
            pdf_result = extract_text_from_pdf_file(file_path, file_path.name)
        except PDFProcessingError as exc:
            raise DocumentProcessingError(exc.message, status_code=exc.status_code) from exc

        if not pdf_result.success:
            return RawExtractionOutput(
                total_pages_or_slides=pdf_result.total_pages,
                extracted_text="",
                structured_content={
                    "unit": "page",
                    "total_pages": pdf_result.total_pages,
                    "pages": [],
                },
                extraction_status="empty",
                extraction_warnings=(pdf_result.message,),
            )

        page_items: list[dict[str, Any]] = []
        blank_pages: list[int] = []
        warnings: list[str] = []

        try:
            with pymupdf.open(stream=file_path.read_bytes(), filetype="pdf") as doc:
                for page_idx, page in enumerate(doc, start=1):
                    page_text = page.get_text("text").strip()
                    if not page_text:
                        blank_pages.append(page_idx)
                    page_items.append(
                        {
                            "page": page_idx,
                            "text": page_text,
                            "character_count": len(page_text),
                        }
                    )
        except (pymupdf.FileDataError, RuntimeError, ValueError):
            page_items = [
                {
                    "page": 1,
                    "text": pdf_result.extracted_text,
                    "character_count": pdf_result.extracted_character_count,
                }
            ]

        status = "success"
        if blank_pages:
            status = "partial"
            page_list = ", ".join(str(p) for p in blank_pages)
            warnings.append(
                f"Page(s) {page_list} contained no extractable text (blank or image-only)."
            )

        return RawExtractionOutput(
            total_pages_or_slides=pdf_result.total_pages,
            extracted_text=pdf_result.extracted_text,
            structured_content={
                "unit": "page",
                "total_pages": pdf_result.total_pages,
                "pages": page_items,
            },
            extraction_status=status,
            extraction_warnings=tuple(warnings),
        )
