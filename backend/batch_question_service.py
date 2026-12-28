"""Sequential AI batch question generation with cross-batch deduplication (Stage 8.2).

Coordinates `AIQuestionService` preparation, `GeminiQuestionProvider` calls in
small sequential batches (default: 5 questions), cross-batch duplicate detection,
bounded transient retries, bounded top-up generation, and optional SQLite job/batch
progress persistence without ever falling back to demo questions.
"""

from collections import Counter
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import logging
import math
import random
import re
import threading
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
MAX_PARALLEL_BATCHES = 4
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


@dataclass(frozen=True)
class BatchGenerationMetrics:
    """Safe aggregate timing and reliability telemetry for a batch generation run."""

    requested_questions: int
    generated_questions: int
    total_duration_s: float
    prepare_material_duration_s: float
    api_calls: int
    api_duration_total_s: float
    api_duration_avg_s: float
    request_durations_s: tuple[float, ...]
    validation_duration_s: float
    deduplication_duration_s: float
    retry_count: int
    topup_count: int
    validation_failures: int
    duplicates_removed: int
    successful_batches: int
    failed_batches: int


class _MetricsAccumulator:
    """Thread-safe per-run metrics collector (never stores keys, prompts, or study text)."""

    def __init__(self, requested_questions: int) -> None:
        self._lock = threading.Lock()
        self.requested_questions = requested_questions
        self.generated_questions = 0
        self.prepare_material_duration_s = 0.0
        self.request_durations_s: list[float] = []
        self.validation_duration_s = 0.0
        self.deduplication_duration_s = 0.0
        self.retry_count = 0
        self.topup_count = 0
        self.validation_failures = 0
        self.duplicates_removed = 0
        self.successful_batches = 0
        self.failed_batches = 0
        self.api_calls = 0

    def snapshot(self, total_duration_s: float) -> BatchGenerationMetrics:
        with self._lock:
            api_total = sum(self.request_durations_s)
            calls = self.api_calls or len(self.request_durations_s)
            avg = (api_total / calls) if calls > 0 else 0.0
            return BatchGenerationMetrics(
                requested_questions=self.requested_questions,
                generated_questions=self.generated_questions,
                total_duration_s=round(total_duration_s, 4),
                prepare_material_duration_s=round(self.prepare_material_duration_s, 4),
                api_calls=calls,
                api_duration_total_s=round(api_total, 4),
                api_duration_avg_s=round(avg, 4),
                request_durations_s=tuple(round(d, 4) for d in self.request_durations_s),
                validation_duration_s=round(self.validation_duration_s, 4),
                deduplication_duration_s=round(self.deduplication_duration_s, 4),
                retry_count=self.retry_count,
                topup_count=self.topup_count,
                validation_failures=self.validation_failures,
                duplicates_removed=self.duplicates_removed,
                successful_batches=self.successful_batches,
                failed_batches=self.failed_batches,
            )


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
    if exc.status_code in (400, 401, 403, 404):
        return False
    if "authentication failed" in lower_msg or "not found" in lower_msg or "not allowed by policy" in lower_msg:
        return False
    if exc.status_code == 429:
        # Never retry daily quota limits or explicit quota-exhausted responses.
        if "daily quota" in lower_msg or "per day" in lower_msg or "limit: 0" in lower_msg:
            return False
        if "per-minute" in lower_msg or "per minute" in lower_msg:
            return True
        if "quota" in lower_msg:
            return False
        return "rate limit" in lower_msg
    if "quota" in lower_msg and "per-minute" not in lower_msg and "per minute" not in lower_msg:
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
        max_parallel_batches: int = 1,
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
        if (
            isinstance(max_parallel_batches, bool)
            or not isinstance(max_parallel_batches, int)
            or max_parallel_batches < 1
            or max_parallel_batches > MAX_PARALLEL_BATCHES
        ):
            raise ValueError(
                f"max_parallel_batches must be between 1 and {MAX_PARALLEL_BATCHES}."
            )

        self._provider = provider
        self._ai_service = ai_service or AIQuestionService(provider=provider)
        self.default_batch_size = default_batch_size
        self.max_total_questions = max_total_questions
        self.max_transient_retries = max_transient_retries
        self.max_topup_attempts = max_topup_attempts
        self.retry_backoff_seconds = max(0.0, float(retry_backoff_seconds))
        self._retry_sleep_fn = retry_sleep_fn
        self.max_parallel_batches = max_parallel_batches
        self._metrics_local = threading.local()
        self.last_run_metrics: BatchGenerationMetrics | None = None

    def get_last_run_metrics(self) -> BatchGenerationMetrics | None:
        """Return safe aggregate performance metrics for the last run on this thread."""
        return getattr(self._metrics_local, "last_run", self.last_run_metrics)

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

    def _compute_retry_delay_seconds(self, attempt: int, exc: QuestionEngineError) -> float:
        """Compute bounded exponential backoff with jitter when retries are enabled."""
        if self.retry_backoff_seconds <= 0:
            return 0.0
        base = max(self.retry_backoff_seconds, 2.0) if exc.status_code == 429 else self.retry_backoff_seconds
        capped = min(12.0, base * (2 ** (attempt - 1)))
        return round(capped * random.uniform(0.75, 1.25), 3)

    @staticmethod
    def _shard_hints_for_wave(
        all_hints: Sequence[str],
        wave_pos: int,
        wave_size: int,
    ) -> list[str]:
        if not all_hints or wave_size <= 1:
            return []
        sharded = [h for idx, h in enumerate(all_hints) if idx % wave_size == wave_pos]
        return sharded[:6]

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
        metrics: _MetricsAccumulator | None = None,
    ) -> list[Question]:
        provider = self._get_provider()
        max_attempts = 1 + self.max_transient_retries
        last_error: QuestionEngineError | None = None

        for attempt in range(1, max_attempts + 1):
            if cancel_checker is not None and cancel_checker():
                raise BatchCancelledError()

            call_started = time.perf_counter()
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
                self._record_provider_call_metrics(
                    provider=provider,
                    fallback_elapsed_s=time.perf_counter() - call_started,
                    metrics=metrics,
                )
                last_error = exc
                err_kind = classify_generation_error(exc)
                transient = is_transient_batch_error(exc)
                if metrics is not None and err_kind == "validation":
                    with metrics._lock:
                        metrics.validation_failures += 1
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

                if metrics is not None:
                    with metrics._lock:
                        metrics.retry_count += 1
                if job_store is not None and job_id is not None:
                    job_store.record_batch_retry(
                        job_id=job_id,
                        batch_index=batch_number,
                        error_code=exc.status_code,
                        error_message=exc.message,
                    )
                delay_s = self._compute_retry_delay_seconds(attempt, exc)
                if delay_s > 0:
                    self._retry_sleep_fn(delay_s)
                continue

            self._record_provider_call_metrics(
                provider=provider,
                fallback_elapsed_s=time.perf_counter() - call_started,
                metrics=metrics,
            )

            if not isinstance(batch_result, QuestionBatchResult) or batch_result.is_demo:
                raise QuestionEngineError(
                    "AI question provider returned an unexpected response (demo fallback forbidden).",
                    status_code=502,
                )

            # Validate each batch independently before cross-batch deduplication.
            val_started = time.perf_counter()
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
            if metrics is not None:
                with metrics._lock:
                    metrics.validation_duration_s += time.perf_counter() - val_started
            if len(validated_batch) < count:
                if metrics is not None:
                    with metrics._lock:
                        metrics.validation_failures += 1
                raise QuestionEngineError(
                    f"Batch {batch_number} returned {len(validated_batch)} valid question(s), expected {count}.",
                    status_code=502,
                )
            return validated_batch[:count]

        assert last_error is not None
        raise last_error

    @staticmethod
    def _record_provider_call_metrics(
        *,
        provider: QuestionProvider,
        fallback_elapsed_s: float,
        metrics: _MetricsAccumulator | None,
    ) -> None:
        if metrics is None:
            return
        telemetry = (
            provider.get_last_call_telemetry()
            if hasattr(provider, "get_last_call_telemetry")
            else None
        )
        with metrics._lock:
            if telemetry is not None:
                metrics.api_calls += telemetry.api_calls
                metrics.request_durations_s.extend(telemetry.request_durations_s)
                metrics.validation_duration_s += telemetry.validation_duration_s
                metrics.validation_failures += telemetry.validation_failures
            else:
                metrics.api_calls += 1
                metrics.request_durations_s.append(fallback_elapsed_s)

    def _accept_or_topup_batch_unique(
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
        metrics: _MetricsAccumulator | None = None,
        initial_candidates: list[Question] | None = None,
    ) -> list[Question]:
        accepted_for_batch: list[Question] = []
        topup_round = 0
        candidates = initial_candidates

        while len(accepted_for_batch) < target_count:
            needed = target_count - len(accepted_for_batch)
            if candidates is None:
                excluded_prompts = [q.question for q in accumulated] + [
                    q.question for q in accepted_for_batch
                ]
                preferred_topics = self._suggest_preferred_topics(topic_hints, topic_counts)

                if topup_round > 0:
                    if metrics is not None:
                        with metrics._lock:
                            metrics.topup_count += 1
                    if job_store is not None and job_id is not None:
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
                    metrics=metrics,
                )

            existing_snapshot = accumulated + accepted_for_batch
            added_this_round = 0
            dedup_started = time.perf_counter()
            for candidate in candidates:
                if is_duplicate_question(candidate, existing_snapshot):
                    if metrics is not None:
                        with metrics._lock:
                            metrics.duplicates_removed += 1
                    continue
                accepted_for_batch.append(candidate)
                existing_snapshot.append(candidate)
                topic_counts[candidate.topic] += 1
                added_this_round += 1
                if len(accepted_for_batch) >= target_count:
                    break
            if metrics is not None:
                with metrics._lock:
                    metrics.deduplication_duration_s += time.perf_counter() - dedup_started

            candidates = None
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

        run_started = time.perf_counter()
        metrics = _MetricsAccumulator(requested_questions=validated_total)

        try:
            prep_started = time.perf_counter()
            prepared = self._ai_service.prepare_study_material(material)
            metrics.prepare_material_duration_s = time.perf_counter() - prep_started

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
                "Starting batch generation (material=%s, file_type=%s, total=%d, batches=%d, batch_size=%d, difficulty=%s)",
                material.material_id,
                material.file_type,
                validated_total,
                total_batches,
                effective_batch_size,
                validated_difficulty,
            )

            batch_specs: list[tuple[int, int]] = []
            remaining = validated_total
            for batch_index in range(1, total_batches + 1):
                target_count = min(effective_batch_size, remaining)
                remaining -= target_count
                batch_specs.append((batch_index, target_count))

            effective_parallel = min(self.max_parallel_batches, total_batches)
            logger.info(
                "Starting batch generation (material=%s, file_type=%s, total=%d, batches=%d, batch_size=%d, parallel=%d, difficulty=%s)",
                material.material_id,
                material.file_type,
                validated_total,
                total_batches,
                effective_batch_size,
                effective_parallel,
                validated_difficulty,
            )

            assembly_prefix = uuid.uuid4().hex[:8]

            def _abort_cancelled() -> None:
                if job_store is not None and job_id is not None:
                    cur = job_store.get_job(job_id, user_scope=None)
                    if cur is not None and cur.status in {"queued", "processing"}:
                        job_store.finalize_cancelled(job_id)

            def _fail_batch_and_job(failed_batch_idx: int, exc: QuestionEngineError) -> None:
                metrics.failed_batches += 1
                if job_store is not None and job_id is not None:
                    cur = job_store.get_job(job_id, user_scope=None)
                    if cur is not None and cur.status == "processing":
                        job_store.fail_batch(
                            job_id=job_id,
                            batch_index=failed_batch_idx,
                            error_code=exc.status_code,
                            error_message=exc.message,
                        )
                        job_store.fail_job(
                            job_id=job_id,
                            error_code=exc.status_code,
                            error_message=exc.message,
                        )

            for wave_start in range(0, len(batch_specs), effective_parallel):
                if _is_cancelled():
                    _abort_cancelled()
                    raise BatchCancelledError()

                wave = batch_specs[wave_start : wave_start + effective_parallel]
                for batch_index, _ in wave:
                    if job_store is not None and job_id is not None:
                        job_store.start_batch(job_id, batch_index)

                wave_candidates: dict[int, list[Question]] = {}
                if len(wave) == 1:
                    batch_index, target_count = wave[0]
                    try:
                        batch_questions = self._accept_or_topup_batch_unique(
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
                            metrics=metrics,
                        )
                    except BatchCancelledError:
                        _abort_cancelled()
                        raise
                    except QuestionEngineError as exc:
                        _fail_batch_and_job(batch_index, exc)
                        raise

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
                    metrics.successful_batches += 1
                    if job_store is not None and job_id is not None:
                        job_store.complete_batch(job_id, batch_index, numbered_batch)
                    continue

                excluded_snapshot = [q.question for q in accumulated]
                topic_counts_snapshot = Counter(topic_counts)
                base_preferred = self._suggest_preferred_topics(topic_hints, topic_counts_snapshot)

                def _fetch_wave_item(pos: int, batch_index: int, target_count: int) -> list[Question]:
                    sharded = self._shard_hints_for_wave(topic_hints, pos, len(wave))
                    preferred = sharded or base_preferred
                    return self._call_provider_with_transient_retry(
                        count=target_count,
                        source_text=prepared.text,
                        difficulty=validated_difficulty,
                        excluded_prompts=list(excluded_snapshot),
                        topic_counts=Counter(topic_counts_snapshot),
                        preferred_topics=preferred,
                        batch_number=batch_index,
                        total_batches=total_batches,
                        job_store=None,
                        job_id=None,
                        cancel_checker=_is_cancelled,
                        metrics=metrics,
                    )

                with ThreadPoolExecutor(
                    max_workers=len(wave),
                    thread_name_prefix="examforge-wave",
                ) as wave_pool:
                    futures = {
                        batch_index: (
                            target_count,
                            wave_pool.submit(_fetch_wave_item, pos, batch_index, target_count),
                        )
                        for pos, (batch_index, target_count) in enumerate(wave)
                    }
                    first_error: tuple[int, Exception] | None = None
                    for batch_index, _ in wave:
                        _target_count, fut = futures[batch_index]
                        try:
                            wave_candidates[batch_index] = fut.result()
                        except Exception as exc:
                            if first_error is None:
                                first_error = (batch_index, exc)

                if first_error is not None:
                    err_batch_idx, err_exc = first_error
                    if isinstance(err_exc, BatchCancelledError) or _is_cancelled():
                        _abort_cancelled()
                        raise BatchCancelledError()
                    if isinstance(err_exc, QuestionEngineError):
                        _fail_batch_and_job(err_batch_idx, err_exc)
                        raise err_exc
                    raise err_exc

                for batch_index, target_count in wave:
                    if _is_cancelled():
                        _abort_cancelled()
                        raise BatchCancelledError()
                    try:
                        batch_questions = self._accept_or_topup_batch_unique(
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
                            metrics=metrics,
                            initial_candidates=wave_candidates.get(batch_index),
                        )
                    except BatchCancelledError:
                        _abort_cancelled()
                        raise
                    except QuestionEngineError as exc:
                        _fail_batch_and_job(batch_index, exc)
                        raise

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
                    metrics.successful_batches += 1
                    if job_store is not None and job_id is not None:
                        job_store.complete_batch(job_id, batch_index, numbered_batch)

            # Final whole-exam validation invariant check before returning assembled exam.
            final_val_started = time.perf_counter()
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
            metrics.validation_duration_s += time.perf_counter() - final_val_started
            if len(final_validated) != validated_total:
                raise QuestionEngineError(
                    f"Final assembled exam has {len(final_validated)} unique question(s), expected {validated_total}.",
                    status_code=502,
                )

            metrics.generated_questions = len(final_validated)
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
        finally:
            snapshot = metrics.snapshot(time.perf_counter() - run_started)
            self._metrics_local.last_run = snapshot
            self.last_run_metrics = snapshot
            logger.info(
                "Batch performance summary (total=%.2fs, prep=%.3fs, api_calls=%d, avg_api=%.2fs, "
                "val=%.3fs, dedup=%.3fs, retries=%d, topups=%d, val_fail=%d, dups=%d, ok_batches=%d, fail_batches=%d)",
                snapshot.total_duration_s,
                snapshot.prepare_material_duration_s,
                snapshot.api_calls,
                snapshot.api_duration_avg_s,
                snapshot.validation_duration_s,
                snapshot.deduplication_duration_s,
                snapshot.retry_count,
                snapshot.topup_count,
                snapshot.validation_failures,
                snapshot.duplicates_removed,
                snapshot.successful_batches,
                snapshot.failed_batches,
            )
