"""Background job orchestration for batched AI examination generation (Stage 8.3).

Coordinates:
- Pre-queue upload, duration, difficulty, count, and StudyMaterial validation
- Idempotent `request_id` deduplication and active per-upload job conflict guards
- Bounded `ThreadPoolExecutor` background execution via `BatchQuestionService`
- Race-safe cooperative cancellation vs. atomic `ExamSession` finalization
- Startup reconciliation of interrupted jobs and graceful worker shutdown
"""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import logging
from threading import Lock
from typing import Any

from backend.ai_question_service import AIQuestionService
from backend.batch_question_service import BatchCancelledError, BatchQuestionService
from backend.database import DEFAULT_USER_SCOPE, DatabaseError
from backend.document_models import StudyMaterial
from backend.exam_store import SQLiteExamSessionStore
from backend.grading_engine import ExamGradingError, ExamService
from backend.job_store import (
    ACTIVE_JOB_STATUSES,
    ExamJobRecord,
    JobStoreError,
    SQLiteJobStore,
    TERMINAL_JOB_STATUSES,
)
from backend.question_engine import QuestionEngineError
from backend.upload_store import InMemoryUploadStore

logger = logging.getLogger("examforge.job_manager")

DEFAULT_MAX_WORKERS = 2
OPTIMIZED_AI_JOB_BATCH_SIZE = 10
OPTIMIZED_AI_PARALLEL_BATCHES = 2


