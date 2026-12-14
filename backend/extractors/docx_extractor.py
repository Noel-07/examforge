"""DOCX document extractor preserving paragraph, heading, and table order."""

from pathlib import Path
from typing import Any

import docx
from docx.document import Document as DocxDocument
from docx.opc.exceptions import PackageNotFoundError
from docx.table import Table
from docx.text.paragraph import Paragraph
from lxml import etree

from backend.document_models import DocumentProcessingError
from backend.extractors.base import (
    DocumentExtractor,
    RawExtractionOutput,
    validate_ooxml_zip_archive,
)


class DOCXExtractor(DocumentExtractor):
    """Extracts ordered paragraphs, headings, and tables from .docx files."""

    file_type = "docx"
    allowed_extensions = (".docx",)
    allowed_mime_types = frozenset(
        {
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            "application/octet-stream",
        }
    )

    def validate_file_content(
        self,
        file_path: Path,
        header_bytes: bytes | None = None,
    ) -> None:
        validate_ooxml_zip_archive(
            file_path=file_path,
            required_entry="word/document.xml",
            format_label="DOCX",
            header_bytes=header_bytes,
        )

    @staticmethod
    def _extract_table_rows(table: Table) -> list[list[str]]:
        rows_data: list[list[str]] = []
        for row in table.rows:
            seen_tcs: set[int] = set()
            row_cells: list[str] = []
            for cell in row.cells:
                tc_id = id(cell._tc)
                if tc_id in seen_tcs:
                    continue
                seen_tcs.add(tc_id)
                cell_text = " ".join(
                    line.strip() for line in cell.text.splitlines() if line.strip()
                )
                row_cells.append(cell_text)
            if any(row_cells):
                rows_data.append(row_cells)
        return rows_data

    @staticmethod
    def _heading_level(paragraph: Paragraph) -> int | None:
        style_name = (paragraph.style.name if paragraph.style is not None else "") or ""
        lower_style = style_name.strip().lower()
        if lower_style == "title":
            return 1
        if lower_style.startswith("heading"):
            suffix = lower_style.replace("heading", "", 1).strip()
            if suffix.isdigit():
                return max(1, min(6, int(suffix)))
            return 1
        return None

    def extract(self, file_path: Path) -> RawExtractionOutput:
        archive_warnings = validate_ooxml_zip_archive(
            file_path=file_path,
            required_entry="word/document.xml",
            format_label="DOCX",
        )
        try:
            document: DocxDocument = docx.Document(str(file_path))
        except (PackageNotFoundError, etree.XMLSyntaxError, KeyError, ValueError, OSError) as exc:
            raise DocumentProcessingError(
                "Unable to read the DOCX file. It may be corrupted or malformed.",
                status_code=400,
            ) from exc

        blocks: list[dict[str, Any]] = []
        headings: list[dict[str, Any]] = []
        tables_meta: list[dict[str, Any]] = []
        text_chunks: list[str] = []
        warnings: list[str] = list(archive_warnings)

        table_counter = 0

        try:
            for item in document.iter_inner_content():
                if isinstance(item, Paragraph):
                    text = item.text.strip()
                    if not text:
                        continue
                    level = self._heading_level(item)
                    if level is not None:
                        headings.append({"level": level, "text": text})
                        blocks.append({"type": "heading", "level": level, "text": text})
                        text_chunks.append(f"{'#' * level} {text}")
                    else:
                        blocks.append({"type": "paragraph", "text": text})
                        text_chunks.append(text)
                elif isinstance(item, Table):
                    table_rows = self._extract_table_rows(item)
                    if not table_rows:
                        continue
                    table_counter += 1
                    tables_meta.append({"table_index": table_counter, "rows": table_rows})
                    blocks.append({"type": "table", "table_index": table_counter, "rows": table_rows})
                    formatted_rows = "\n".join(" | ".join(r) for r in table_rows)
                    text_chunks.append(f"[Table {table_counter}]\n{formatted_rows}")
        except (etree.XMLSyntaxError, KeyError, ValueError, TypeError) as exc:
            raise DocumentProcessingError(
                "Unable to parse DOCX document contents cleanly.",
                status_code=400,
            ) from exc

        section_count = max(1, len(document.sections)) if hasattr(document, "sections") else 1
        extracted_text = "\n\n".join(text_chunks).strip()

        if not extracted_text:
            warnings.append(
                "No extractable text was found in this DOCX file (document may be blank or contain only images)."
            )
            return RawExtractionOutput(
                total_pages_or_slides=section_count,
                extracted_text="",
                structured_content={
                    "unit": "sections",
                    "section_count": section_count,
                    "block_count": 0,
                    "page_count_exact": False,
                    "headings": [],
                    "tables": [],
                    "blocks": [],
                },
                extraction_status="empty",
                extraction_warnings=tuple(warnings),
            )

        return RawExtractionOutput(
            total_pages_or_slides=section_count,
            extracted_text=extracted_text,
            structured_content={
                "unit": "sections",
                "section_count": section_count,
                "block_count": len(blocks),
                "page_count_exact": False,
                "headings": headings,
                "tables": tables_meta,
                "blocks": blocks,
            },
            extraction_status="success",
            extraction_warnings=tuple(warnings),
        )
