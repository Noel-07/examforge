"""PPTX document extractor preserving slide numbers, titles, text frames, tables, and notes."""

from pathlib import Path
from typing import Any

from lxml import etree
from pptx import Presentation
from pptx.exc import PackageNotFoundError

from backend.document_models import DocumentProcessingError
from backend.extractors.base import (
    DocumentExtractor,
    RawExtractionOutput,
    validate_ooxml_zip_archive,
)


class PPTXExtractor(DocumentExtractor):
    """Extracts ordered slide text, titles, tables, and notes from .pptx files."""

    file_type = "pptx"
    allowed_extensions = (".pptx",)
    allowed_mime_types = frozenset(
        {
            "application/vnd.openxmlformats-officedocument.presentationml.presentation",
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
            required_entry="ppt/presentation.xml",
            format_label="PPTX",
            header_bytes=header_bytes,
        )

    @staticmethod
    def _extract_table_rows(table: Any) -> list[list[str]]:
        rows_data: list[list[str]] = []
        for row in table.rows:
            row_cells = [
                " ".join(line.strip() for line in cell.text.splitlines() if line.strip())
                for cell in row.cells
            ]
            if any(row_cells):
                rows_data.append(row_cells)
        return rows_data

    def extract(self, file_path: Path) -> RawExtractionOutput:
        archive_warnings = validate_ooxml_zip_archive(
            file_path=file_path,
            required_entry="ppt/presentation.xml",
            format_label="PPTX",
        )
        try:
            presentation = Presentation(str(file_path))
        except (PackageNotFoundError, etree.XMLSyntaxError, KeyError, ValueError, OSError) as exc:
            raise DocumentProcessingError(
                "Unable to read the PPTX presentation. It may be corrupted or malformed.",
                status_code=400,
            ) from exc

        slides_meta: list[dict[str, Any]] = []
        slide_blocks: list[str] = []
        blank_slides: list[int] = []
        warnings: list[str] = list(archive_warnings)

        try:
            total_slides = len(presentation.slides)
            for slide_number, slide in enumerate(presentation.slides, start=1):
                title_shape = getattr(slide.shapes, "title", None)
                title_text = ""
                if title_shape is not None and getattr(title_shape, "has_text_frame", False):
                    title_text = " ".join(
                        line.strip()
                        for line in title_shape.text_frame.text.splitlines()
                        if line.strip()
                    )

                body_segments: list[str] = []
                slide_tables: list[dict[str, Any]] = []

                for shape in slide.shapes:
                    if title_shape is not None and shape is title_shape:
                        continue

                    if getattr(shape, "has_text_frame", False):
                        para_lines = [
                            para.text.strip()
                            for para in shape.text_frame.paragraphs
                            if para.text and para.text.strip()
                        ]
                        if para_lines:
                            body_segments.append("\n".join(para_lines))

                    if getattr(shape, "has_table", False):
                        table_rows = self._extract_table_rows(shape.table)
                        if table_rows:
                            table_idx = len(slide_tables) + 1
                            slide_tables.append({"table_index": table_idx, "rows": table_rows})
                            formatted = "\n".join(" | ".join(r) for r in table_rows)
                            body_segments.append(f"[Table {table_idx}]\n{formatted}")

                notes_text = ""
                try:
                    if slide.has_notes_slide and slide.notes_slide.notes_text_frame is not None:
                        notes_text = "\n".join(
                            line.strip()
                            for line in slide.notes_slide.notes_text_frame.text.splitlines()
                            if line.strip()
                        )
                except Exception:
                    notes_text = ""

                has_any_text = bool(title_text or body_segments or notes_text)
                if not has_any_text:
                    blank_slides.append(slide_number)
                else:
                    header_line = (
                        f"[Slide {slide_number}: {title_text}]"
                        if title_text
                        else f"[Slide {slide_number}]"
                    )
                    parts = [header_line, *body_segments]
                    if notes_text:
                        parts.append(f"[Speaker Notes]\n{notes_text}")
                    slide_blocks.append("\n".join(parts))

                slides_meta.append(
                    {
                        "slide": slide_number,
                        "title": title_text,
                        "body": "\n\n".join(body_segments),
                        "notes": notes_text,
                        "tables": slide_tables,
                    }
                )
        except (etree.XMLSyntaxError, KeyError, ValueError, TypeError) as exc:
            raise DocumentProcessingError(
                "Unable to parse PPTX slide contents cleanly.",
                status_code=400,
            ) from exc

        extracted_text = "\n\n".join(slide_blocks).strip()

        if total_slides == 0 or not extracted_text:
            warnings.append(
                "No extractable text was found in this PPTX presentation (blank or image-only slides)."
            )
            return RawExtractionOutput(
                total_pages_or_slides=total_slides,
                extracted_text="",
                structured_content={
                    "unit": "slide",
                    "total_slides": total_slides,
                    "slides": slides_meta,
                },
                extraction_status="empty",
                extraction_warnings=tuple(warnings),
            )

        status = "success"
        if blank_slides:
            status = "partial"
            blank_str = ", ".join(str(s) for s in blank_slides)
            warnings.append(
                f"Slide(s) {blank_str} contained no extractable text (blank or image-only)."
            )

        return RawExtractionOutput(
            total_pages_or_slides=total_slides,
            extracted_text=extracted_text,
            structured_content={
                "unit": "slide",
                "total_slides": total_slides,
                "slides": slides_meta,
            },
            extraction_status=status,
            extraction_warnings=tuple(warnings),
        )
