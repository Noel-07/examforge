"""Modular document extractors for ExamForge AI (Phase 1A)."""

from backend.extractors.base import DocumentExtractor, RawExtractionOutput
from backend.extractors.docx_extractor import DOCXExtractor
from backend.extractors.pdf_extractor import PDFExtractor
from backend.extractors.pptx_extractor import PPTXExtractor
from backend.extractors.txt_extractor import TXTExtractor

__all__ = [
    "DocumentExtractor",
    "RawExtractionOutput",
    "PDFExtractor",
    "DOCXExtractor",
    "PPTXExtractor",
    "TXTExtractor",
]
