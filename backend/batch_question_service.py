"""Sequential AI batch question generation with cross-batch deduplication (Stage 8.2).

Coordinates `AIQuestionService` preparation, `GeminiQuestionProvider` calls in
small sequential batches (default: 5 questions), cross-batch duplicate detection,
bounded transient retries, bounded top-up generation, and optional SQLite job/batch
progress persistence without ever falling back to demo questions.
"""

from collections import Counter
from collections.abc import Callable, Sequence
import logging
import math
import re
import time
import uuid

from backend.ai_question_service import AIQuestionService
from backend.document_models import StudyMaterial
from backend.gemini_provider import GeminiQuestionProvider
from backend.job_store import DEFAULT_BATCH_SIZE, SQLiteJobStore
from backend.question_engine import (
    DEFAULT_QUESTION_COUNT,
    MAX_REQUESTABLE_COUNT,
    Question,
    QuestionBatchResult,
    QuestionEngineError,
    QuestionProvider,
    validate_and_deduplicate_questions,
)

logger = logging.getLogger("examforge.batch_questions")

MAX_BATCH_TOTAL_QUESTIONS = 40
MAX_CONFIGURABLE_BATCH_SIZE = 10
DEFAULT_MAX_TRANSIENT_RETRIES = 2
DEFAULT_MAX_TOPUP_ATTEMPTS = 2
NEAR_DUPLICATE_JACCARD_THRESHOLD = 0.85

_NON_ALNUM_SPACE_RE = re.compile(r"[^a-z0-9\s]+")
_MULTI_SPACE_RE = re.compile(r"\s+")
_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "do",
        "does",
        "following",
        "for",
        "from",
        "how",
        "in",
        "into",
        "is",
        "it",
        "of",
        "on",
        "or",
        "that",
        "the",
        "these",
        "this",
        "to",
        "what",
        "when",
        "where",
        "which",
        "why",
        "with",
    }
)


class BatchCancelledError(QuestionEngineError):
    """Raised cleanly when a batch job is cooperatively cancelled mid-run."""

    def __init__(self, message: str = "Examination generation was cancelled by the user.") -> None:
        super().__init__(message, status_code=499)


def normalize_question_stem(question_text: str) -> str:
    """Normalize a question stem for exact cross-batch duplicate comparison."""
    lowered = _NON_ALNUM_SPACE_RE.sub(" ", (question_text or "").casefold())
    return _MULTI_SPACE_RE.sub(" ", lowered).strip()


def _stem_content_tokens(question_text: str) -> set[str]:
    normalized = normalize_question_stem(question_text)
    return {
        tok
        for tok in normalized.split()
        if tok not in _STOPWORDS
    }


def is_duplicate_question(
    candidate: Question,
    existing_questions: Sequence[Question],
) -> bool:
    """Return True if candidate matches an existing question exactly or nearly."""
    cand_norm = normalize_question_stem(candidate.question)
    if not cand_norm:
        return True

    cand_tokens = _stem_content_tokens(candidate.question)
    for existing in existing_questions:
        exist_norm = normalize_question_stem(existing.question)
        if cand_norm == exist_norm:
            return True

        exist_tokens = _stem_content_tokens(existing.question)
        if len(cand_tokens) >= 4 and len(exist_tokens) >= 4:
            union_size = len(cand_tokens | exist_tokens)
            if union_size > 0:
                jaccard = len(cand_tokens & exist_tokens) / union_size
                if jaccard >= NEAR_DUPLICATE_JACCARD_THRESHOLD:
                    return True
    return False


def classify_generation_error(exc: QuestionEngineError) -> str:
    """Classify a QuestionEngineError into timeout, connection, api, or validation."""
    lower_msg = (exc.message or "").lower()
    if exc.status_code == 504:
        if "network error while connecting" in lower_msg:
            return "connection"
        return "timeout"
    if exc.status_code in (401, 403, 404, 429) or "gemini api" in lower_msg:
        return "api"
    return "validation"