class ExamJobManager:
    """Manages asynchronous AI exam generation jobs backed by SQLite and a bounded thread pool."""

    def __init__(
        self,
        job_store: SQLiteJobStore,
        exam_service: ExamService,
        ai_question_service: AIQuestionService,
        upload_store: InMemoryUploadStore,
        batch_question_service: BatchQuestionService | None = None,
        max_workers: int = DEFAULT_MAX_WORKERS,
    ) -> None:
        if isinstance(max_workers, bool) or not isinstance(max_workers, int) or max_workers < 1:
            raise ValueError("max_workers must be a positive integer.")

        self._job_store = job_store
        self._exam_service = exam_service
        self._ai_service = ai_question_service
        self._upload_store = upload_store
        self._batch_service = batch_question_service or BatchQuestionService(
            ai_service=self._ai_service,
            default_batch_size=OPTIMIZED_AI_JOB_BATCH_SIZE,
            max_parallel_batches=OPTIMIZED_AI_PARALLEL_BATCHES,
        )
        self._executor = ThreadPoolExecutor(
            max_workers=max_workers,
            thread_name_prefix="examforge-job",
        )
        self._submit_lock = Lock()
        self._job_locks_guard = Lock()
        self._job_locks: dict[str, Lock] = {}
        self._shutting_down = False

    def _get_job_lock(self, job_id: str) -> Lock:
        with self._job_locks_guard:
            lock = self._job_locks.get(job_id)
            if lock is None:
                lock = Lock()
                self._job_locks[job_id] = lock
            return lock

    def _release_job_lock_entry(self, job_id: str) -> None:
        with self._job_locks_guard:
            lock = self._job_locks.get(job_id)
            if lock is not None and not lock.locked():
                self._job_locks.pop(job_id, None)

    def reconcile_on_startup(self) -> dict[str, int]:
        """Mark interrupted jobs from any previous server process as failed and prune old jobs."""
        reconcile_summary = self._job_store.reconcile_interrupted_jobs()
        cleanup_summary = self._job_store.cleanup_terminal_and_expired_jobs()
        return {**reconcile_summary, **cleanup_summary}

    def shutdown(self, wait: bool = False) -> None:
        """Stop accepting new background jobs and shut down worker threads."""
        with self._submit_lock:
            self._shutting_down = True
        self._executor.shutdown(wait=wait, cancel_futures=True)

    def submit_ai_exam_job(
        self,
        *,
        upload_id: str | None,
        question_count: int,
        duration_minutes: int = 10,
        difficulty: str | None = "mixed",
        batch_size: int | None = None,
        request_id: str | None = None,
        user_scope: str = DEFAULT_USER_SCOPE,
    ) -> dict[str, Any]:
        """Validate request & material synchronously, persist queued job, and schedule worker."""
        validated_duration = self._exam_service.validate_duration_minutes(duration_minutes)
        validated_count = self._batch_service.validate_total_count(question_count)
        validated_difficulty = self._ai_service.validate_difficulty(difficulty)
        effective_batch_size_arg = (
            batch_size
            if batch_size is not None
            else OPTIMIZED_AI_JOB_BATCH_SIZE
        )
        validated_batch_size = self._batch_service.validate_batch_size(effective_batch_size_arg)
        normalized_request_id = self._exam_service._validate_request_id(request_id)

        if not isinstance(upload_id, str) or not upload_id.strip():
            raise ExamGradingError(
                "An upload_id is required to start an AI examination job.",
                status_code=400,
            )
        normalized_upload_id = upload_id.strip()

        # Idempotent retry fast-path before checking volatile upload expiration.
        if normalized_request_id is not None:
            existing_job = self._job_store.get_job_by_request_id(
                request_id=normalized_request_id,
                user_scope=user_scope,
            )
            if existing_job is not None:
                return existing_job.to_public_dict(duplicate_request=True)

        # Clean up any expired non-terminal jobs before checking active-upload conflicts.
        self._job_store.cleanup_terminal_and_expired_jobs()

        upload_record = self._upload_store.get_upload(
            normalized_upload_id,
            user_scope=user_scope,
        )
        study_material = getattr(upload_record, "study_material", None)
        if not isinstance(study_material, StudyMaterial):
            raise ExamGradingError(
                "Uploaded study material metadata is invalid or unavailable.",
                status_code=400,
            )

        # Enforce 50-30,000 char & >=8 word validation synchronously so invalid docs fail fast (HTTP 400).
        self._ai_service.prepare_study_material(study_material)

        with self._submit_lock:
            if self._shutting_down:
                raise JobStoreError(
                    "Server is shutting down and cannot accept new generation jobs.",
                    status_code=503,
                )

            job, duplicate_request = self._job_store.create_job(
                upload_id=normalized_upload_id,
                total_questions=validated_count,
                duration_minutes=validated_duration,
                difficulty=validated_difficulty,
                batch_size=validated_batch_size,
                user_scope=user_scope,
                request_id=normalized_request_id,
            )
            if duplicate_request:
                return job.to_public_dict(duplicate_request=True)

            try:
                self._executor.submit(self._run_job, job.job_id, study_material)
            except RuntimeError as exc:
                self._job_store.fail_job(
                    job.job_id,
                    error_code=503,
                    error_message="Background worker is unavailable. Please try again.",
                )
                raise JobStoreError(
                    "Background worker is unavailable. Please try again.",
                    status_code=503,
                ) from exc

            return job.to_public_dict(duplicate_request=False)

    def _run_job(self, job_id: str, study_material: StudyMaterial) -> None:
        """Worker entrypoint: generate batches sequentially and finalize exam atomically."""
        job_lock = self._get_job_lock(job_id)
        try:
            job = self._job_store.get_job(job_id, user_scope=None)
            if job is None:
                return
            if job.status == "cancelled" or job.cancel_requested:
                if job.status in ACTIVE_JOB_STATUSES:
                    self._job_store.finalize_cancelled(job_id)
                return
            if job.status in TERMINAL_JOB_STATUSES:
                return
            if self._shutting_down:
                self._job_store.fail_job(
                    job_id,
                    error_code=503,
                    error_message="Generation was interrupted because the server is shutting down.",
                )
                return

            batch_result = self._batch_service.generate_exam_questions(
                material=study_material,
                total_questions=job.total_questions,
                difficulty=job.difficulty,
                batch_size=job.batch_size,
                job_store=self._job_store,
                job_id=job_id,
            )

            # Serialize final cancel check + exam persistence + complete_job per job_id
            # so a concurrent POST /cancel cannot race with final exam creation.
            with job_lock:
                latest_job = self._job_store.get_job(job_id, user_scope=None)
                if latest_job is None:
                    return
                if latest_job.status == "cancelled" or latest_job.cancel_requested:
                    if latest_job.status in ACTIVE_JOB_STATUSES:
                        self._job_store.finalize_cancelled(job_id)
                    return
                if latest_job.status != "processing":
                    return

                session, _ = self._exam_service.build_exam_session(
                    batch=batch_result,
                    duration_minutes=latest_job.duration_minutes,
                    user_scope=latest_job.user_scope,
                    upload_id=latest_job.upload_id,
                )
                exam_store = self._exam_service.store
                if (
                    isinstance(exam_store, SQLiteExamSessionStore)
                    and getattr(exam_store, "_db", None) is self._job_store._db
                ):
                    with self._job_store._db.transaction() as conn:
                        fresh_row = self._job_store._fetch_job_row(conn, job_id)
                        if bool(fresh_row["cancel_requested"]) or fresh_row["status"] == "cancelled":
                            raise BatchCancelledError("Examination generation was cancelled.")
                        exam_store.save_session_with_connection(conn, session)
                        self._job_store.complete_job_with_connection(
                            conn=conn,
                            job_id=job_id,
                            exam_id=session.exam_id,
                        )
                else:
                    exam_store.save_session(session)
                    self._job_store.complete_job(job_id, session.exam_id)

        except BatchCancelledError:
            with job_lock:
                current = self._job_store.get_job(job_id, user_scope=None)
                if current is not None and current.status in ACTIVE_JOB_STATUSES:
                    self._job_store.finalize_cancelled(job_id)
        except (QuestionEngineError, ExamGradingError, JobStoreError, DatabaseError) as exc:
            status_code = getattr(exc, "status_code", 500)
            message = getattr(exc, "message", None) or "Examination generation failed."
            with job_lock:
                current = self._job_store.get_job(job_id, user_scope=None)
                if current is not None and current.status in ACTIVE_JOB_STATUSES:
                    if current.cancel_requested:
                        self._job_store.finalize_cancelled(job_id)
                    else:
                        self._job_store.fail_job(
                            job_id,
                            error_code=status_code,
                            error_message=message,
                        )
        except Exception as exc:
            logger.error(
                "Unexpected failure in background job %s (%s).",
                job_id,
                type(exc).__name__,
            )
            with job_lock:
                current = self._job_store.get_job(job_id, user_scope=None)
                if current is not None and current.status in ACTIVE_JOB_STATUSES:
                    if current.cancel_requested:
                        self._job_store.finalize_cancelled(job_id)
                    else:
                        self._job_store.fail_job(
                            job_id,
                            error_code=500,
                            error_message="Unexpected server error while generating examination.",
                        )
        finally:
            self._release_job_lock_entry(job_id)

    def get_job_status(
        self,
        job_id: str,
        user_scope: str = DEFAULT_USER_SCOPE,
    ) -> dict[str, Any]:
        """Return client-safe job progress and batch status metadata."""
        if not isinstance(job_id, str) or not job_id.strip():
            raise JobStoreError("A valid job_id is required.", status_code=400)
        normalized_job_id = job_id.strip()

        job = self._job_store.get_job(normalized_job_id, user_scope=user_scope)
        if job is None:
            raise JobStoreError("Examination generation job not found.", status_code=404)

        if job.status in ACTIVE_JOB_STATUSES:
            try:
                expires_at = datetime.fromisoformat(job.expires_at)
                if expires_at <= datetime.now(timezone.utc):
                    self._job_store.cleanup_terminal_and_expired_jobs()
                    refreshed = self._job_store.get_job(normalized_job_id, user_scope=user_scope)
                    if refreshed is None:
                        raise JobStoreError(
                            "Examination generation job expired and is no longer available.",
                            status_code=410,
                        )
                    job = refreshed
            except ValueError:
                pass

        batches = self._job_store.get_job_batches(normalized_job_id)
        payload = job.to_public_dict()
        payload["batches"] = [batch.to_public_dict() for batch in batches]
        return payload

    def cancel_job(
        self,
        job_id: str,
        user_scope: str = DEFAULT_USER_SCOPE,
    ) -> dict[str, Any]:
        """Cancel a queued job or flag a processing job for safe cancellation before finalization."""
        if not isinstance(job_id, str) or not job_id.strip():
            raise JobStoreError("A valid job_id is required.", status_code=400)
        normalized_job_id = job_id.strip()

        with self._get_job_lock(normalized_job_id):
            cancelled_job = self._job_store.request_cancel(
                normalized_job_id,
                user_scope=user_scope,
            )
        batches = self._job_store.get_job_batches(normalized_job_id)
        payload = cancelled_job.to_public_dict()
        payload["batches"] = [batch.to_public_dict() for batch in batches]
        return payload
