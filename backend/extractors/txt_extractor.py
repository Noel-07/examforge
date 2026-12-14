"""Plain text (.txt) document extractor with encoding detection and binary rejection."""

import codecs
from pathlib import Path

from charset_normalizer import from_bytes

from backend.document_models import DocumentProcessingError
from backend.extractors.base import DocumentExtractor, RawExtractionOutput

_DISALLOWED_BINARY_PREFIXES = (
    b"%PDF-",
    b"PK\x03\x04",
    b"PK\x05\x06",
    b"\x7fELF",
    b"MZ",
    b"\x89PNG\r\n\x1a\n",
    b"\xff\xd8\xff",
    b"GIF87a",
    b"GIF89a",
)


class TXTExtractor(DocumentExtractor):
    """Extracts UTF-8, UTF-8 BOM, and legacy-encoded plain text files safely."""

    file_type = "txt"
    allowed_extensions = (".txt",)
    allowed_mime_types = frozenset({"text/plain", "application/octet-stream"})

    @staticmethod
    def _has_utf16_or_utf32_bom(data: bytes) -> bool:
        return data.startswith(
            (
                codecs.BOM_UTF16_LE,
                codecs.BOM_UTF16_BE,
                codecs.BOM_UTF32_LE,
                codecs.BOM_UTF32_BE,
            )
        )

    @staticmethod
    def _looks_binary_decoded(text: str) -> bool:
        if not text:
            return False
        if "\x00" in text:
            return True
        control_chars = sum(
            1
            for ch in text
            if ord(ch) < 32 and ch not in ("\n", "\r", "\t")
        )
        return (control_chars / max(1, len(text))) > 0.05

    def validate_file_content(
        self,
        file_path: Path,
        header_bytes: bytes | None = None,
    ) -> None:
        header = header_bytes if header_bytes is not None else self._read_header_bytes(file_path, 4096)
        for prefix in _DISALLOWED_BINARY_PREFIXES:
            if header.startswith(prefix):
                raise DocumentProcessingError(
                    "Invalid TXT file. Binary file content disguised as text was rejected.",
                    status_code=400,
                )

        if not self._has_utf16_or_utf32_bom(header) and b"\x00" in header:
            raise DocumentProcessingError(
                "Invalid TXT file. Null-byte binary content was detected.",
                status_code=400,
            )

    def _decode_bytes(self, raw_bytes: bytes) -> tuple[str, str, list[str]]:
        warnings: list[str] = []

        if raw_bytes.startswith(codecs.BOM_UTF8):
            try:
                return raw_bytes.decode("utf-8-sig"), "utf-8-sig", warnings
            except UnicodeDecodeError:
                pass

        if self._has_utf16_or_utf32_bom(raw_bytes):
            encoding = (
                "utf-32"
                if raw_bytes.startswith((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE))
                else "utf-16"
            )
            try:
                return raw_bytes.decode(encoding), encoding, warnings
            except UnicodeDecodeError as exc:
                raise DocumentProcessingError(
                    "Unable to decode BOM-marked text file cleanly.",
                    status_code=400,
                ) from exc

        try:
            return raw_bytes.decode("utf-8"), "utf-8", warnings
        except UnicodeDecodeError:
            pass

        match = from_bytes(raw_bytes).best()
        if match is not None and match.encoding:
            detected_encoding = match.encoding
            try:
                decoded = str(match)
                warnings.append(
                    f"Decoded text using legacy encoding '{detected_encoding}' instead of UTF-8."
                )
                return decoded, detected_encoding, warnings
            except (UnicodeDecodeError, ValueError):
                pass

        try:
            decoded = raw_bytes.decode("cp1252")
            warnings.append("Decoded text using fallback encoding 'cp1252' instead of UTF-8.")
            return decoded, "cp1252", warnings
        except UnicodeDecodeError:
            decoded = raw_bytes.decode("latin-1")
            warnings.append("Decoded text using fallback encoding 'latin-1' instead of UTF-8.")
            return decoded, "latin-1", warnings

    def extract(self, file_path: Path) -> RawExtractionOutput:
        try:
            raw_bytes = file_path.read_bytes()
        except OSError as exc:
            raise DocumentProcessingError("Unable to read TXT file.", status_code=400) from exc

        if not self._has_utf16_or_utf32_bom(raw_bytes) and b"\x00" in raw_bytes:
            raise DocumentProcessingError(
                "Invalid TXT file. Null-byte binary content was detected.",
                status_code=400,
            )

        decoded_text, detected_encoding, warnings = self._decode_bytes(raw_bytes)
        if self._looks_binary_decoded(decoded_text):
            raise DocumentProcessingError(
                "Invalid TXT file. Non-text control characters indicate binary content.",
                status_code=400,
            )

        normalized_lines = [
            line.rstrip()
            for line in decoded_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
        ]
        extracted_text = "\n".join(normalized_lines).strip()

        if not extracted_text:
            warnings.append("The uploaded TXT file contains only whitespace and no readable text.")
            return RawExtractionOutput(
                total_pages_or_slides=1,
                extracted_text="",
                structured_content={
                    "unit": "document",
                    "encoding": detected_encoding,
                    "line_count": 0,
                },
                extraction_status="empty",
                extraction_warnings=tuple(warnings),
            )

        line_count = len(extracted_text.splitlines())
        return RawExtractionOutput(
            total_pages_or_slides=1,
            extracted_text=extracted_text,
            structured_content={
                "unit": "document",
                "encoding": detected_encoding,
                "line_count": line_count,
            },
            extraction_status="success",
            extraction_warnings=tuple(warnings),
        )