def is_transient_batch_error(exc: QuestionEngineError) -> bool:
    """Return True only for bounded-retryable transient Gemini/network errors."""
    lower_msg = (exc.message or "").lower()
    if exc.status_code in (400, 401, 403, 404, 429):
        return False
    if "authentication failed" in lower_msg or "quota" in lower_msg or "not found" in lower_msg:
        return False
    if exc.status_code == 504:
        return True
    if exc.status_code == 502:
        transient_markers = (
            "status 500",
            "status 502",
            "status 503",
            "status 504",
            "service_unavailable",
            "high demand",
            "temporarily unavailable",
            "overloaded",
        )
        return any(marker in lower_msg for marker in transient_markers)
    return False


class BatchQuestionService:
    """Generates up to 40 validated, deduplicated AI MCQs in sequential batches."""

    def __init__(
        self,
        ai_service: AIQuestionService | None = None,
        provider: QuestionProvider | None = None,
        default_batch_size: int = DEFAULT_BATCH_SIZE,
        max_total_questions: int = MAX_BATCH_TOTAL_QUESTIONS,
        max_transient_retries: int = DEFAULT_MAX_TRANSIENT_RETRIES,
        max_topup_attempts: int = DEFAULT_MAX_TOPUP_ATTEMPTS,
        retry_backoff_seconds: float = 1.0,
        retry_sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        if (
            isinstance(default_batch_size, bool)
            or not isinstance(default_batch_size, int)
            or default_batch_size < 1
            or default_batch_size > MAX_CONFIGURABLE_BATCH_SIZE
        ):
            raise ValueError(
                f"default_batch_size must be between 1 and {MAX_CONFIGURABLE_BATCH_SIZE}."
            )
        if (
            isinstance(max_total_questions, bool)
            or not isinstance(max_total_questions, int)
            or max_total_questions < 1
            or max_total_questions > MAX_REQUESTABLE_COUNT
        ):
            raise ValueError(
                f"max_total_questions must be between 1 and {MAX_REQUESTABLE_COUNT}."
            )
        if isinstance(max_transient_retries, bool) or max_transient_retries < 0:
            raise ValueError("max_transient_retries must be a non-negative integer.")
        if isinstance(max_topup_attempts, bool) or max_topup_attempts < 0:
            raise ValueError("max_topup_attempts must be a non-negative integer.")

        self._provider = provider
        self._ai_service = ai_service or AIQuestionService(provider=provider)
        self.default_batch_size = default_batch_size
        self.max_total_questions = max_total_questions
        self.max_transient_retries = max_transient_retries
        self.max_topup_attempts = max_topup_attempts
        self.retry_backoff_seconds = max(0.0, float(retry_backoff_seconds))
        self._retry_sleep_fn = retry_sleep_fn

    def _get_provider(self) -> QuestionProvider:
        if self._provider is not None:
            return self._provider
        return self._ai_service._get_provider()

    def validate_total_count(self, total_questions: int) -> int:
        if isinstance(total_questions, bool) or not isinstance(total_questions, int):
            raise QuestionEngineError("Requested question count must be an integer.", status_code=400)
        if total_questions < 1:
            raise QuestionEngineError("Requested question count must be at least 1.", status_code=400)
        if total_questions > self.max_total_questions:
            raise QuestionEngineError(
                f"AI batch generation supports at most {self.max_total_questions} questions per examination.",
                status_code=400,
            )
        return total_questions

    def validate_batch_size(self, batch_size: int | None) -> int:
        effective = self.default_batch_size if batch_size is None else batch_size
        if isinstance(effective, bool) or not isinstance(effective, int):
            raise QuestionEngineError("Batch size must be an integer.", status_code=400)
        if effective < 1 or effective > MAX_CONFIGURABLE_BATCH_SIZE:
            raise QuestionEngineError(
                f"Batch size must be between 1 and {MAX_CONFIGURABLE_BATCH_SIZE}.",
                status_code=400,
            )
        return effective

    @staticmethod
    def _extract_topic_hints(material: StudyMaterial) -> list[str]:
        """Extract non-sensitive structural heading/title hints from StudyMaterial metadata."""
        hints: list[str] = []
        sc = material.structured_content
        if isinstance(sc, dict) or hasattr(sc, "get"):
            headings = sc.get("headings")
            if isinstance(headings, Sequence) and not isinstance(headings, (str, bytes)):
                for item in headings:
                    if hasattr(item, "get"):
                        txt = str(item.get("text") or "").strip()
                        if txt and txt not in hints:
                            hints.append(txt[:80])
            slides = sc.get("slides")
            if isinstance(slides, Sequence) and not isinstance(slides, (str, bytes)):
                for slide in slides:
                    if hasattr(slide, "get"):
                        title = str(slide.get("title") or "").strip()
                        if title and title not in hints:
                            hints.append(title[:80])
        return hints[:15]

    @staticmethod
    def _suggest_preferred_topics(
        all_hints: Sequence[str],
        topic_counts: Counter[str],
    ) -> list[str]:
        if not all_hints and not topic_counts:
            return []
        covered_lower = {k.casefold(): v for k, v in topic_counts.items()}
        unvisited = [h for h in all_hints if h.casefold() not in covered_lower]
        if unvisited:
            return unvisited[:8]
        # Fall back to least-covered topics seen so far.
        return [topic for topic, _cnt in sorted(topic_counts.items(), key=lambda pair: pair[1])[:6]]

    def _call_provider_with_transient_retry(
        self,
        *,
        count: int,
        source_text: str,
        difficulty: str,
        excluded_prompts: list[str],
        topic_counts: Counter[str],
        preferred_topics: list[str],
        batch_number: int,
        total_batches: int,
        job_store: SQLiteJobStore | None,
        job_id: str | None,
        cancel_checker: Callable[[], bool] | None,
    ) -> list[Question]:
        provider = self._get_provider()
        max_attempts = 1 + self.max_transient_retries
        last_error: QuestionEngineError | None = None

        for attempt in range(1, max_attempts + 1):
            if cancel_checker is not None and cancel_checker():
                raise BatchCancelledError()

            try:
                if isinstance(provider, GeminiQuestionProvider) or hasattr(provider, "get_questions"):
                    try:
                        batch_result = provider.get_questions(
                            count=count,
                            source_text=source_text,
                            difficulty=difficulty,
                            excluded_prompts=excluded_prompts,
                            topic_counts=dict(topic_counts),
                            preferred_topics=preferred_topics,
                            batch_number=batch_number,
                            total_batches=total_batches,
                        )
                    except TypeError:
                        # Fallback for minimal test doubles implementing legacy signature.
                        batch_result = provider.get_questions(
                            count=count,
                            source_text=source_text,
                            difficulty=difficulty,
                        )
                else:
                    raise QuestionEngineError(
                        "Configured AI provider does not support question generation.",
                        status_code=500,
                    )
            except QuestionEngineError as exc:
                last_error = exc
                err_kind = classify_generation_error(exc)
                transient = is_transient_batch_error(exc)
                logger.warning(
                    "Batch %d/%d attempt %d/%d failed (kind=%s, status=%d, transient=%s): %s",
                    batch_number,
                    total_batches,
                    attempt,
                    max_attempts,
                    err_kind,
                    exc.status_code,
                    transient,
                    exc.message,
                )
                if not transient or attempt >= max_attempts:
                    raise

                if job_store is not None and job_id is not None:
                    job_store.record_batch_retry(
                        job_id=job_id,
                        batch_index=batch_number,
                        error_code=exc.status_code,
                        error_message=exc.message,
                    )
                if self.retry_backoff_seconds > 0:
                    self._retry_sleep_fn(self.retry_backoff_seconds * attempt)
                continue

            if not isinstance(batch_result, QuestionBatchResult) or batch_result.is_demo:
                raise QuestionEngineError(
                    "AI question provider returned an unexpected response (demo fallback forbidden).",
                    status_code=502,
                )

            # Validate each batch independently before cross-batch deduplication.
            raw_entries = [
                {
                    "id": q.id,
                    "question": q.question,
                    "options": list(q.options),
                    "correct_answer": q.correct_answer,
                    "explanation": q.explanation,
                    "topic": q.topic,
                    "difficulty": q.difficulty,
                }
                for q in batch_result.questions
            ]
            validated_batch = validate_and_deduplicate_questions(raw_entries)
            if len(validated_batch) < count:
                raise QuestionEngineError(
                    f"Batch {batch_number} returned {len(validated_batch)} valid question(s), expected {count}.",
                    status_code=502,
                )
            return validated_batch[:count]

        assert last_error is not None
        raise last_error

    def _generate_single_batch_unique(
        self,
        *,
        target_count: int,
        source_text: str,
        difficulty: str,
        accumulated: list[Question],
        topic_counts: Counter[str],
        topic_hints: list[str],
        batch_number: int,
        total_batches: int,
        job_store: SQLiteJobStore | None,
        job_id: str | None,
        cancel_checker: Callable[[], bool] | None,
    ) -> list[Question]:
        accepted_for_batch: list[Question] = []
        topup_round = 0

        while len(accepted_for_batch) < target_count:
            needed = target_count - len(accepted_for_batch)
            excluded_prompts = [q.question for q in accumulated] + [
                q.question for q in accepted_for_batch
            ]
            preferred_topics = self._suggest_preferred_topics(topic_hints, topic_counts)

            if topup_round > 0 and job_store is not None and job_id is not None:
                job_store.record_batch_retry(
                    job_id=job_id,
                    batch_index=batch_number,
                    error_code=None,
                    error_message=(
                        f"Cross-batch duplicates removed; running top-up attempt "
                        f"{topup_round}/{self.max_topup_attempts} for {needed} question(s)."
                    ),
                )

            candidates = self._call_provider_with_transient_retry(
                count=needed,
                source_text=source_text,
                difficulty=difficulty,
                excluded_prompts=excluded_prompts,
                topic_counts=topic_counts,
                preferred_topics=preferred_topics,
                batch_number=batch_number,
                total_batches=total_batches,
                job_store=job_store,
                job_id=job_id,
                cancel_checker=cancel_checker,
            )

            existing_snapshot = accumulated + accepted_for_batch
            added_this_round = 0
            for candidate in candidates:
                if is_duplicate_question(candidate, existing_snapshot):
                    continue
                accepted_for_batch.append(candidate)
                existing_snapshot.append(candidate)
                topic_counts[candidate.topic] += 1
                added_this_round += 1
                if len(accepted_for_batch) >= target_count:
                    break

            if len(accepted_for_batch) >= target_count:
                break

            topup_round += 1
            if topup_round > self.max_topup_attempts:
                raise QuestionEngineError(
                    f"Batch {batch_number}/{total_batches} could not collect {target_count} unique "
                    f"non-duplicate questions after {self.max_topup_attempts} top-up attempt(s) "
                    f"(collected {len(accepted_for_batch)}).",
                    status_code=502,
                )

            logger.info(
                "Batch %d/%d retained %d/%d new unique questions; requesting top-up for %d remaining.",
                batch_number,
                total_batches,
                added_this_round,
                needed,
                target_count - len(accepted_for_batch),
            )

        return accepted_for_batch

    def generate_exam_questions(
        self,
        *,
        material: StudyMaterial,
        total_questions: int = DEFAULT_QUESTION_COUNT,
        difficulty: str | None = "mixed",
        batch_size: int | None = None,
        job_store: SQLiteJobStore | None = None,
        job_id: str | None = None,
        cancel_checker: Callable[[], bool] | None = None,
    ) -> QuestionBatchResult:
        """Validate material and generate `total_questions` unique MCQs across sequential batches."""
        validated_total = self.validate_total_count(total_questions)
        effective_batch_size = self.validate_batch_size(batch_size)
        validated_difficulty = self._ai_service.validate_difficulty(difficulty)
        prepared = self._ai_service.prepare_study_material(material)

        total_batches = math.ceil(validated_total / effective_batch_size)
        topic_hints = self._extract_topic_hints(material)
        topic_counts: Counter[str] = Counter()
        accumulated: list[Question] = []

        def _is_cancelled() -> bool:
            if cancel_checker is not None and cancel_checker():
                return True
            if job_store is not None and job_id is not None:
                rec = job_store.get_job(job_id, user_scope=None)
                if rec is not None and (rec.cancel_requested or rec.status == "cancelled"):
                    return True
            return False

        if job_store is not None and job_id is not None:
            job_rec = job_store.get_job(job_id, user_scope=None)
            if job_rec is None:
                raise QuestionEngineError("Examination generation job not found.", status_code=404)
            if job_rec.status == "queued":
                job_store.start_job(job_id)

        logger.info(
            "Starting sequential batch generation (material=%s, file_type=%s, total=%d, batches=%d, batch_size=%d, difficulty=%s)",
            material.material_id,
            material.file_type,
            validated_total,
            total_batches,
            effective_batch_size,
            validated_difficulty,
        )

        assembly_prefix = uuid.uuid4().hex[:8]
        remaining = validated_total

        for batch_index in range(1, total_batches + 1):
            if _is_cancelled():
                if job_store is not None and job_id is not None:
                    cur = job_store.get_job(job_id, user_scope=None)
                    if cur is not None and cur.status in {"queued", "processing"}:
                        job_store.finalize_cancelled(job_id)
                raise BatchCancelledError()

            target_count = min(effective_batch_size, remaining)
            remaining -= target_count

            if job_store is not None and job_id is not None:
                job_store.start_batch(job_id, batch_index)

            try:
                batch_questions = self._generate_single_batch_unique(
                    target_count=target_count,
                    source_text=prepared.text,
                    difficulty=validated_difficulty,
                    accumulated=accumulated,
                    topic_counts=topic_counts,
                    topic_hints=topic_hints,
                    batch_number=batch_index,
                    total_batches=total_batches,
                    job_store=job_store,
                    job_id=job_id,
                    cancel_checker=_is_cancelled,
                )
            except BatchCancelledError:
                if job_store is not None and job_id is not None:
                    cur = job_store.get_job(job_id, user_scope=None)
                    if cur is not None and cur.status in {"queued", "processing"}:
                        job_store.finalize_cancelled(job_id)
                raise
            except QuestionEngineError as exc:
                if job_store is not None and job_id is not None:
                    cur = job_store.get_job(job_id, user_scope=None)
                    if cur is not None and cur.status == "processing":
                        job_store.fail_batch(
                            job_id=job_id,
                            batch_index=batch_index,
                            error_code=exc.status_code,
                            error_message=exc.message,
                        )
                        job_store.fail_job(
                            job_id=job_id,
                            error_code=exc.status_code,
                            error_message=exc.message,
                        )
                raise

            # Assign deterministic per-exam unique IDs while appending sequentially.
            start_num = len(accumulated) + 1
            numbered_batch = [
                Question(
                    id=f"ai-{assembly_prefix}-{idx:02d}",
                    question=q.question,
                    options=list(q.options),
                    correct_answer=q.correct_answer,
                    explanation=q.explanation,
                    topic=q.topic,
                    difficulty=q.difficulty,
                )
                for idx, q in enumerate(batch_questions, start=start_num)
            ]
            accumulated.extend(numbered_batch)

            if job_store is not None and job_id is not None:
                job_store.complete_batch(job_id, batch_index, numbered_batch)

        # Final whole-exam validation invariant check before returning assembled exam.
        final_validated = validate_and_deduplicate_questions(
            [
                {
                    "id": q.id,
                    "question": q.question,
                    "options": list(q.options),
                    "correct_answer": q.correct_answer,
                    "explanation": q.explanation,
                    "topic": q.topic,
                    "difficulty": q.difficulty,
                }
                for q in accumulated
            ]
        )
        if len(final_validated) != validated_total:
            raise QuestionEngineError(
                f"Final assembled exam has {len(final_validated)} unique question(s), expected {validated_total}.",
                status_code=502,
            )

        provider = self._get_provider()
        return QuestionBatchResult(
            success=True,
            mode="ai",
            is_demo=False,
            source="gemini_ai",
            provider=provider.provider_name,
            notice="AI MODE: Questions generated from your supplied study material using Gemini.",
            requested_count=validated_total,
            returned_count=len(final_validated),
            available_count=len(final_validated),
            truncated=False,
            message=f"Generated {len(final_validated)} AI question(s) across {total_batches} batch(es).",
            questions=final_validated,
        )
