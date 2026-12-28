"""AI question generation service for ExamForge AI.

Bridges extracted study material (`StudyMaterial` and legacy `PDFExtractionResult`)
to `backend.gemini_provider.GeminiQuestionProvider` with input normalization,
strict size/sufficiency validation, prompt-injection boundary preservation,
and zero fallback to demo questions.
"""

from collections import OrderedDict
from dataclasses import dataclass
import logging
import re
from threading import Lock

from backend.document_models import StudyMaterial
from backend.gemini_provider import (
    GeminiQuestionProvider,
    MAX_SOURCE_CHARS,
    MIN_SOURCE_CHARS,
    MIN_SOURCE_WORDS,
)
from backend.pdf_processor import PDFExtractionResult
from backend.question_engine import (
    ALLOWED_DIFFICULTIES,
    DEFAULT_QUESTION_COUNT,
    MAX_REQUESTABLE_COUNT,
    QuestionBatchResult,
    QuestionEngineError,
    QuestionProvider,
)

logger = logging.getLogger("examforge.ai_service")

DEFAULT_MAX_INPUT_CHARS = MAX_SOURCE_CHARS
DEFAULT_MIN_INPUT_CHARS = MIN_SOURCE_CHARS
DEFAULT_MIN_INPUT_WORDS = MIN_SOURCE_WORDS
ALLOWED_SERVICE_DIFFICULTIES = ALLOWED_DIFFICULTIES | {"mixed"}

_HORIZONTAL_WS_RE = re.compile(r"[^\S\n]+")
_MULTI_NEWLINE_RE = re.compile(r"\n{3,}")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


@dataclass(frozen=True)
class PreparedPDFText:
    """Validated and normalized study material extracted from a document."""

    text: str
    original_char_count: int
    normalized_char_count: int
    word_count: int


PreparedStudyMaterial = PreparedPDFText


def normalize_pdf_text(raw_text: str) -> str:
    """Normalize line endings and collapse excessive whitespace without altering meaning."""
    cleaned = raw_text.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _CONTROL_CHAR_RE.sub("", cleaned)

    normalized_lines = [
        _HORIZONTAL_WS_RE.sub(" ", line).strip()
        for line in cleaned.split("\n")
    ]
    collapsed = "\n".join(normalized_lines)
    collapsed = _MULTI_NEWLINE_RE.sub("\n\n", collapsed)
    return collapsed.strip()


normalize_study_text = normalize_pdf_text


class AIQuestionService:
    """Coordinates PDF text validation and Gemini MCQ generation."""

    def __init__(
        self,
        provider: QuestionProvider | None = None,
        max_input_chars: int = DEFAULT_MAX_INPUT_CHARS,
        min_input_chars: int = DEFAULT_MIN_INPUT_CHARS,
        min_input_words: int = DEFAULT_MIN_INPUT_WORDS,
    ) -> None:
        if isinstance(max_input_chars, bool) or not isinstance(max_input_chars, int) or max_input_chars < 1:
            raise ValueError("max_input_chars must be a positive integer.")
        if isinstance(min_input_chars, bool) or not isinstance(min_input_chars, int) or min_input_chars < 1:
            raise ValueError("min_input_chars must be a positive integer.")
        if isinstance(min_input_words, bool) or not isinstance(min_input_words, int) or min_input_words < 1:
            raise ValueError("min_input_words must be a positive integer.")
        if min_input_chars > max_input_chars:
            raise ValueError("min_input_chars cannot exceed max_input_chars.")

        self._provider = provider
        self.max_input_chars = max_input_chars
        self.min_input_chars = min_input_chars
        self.min_input_words = min_input_words
        self._prep_cache_lock = Lock()
        self._prep_cache: OrderedDict[tuple[str, int, str], PreparedPDFText] = OrderedDict()

    @property
    def effective_max_input_chars(self) -> int:
        """Return the enforced upper character limit capped at provider support."""
        return min(self.max_input_chars, MAX_SOURCE_CHARS)

    @staticmethod
    def validate_question_count(question_count: int) -> int:
        """Validate requested MCQ count using shared engine limits."""
        if isinstance(question_count, bool) or not isinstance(question_count, int):
            raise QuestionEngineError(
                "Requested question count must be an integer.",
                status_code=400,
            )
        if question_count < 1:
            raise QuestionEngineError(
                "Requested question count must be at least 1.",
                status_code=400,
            )
        if question_count > MAX_REQUESTABLE_COUNT:
            raise QuestionEngineError(
                f"Requested question count cannot exceed {MAX_REQUESTABLE_COUNT}.",
                status_code=400,
            )
        return question_count

    @staticmethod
    def validate_difficulty(difficulty: str | None) -> str:
        """Validate requested difficulty ('easy', 'medium', 'hard', or 'mixed')."""
        if difficulty is None:
            return "mixed"
        if not isinstance(difficulty, str):
            raise QuestionEngineError(
                f"Invalid difficulty '{difficulty}'. Must be one of {sorted(ALLOWED_SERVICE_DIFFICULTIES)}.",
                status_code=400,
            )

        normalized = difficulty.strip().lower()
        if normalized not in ALLOWED_SERVICE_DIFFICULTIES:
            raise QuestionEngineError(
                f"Invalid difficulty '{difficulty}'. Must be one of {sorted(ALLOWED_SERVICE_DIFFICULTIES)}.",
                status_code=400,
            )
        return normalized

    def _prepare_text(
        self,
        extracted_text: str | None,
        source_label: str = "study material",
    ) -> PreparedPDFText:
        """Validate and normalize extracted study text without silent truncation."""
        if extracted_text is None or not isinstance(extracted_text, str):
            raise QuestionEngineError(
                f"Extracted {source_label} text is empty or missing.",
                status_code=400,
            )

        original_char_count = len(extracted_text)
        if not extracted_text.strip():
            raise QuestionEngineError(
                f"Extracted {source_label} text is empty or contains only whitespace.",
                status_code=400,
            )

        normalized_text = normalize_pdf_text(extracted_text)
        if not normalized_text:
            raise QuestionEngineError(
                f"Extracted {source_label} text contains no usable study content after whitespace normalization.",
                status_code=400,
            )

        normalized_char_count = len(normalized_text)
        word_count = len(normalized_text.split())

        if normalized_char_count < self.min_input_chars or word_count < self.min_input_words:
            raise QuestionEngineError(
                f"Insufficient study material extracted from {source_label} "
                f"({normalized_char_count} characters, {word_count} words). "
                f"At least {self.min_input_chars} characters and "
                f"{self.min_input_words} words are required.",
                status_code=400,
            )

        limit = self.effective_max_input_chars
        if normalized_char_count > limit:
            raise QuestionEngineError(
                f"Extracted {source_label} text exceeds the maximum supported limit of {limit} characters "
                f"(received {normalized_char_count} characters after normalization). "
                "Please provide a shorter passage instead of truncating study material.",
                status_code=400,
            )

        return PreparedPDFText(
            text=normalized_text,
            original_char_count=original_char_count,
            normalized_char_count=normalized_char_count,
            word_count=word_count,
        )

    def prepare_pdf_text(self, extracted_text: str | None) -> PreparedPDFText:
        """Validate and normalize extracted PDF text without silent truncation."""
        return self._prepare_text(extracted_text, source_label="PDF")

    def prepare_study_material(self, material: StudyMaterial) -> PreparedStudyMaterial:
        """Validate a StudyMaterial instance and prepare its text for AI generation."""
        if not isinstance(material, StudyMaterial):
            raise QuestionEngineError(
                "Invalid StudyMaterial object.",
                status_code=400,
            )
        if material.extraction_status in {"empty", "failed"}:
            detail = (
                material.extraction_warnings[0]
                if material.extraction_warnings
                else f"Cannot generate questions from an {material.extraction_status} {material.file_type.upper()} extraction."
            )
            raise QuestionEngineError(detail, status_code=400)

        cache_key = (
            material.material_id,
            material.character_count,
            material.extraction_timestamp,
        )
        # Only use cache when limits match defaults/current service bounds.
        if (
            self.max_input_chars == DEFAULT_MAX_INPUT_CHARS
            and self.min_input_chars == DEFAULT_MIN_INPUT_CHARS
            and self.min_input_words == DEFAULT_MIN_INPUT_WORDS
        ):
            with self._prep_cache_lock:
                cached = self._prep_cache.get(cache_key)
                if cached is not None:
                    self._prep_cache.move_to_end(cache_key)
                    return cached

        prepared = self._prepare_text(
            material.extracted_text,
            source_label=material.file_type.upper(),
        )
        if (
            self.max_input_chars == DEFAULT_MAX_INPUT_CHARS
            and self.min_input_chars == DEFAULT_MIN_INPUT_CHARS
            and self.min_input_words == DEFAULT_MIN_INPUT_WORDS
        ):
            with self._prep_cache_lock:
                self._prep_cache[cache_key] = prepared
                self._prep_cache.move_to_end(cache_key)
                while len(self._prep_cache) > 32:
                    self._prep_cache.popitem(last=False)
        return prepared

    def _get_provider(self) -> QuestionProvider:
        if self._provider is None:
            self._provider = GeminiQuestionProvider()
        return self._provider

    def _generate_from_prepared(
        self,
        prepared: PreparedPDFText,
        question_count: int,
        difficulty: str | None,
        source_meta: str,
    ) -> QuestionBatchResult:
        validated_count = self.validate_question_count(question_count)
        validated_difficulty = self.validate_difficulty(difficulty)

        logger.info(
            "Starting AI question generation (%s, chars=%d, words=%d, count=%d, difficulty=%s)",
            source_meta,
            prepared.normalized_char_count,
            prepared.word_count,
            validated_count,
            validated_difficulty,
        )

        provider = self._get_provider()
        result = provider.get_questions(
            count=validated_count,
            source_text=prepared.text,
            difficulty=validated_difficulty,
        )

        if not isinstance(result, QuestionBatchResult) or result.is_demo:
            raise QuestionEngineError(
                "AI question provider returned an unexpected response.",
                status_code=502,
            )

        logger.info(
            "Completed AI question generation (provider=%s, returned=%d)",
            result.provider,
            result.returned_count,
        )
        return result

    def generate_from_study_material(
        self,
        material: StudyMaterial,
        question_count: int = DEFAULT_QUESTION_COUNT,
        difficulty: str | None = "mixed",
    ) -> QuestionBatchResult:
        """Validate a StudyMaterial object and generate validated MCQs via Gemini."""
        self.validate_question_count(question_count)
        self.validate_difficulty(difficulty)
        prepared = self.prepare_study_material(material)
        return self._generate_from_prepared(
            prepared=prepared,
            question_count=question_count,
            difficulty=difficulty,
            source_meta=f"material_id={material.material_id}, file_type={material.file_type}",
        )

    def generate_from_pdf_text(
        self,
        extracted_text: str | None,
        question_count: int = DEFAULT_QUESTION_COUNT,
        difficulty: str | None = "mixed",
    ) -> QuestionBatchResult:
        """Validate extracted PDF text and generate validated MCQs via Gemini."""
        self.validate_question_count(question_count)
        self.validate_difficulty(difficulty)
        prepared = self.prepare_pdf_text(extracted_text)
        return self._generate_from_prepared(
            prepared=prepared,
            question_count=question_count,
            difficulty=difficulty,
            source_meta="source=raw_text",
        )

    def generate_from_pdf_result(
        self,
        extraction_result: PDFExtractionResult,
        question_count: int = DEFAULT_QUESTION_COUNT,
        difficulty: str | None = "mixed",
    ) -> QuestionBatchResult:
        """Generate validated MCQs directly from a PDFExtractionResult object."""
        if not isinstance(extraction_result, PDFExtractionResult):
            raise QuestionEngineError(
                "Invalid PDF extraction result object.",
                status_code=400,
            )
        if not extraction_result.success:
            raise QuestionEngineError(
                "Cannot generate questions from a failed PDF extraction.",
                status_code=400,
            )

        logger.info(
            "Preparing PDF extraction result for AI generation (file=%s, pages=%d)",
            extraction_result.filename,
            extraction_result.total_pages,
        )
        return self.generate_from_pdf_text(
            extracted_text=extraction_result.extracted_text,
            question_count=question_count,
            difficulty=difficulty,
        )
