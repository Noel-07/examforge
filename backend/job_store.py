"""SQLite job and batch persistence for background AI exam generation (Stage 8.1).

Provides `SQLiteJobStore`, `ExamJobRecord`, `ExamJobBatchRecord`, and `JobStoreError`
to manage queued, processing, completed, failed, and cancelled exam generation jobs
alongside sequential batch records without storing raw study documents or exposing
answer keys.
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import logging
import math
import sqlite3
import uuid
from typing import Any

from backend.database import DEFAULT_USER_SCOPE, DatabaseError, DatabaseManager
from backend.question_engine import Question, validate_question

logger = logging.getLogger("examforge.job_store")

DEFAULT_BATCH_SIZE = 5
DEFAULT_JOB_TTL_SECONDS = 60 * 60  # 1 hour
DEFAULT_TERMINAL_RETENTION_HOURS = 24

ALLOWED_JOB_STATUSES = frozenset({"queued", "processing", "completed", "failed", "cancelled"})
ACTIVE_JOB_STATUSES = frozenset({"queued", "processing"})
TERMINAL_JOB_STATUSES = frozenset({"completed", "failed", "cancelled"})

ALLOWED_JOB_TRANSITIONS: dict[str, frozenset[str]] = {
    "queued": frozenset({"processing", "cancelled", "failed"}),
    "processing": frozenset({"completed", "failed", "cancelled"}),
    "completed": frozenset(),
    "failed": frozenset(),
    "cancelled": frozenset(),
}

ALLOWED_BATCH_STATUSES = frozenset({"pending", "processing", "completed", "failed", "cancelled"})
TERMINAL_BATCH_STATUSES = frozenset({"completed", "failed", "cancelled"})

ALLOWED_BATCH_TRANSITIONS: dict[str, frozenset[str]] = {
    "pending": frozenset({"processing", "cancelled", "failed"}),
    "processing": frozenset({"completed", "failed", "cancelled"}),
    "completed": frozenset(),
    "failed": frozenset(),
    "cancelled": frozenset(),
}


class JobStoreError(Exception):
    """Error raised for invalid job/batch state transitions, conflicts, or lookups."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


@dataclass(frozen=True)
class ExamJobBatchRecord:
    """Public-safe metadata view of one batch inside an AI exam generation job."""

    id: int
    job_id: str
    batch_index: int
    target_count: int
    generated_count: int
    attempt_count: int
    status: str
    error_code: int | None
    error_message: str | None
    started_at: str | None
    completed_at: str | None
    has_questions_payload: bool

    def to_public_dict(self) -> dict[str, Any]:
        """Serialize batch metadata without exposing question/answer JSON payloads."""
        return {
            "batch_index": self.batch_index,
            "target_count": self.target_count,
            "generated_count": self.generated_count,
            "attempt_count": self.attempt_count,
            "status": self.status,
            "error_code": self.error_code,
            "error_message": self.error_message,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
        }


@dataclass(frozen=True)
class ExamJobRecord:
    """Authoritative status record for a background AI exam generation job."""

    job_id: str
    user_scope: str
    request_id: str | None
    upload_id: str
    difficulty: str
    duration_minutes: int
    batch_size: int
    status: str
    cancel_requested: bool
    total_questions: int
    generated_questions: int
    total_batches: int
    completed_batches: int
    failed_batches: int
    exam_id: str | None
    error_code: int | None
    error_message: str | None
    created_at: str
    updated_at: str
    started_at: str | None
    completed_at: str | None
    expires_at: str

    @property
    def progress_percent(self) -> int:
        if self.status == "completed":
            return 100
        if self.total_questions <= 0:
            return 0
        pct = int((self.generated_questions / self.total_questions) * 100)
        return max(0, min(100, pct))

    def to_public_dict(self, duplicate_request: bool = False) -> dict[str, Any]:
        """Serialize client-safe job progress without exposing answer keys or source text."""
        return {
            "success": True,
            "job_id": self.job_id,
            "user_scope": self.user_scope,
            "request_id": self.request_id,
            "status": self.status,
            "cancel_requested": self.cancel_requested,
            "total_questions": self.total_questions,
            "generated_questions": self.generated_questions,
            "batch_size": self.batch_size,
            "total_batches": self.total_batches,
            "completed_batches": self.completed_batches,
            "failed_batches": self.failed_batches,
            "progress_percent": self.progress_percent,
            "exam_id": self.exam_id,
            "error_code": self.error_code,
            "error_message": self.error_message,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "expires_at": self.expires_at,
            "duplicate_request": duplicate_request,
        }


def _row_to_job(row: sqlite3.Row) -> ExamJobRecord:
    return ExamJobRecord(
        job_id=row["id"],
        user_scope=row["user_scope"],
        request_id=row["request_id"],
        upload_id=row["upload_id"],
        difficulty=row["difficulty"],
        duration_minutes=int(row["duration_minutes"]),
        batch_size=int(row["batch_size"]),
        status=row["status"],
        cancel_requested=bool(row["cancel_requested"]),
        total_questions=int(row["total_questions"]),
        generated_questions=int(row["generated_questions"]),
        total_batches=int(row["total_batches"]),
        completed_batches=int(row["completed_batches"]),
        failed_batches=int(row["failed_batches"]),
        exam_id=row["exam_id"],
        error_code=int(row["error_code"]) if row["error_code"] is not None else None,
        error_message=row["error_message"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        started_at=row["started_at"],
        completed_at=row["completed_at"],
        expires_at=row["expires_at"],
    )


def _row_to_batch(row: sqlite3.Row) -> ExamJobBatchRecord:
    keys = row.keys()
    if "has_questions_payload" in keys:
        has_payload = bool(row["has_questions_payload"])
    else:
        has_payload = row["questions_json"] is not None
    return ExamJobBatchRecord(
        id=int(row["id"]),
        job_id=row["job_id"],
        batch_index=int(row["batch_index"]),
        target_count=int(row["target_count"]),
        generated_count=int(row["generated_count"]),
        attempt_count=int(row["attempt_count"]),
        status=row["status"],
        error_code=int(row["error_code"]) if row["error_code"] is not None else None,
        error_message=row["error_message"],
        started_at=row["started_at"],
        completed_at=row["completed_at"],
        has_questions_payload=has_payload,
    )


def _serialize_questions_for_storage(questions: Sequence[Question]) -> str:
    payload = [
        {
            "id": q.id,
            "question": q.question,
            "options": list(q.options),
            "correct_answer": q.correct_answer,
            "explanation": q.explanation,
            "topic": q.topic,
            "difficulty": q.difficulty,
        }
        for q in questions
    ]
    return json.dumps(payload, ensure_ascii=False)


class SQLiteJobStore:
    """Thread-safe SQLite store managing exam generation jobs and batches."""

    def __init__(
        self,
        db_manager: DatabaseManager,
        job_ttl_seconds: int = DEFAULT_JOB_TTL_SECONDS,
    ) -> None:
        if isinstance(job_ttl_seconds, bool) or not isinstance(job_ttl_seconds, int) or job_ttl_seconds < 1:
            raise ValueError("job_ttl_seconds must be a positive integer.")
        self._db = db_manager
        self._job_ttl_seconds = job_ttl_seconds

    @staticmethod
    def _validate_positive_int(value: int, field_name: str) -> int:
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise JobStoreError(f"{field_name} must be a positive integer.", status_code=400)
        return value

    @staticmethod
    def _assert_job_transition(current_status: str, target_status: str) -> None:
        allowed_targets = ALLOWED_JOB_TRANSITIONS.get(current_status, frozenset())
        if target_status not in allowed_targets:
            raise JobStoreError(
                f"Invalid job status transition from '{current_status}' to '{target_status}'.",
                status_code=409,
            )

    @staticmethod
    def _assert_batch_transition(current_status: str, target_status: str) -> None:
        allowed_targets = ALLOWED_BATCH_TRANSITIONS.get(current_status, frozenset())
        if target_status not in allowed_targets:
            raise JobStoreError(
                f"Invalid batch status transition from '{current_status}' to '{target_status}'.",
                status_code=409,
            )

    @staticmethod
    def _fetch_job_row(conn: sqlite3.Connection, job_id: str) -> sqlite3.Row:
        row = conn.execute(
            "SELECT * FROM exam_generation_jobs WHERE id = ?;",
            (job_id,),
        ).fetchone()
        if row is None:
            raise JobStoreError("Examination generation job not found.", status_code=404)
        return row

    @staticmethod
    def _fetch_batch_row(
        conn: sqlite3.Connection,
        job_id: str,
        batch_index: int,
    ) -> sqlite3.Row:
        row = conn.execute(
            "SELECT * FROM exam_generation_batches WHERE job_id = ? AND batch_index = ?;",
            (job_id, batch_index),
        ).fetchone()
        if row is None:
            raise JobStoreError(
                f"Batch {batch_index} for job '{job_id}' was not found.",
                status_code=404,
            )
        return row

    def create_job(
        self,
        *,
        upload_id: str,
        total_questions: int,
        duration_minutes: int,
        difficulty: str = "mixed",
        batch_size: int = DEFAULT_BATCH_SIZE,
        user_scope: str = DEFAULT_USER_SCOPE,
        request_id: str | None = None,
        job_id: str | None = None,
        now: datetime | None = None,
    ) -> tuple[ExamJobRecord, bool]:
        """Atomically create a queued job and all pending batch rows.

        Returns `(record, duplicate_request)` where `duplicate_request` is True
        if an existing job matched `(user_scope, request_id)`.
        """
        if not isinstance(upload_id, str) or not upload_id.strip():
            raise JobStoreError("A valid upload_id is required.", status_code=400)
        if not isinstance(difficulty, str) or not difficulty.strip():
            raise JobStoreError("A valid difficulty is required.", status_code=400)

        self._validate_positive_int(total_questions, "total_questions")
        self._validate_positive_int(duration_minutes, "duration_minutes")
        self._validate_positive_int(batch_size, "batch_size")

        normalized_upload_id = upload_id.strip()
        normalized_difficulty = difficulty.strip().lower()
        normalized_request_id = request_id.strip() if isinstance(request_id, str) and request_id.strip() else None
        effective_job_id = (
            job_id.strip() if isinstance(job_id, str) and job_id.strip() else f"job-{uuid.uuid4().hex[:12]}"
        )

        current_time = now or datetime.now(timezone.utc)
        created_iso = current_time.isoformat()
        expires_iso = (current_time + timedelta(seconds=self._job_ttl_seconds)).isoformat()
        total_batches = math.ceil(total_questions / batch_size)

        try:
            with self._db.transaction() as conn:
                if normalized_request_id is not None:
                    dup_row = conn.execute(
                        """
                        SELECT * FROM exam_generation_jobs
                        WHERE user_scope = ? AND request_id = ?;
                        """,
                        (user_scope, normalized_request_id),
                    ).fetchone()
                    if dup_row is not None:
                        return _row_to_job(dup_row), True

                existing_id_row = conn.execute(
                    "SELECT id FROM exam_generation_jobs WHERE id = ?;",
                    (effective_job_id,),
                ).fetchone()
                if existing_id_row is not None:
                    raise JobStoreError(
                        f"Duplicate job ID '{effective_job_id}'.",
                        status_code=409,
                    )

                active_upload_row = conn.execute(
                    """
                    SELECT id FROM exam_generation_jobs
                    WHERE user_scope = ?
                      AND upload_id = ?
                      AND status IN ('queued', 'processing');
                    """,
                    (user_scope, normalized_upload_id),
                ).fetchone()
                if active_upload_row is not None:
                    raise JobStoreError(
                        "An AI examination is already being generated for this upload. Please wait.",
                        status_code=409,
                    )

                conn.execute(
                    """
                    INSERT INTO exam_generation_jobs (
                        id, user_scope, request_id, upload_id, difficulty,
                        duration_minutes, batch_size, status, cancel_requested,
                        total_questions, generated_questions, total_batches,
                        completed_batches, failed_batches, exam_id, error_code,
                        error_message, created_at, updated_at, started_at,
                        completed_at, expires_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', 0, ?, 0, ?, 0, 0, NULL, NULL, NULL, ?, ?, NULL, NULL, ?);
                    """,
                    (
                        effective_job_id,
                        user_scope,
                        normalized_request_id,
                        normalized_upload_id,
                        normalized_difficulty,
                        duration_minutes,
                        batch_size,
                        total_questions,
                        total_batches,
                        created_iso,
                        created_iso,
                        expires_iso,
                    ),
                )

                remaining = total_questions
                for batch_index in range(1, total_batches + 1):
                    target_count = min(batch_size, remaining)
                    remaining -= target_count
                    conn.execute(
                        """
                        INSERT INTO exam_generation_batches (
                            job_id, batch_index, target_count, generated_count,
                            attempt_count, status, questions_json, error_code,
                            error_message, started_at, completed_at
                        ) VALUES (?, ?, ?, 0, 0, 'pending', NULL, NULL, NULL, NULL, NULL);
                        """,
                        (effective_job_id, batch_index, target_count),
                    )

                created_row = self._fetch_job_row(conn, effective_job_id)
                logger.info(
                    "Created job %s (questions=%d, batches=%d, batch_size=%d).",
                    effective_job_id,
                    total_questions,
                    total_batches,
                    batch_size,
                )
                return _row_to_job(created_row), False
        except sqlite3.IntegrityError as exc:
            raise JobStoreError(
                f"Job creation conflicted with an existing record: {exc}",
                status_code=409,
            ) from exc
        except sqlite3.Error as exc:
            raise DatabaseError(f"Failed to create examination job: {exc}") from exc

    def add_batch(
        self,
        job_id: str,
        batch_index: int,
        target_count: int,
    ) -> ExamJobBatchRecord:
        """Explicitly insert a pending batch row while rejecting duplicate batch indexes."""
        self._validate_positive_int(batch_index, "batch_index")
        self._validate_positive_int(target_count, "target_count")
        try:
            with self._db.transaction() as conn:
                self._fetch_job_row(conn, job_id)
                existing = conn.execute(
                    "SELECT id FROM exam_generation_batches WHERE job_id = ? AND batch_index = ?;",
                    (job_id, batch_index),
                ).fetchone()
                if existing is not None:
                    raise JobStoreError(
                        f"Duplicate batch index {batch_index} for job '{job_id}'.",
                        status_code=409,
                    )
                conn.execute(
                    """
                    INSERT INTO exam_generation_batches (
                        job_id, batch_index, target_count, generated_count,
                        attempt_count, status, questions_json, error_code,
                        error_message, started_at, completed_at
                    ) VALUES (?, ?, ?, 0, 0, 'pending', NULL, NULL, NULL, NULL, NULL);
                    """,
                    (job_id, batch_index, target_count),
                )
                row = self._fetch_batch_row(conn, job_id, batch_index)
                return _row_to_batch(row)
        except sqlite3.IntegrityError as exc:
            raise JobStoreError(f"Duplicate batch entry: {exc}", status_code=409) from exc
        except sqlite3.Error as exc:
            raise DatabaseError(f"Failed to add job batch: {exc}") from exc

    def get_job(
        self,
        job_id: str,
        user_scope: str | None = DEFAULT_USER_SCOPE,
    ) -> ExamJobRecord | None:
        """Fetch an exam generation job by ID (scoped when `user_scope` is provided)."""
        if not isinstance(job_id, str) or not job_id.strip():
            return None
        try:
            with self._db.connect() as conn:
                if user_scope is None:
                    row = conn.execute(
                        "SELECT * FROM exam_generation_jobs WHERE id = ?;",
                        (job_id.strip(),),
                    ).fetchone()
                else:
                    row = conn.execute(
                        "SELECT * FROM exam_generation_jobs WHERE id = ? AND user_scope = ?;",
                        (job_id.strip(), user_scope),
                    ).fetchone()
                return _row_to_job(row) if row is not None else None
        except sqlite3.Error as exc:
            raise DatabaseError(f"Failed to retrieve examination job: {exc}") from exc

    def get_job_by_request_id(
        self,
        request_id: str,
        user_scope: str = DEFAULT_USER_SCOPE,
    ) -> ExamJobRecord | None:
        """Fetch an exam generation job matching `(user_scope, request_id)`."""
        if not isinstance(request_id, str) or not request_id.strip():
            return None
        try:
            with self._db.connect() as conn:
                row = conn.execute(
                    "SELECT * FROM exam_generation_jobs WHERE user_scope = ? AND request_id = ?;",
                    (user_scope, request_id.strip()),
                ).fetchone()
                return _row_to_job(row) if row is not None else None
        except sqlite3.Error as exc:
            raise DatabaseError(f"Failed to lookup examination job by request_id: {exc}") from exc

    def get_job_batches(self, job_id: str) -> list[ExamJobBatchRecord]:
        """Return ordered batch metadata for a job without exposing question payloads."""
        if not isinstance(job_id, str) or not job_id.strip():
            return []
        try:
            with self._db.connect() as conn:
                rows = conn.execute(
                    """
                    SELECT id, job_id, batch_index, target_count, generated_count,
                           attempt_count, status,
                           CASE WHEN questions_json IS NOT NULL THEN 1 ELSE 0 END AS has_questions_payload,
                           error_code, error_message, started_at, completed_at
                    FROM exam_generation_batches
                    WHERE job_id = ?
                    ORDER BY batch_index ASC;
                    """,
                    (job_id.strip(),),
                ).fetchall()
                return [_row_to_batch(r) for r in rows]
        except sqlite3.Error as exc:
            raise DatabaseError(f"Failed to retrieve job batches: {exc}") from exc

    def start_job(self, job_id: str, now: datetime | None = None) -> ExamJobRecord:
        """Atomically transition a queued job to 'processing'."""
        now_iso = (now or datetime.now(timezone.utc)).isoformat()
        try:
            with self._db.transaction() as conn:
                job_row = self._fetch_job_row(conn, job_id)
                self._assert_job_transition(job_row["status"], "processing")
                if job_row["cancel_requested"]:
                    raise JobStoreError(
                        "Cannot start job because cancellation was already requested.",
                        status_code=409,
                    )

                updated = conn.execute(
                    """
                    UPDATE exam_generation_jobs
                    SET status = 'processing',
                        started_at = COALESCE(started_at, ?),
                        updated_at = ?
                    WHERE id = ? AND status = 'queued';
                    """,
                    (now_iso, now_iso, job_id),
                )
                if updated.rowcount != 1:
                    raise JobStoreError(
                        "Job could not be transitioned to processing concurrently.",
                        status_code=409,
                    )
                return _row_to_job(self._fetch_job_row(conn, job_id))
        except sqlite3.Error as exc:
            raise DatabaseError(f"Failed to start job: {exc}") from exc

    def start_batch(
        self,
        job_id: str,
        batch_index: int,
        now: datetime | None = None,
    ) -> ExamJobBatchRecord:
        """Atomically claim a pending batch (`pending -> processing`) to prevent duplicate work."""
        now_iso = (now or datetime.now(timezone.utc)).isoformat()
        try:
            with self._db.transaction() as conn:
                job_row = self._fetch_job_row(conn, job_id)
                if job_row["status"] != "processing":
                    raise JobStoreError(
                        f"Cannot start batch {batch_index}; job status is '{job_row['status']}'.",
                        status_code=409,
                    )
                batch_row = self._fetch_batch_row(conn, job_id, batch_index)
                self._assert_batch_transition(batch_row["status"], "processing")

                updated = conn.execute(
                    """
                    UPDATE exam_generation_batches
                    SET status = 'processing',
                        attempt_count = attempt_count + 1,
                        started_at = COALESCE(started_at, ?)
                    WHERE job_id = ? AND batch_index = ? AND status = 'pending';
                    """,
                    (now_iso, job_id, batch_index),
                )
                if updated.rowcount != 1:
                    raise JobStoreError(
                        f"Batch {batch_index} was already claimed.",
                        status_code=409,
                    )
                return _row_to_batch(self._fetch_batch_row(conn, job_id, batch_index))
        except sqlite3.Error as exc:
            raise DatabaseError(f"Failed to start batch: {exc}") from exc

    def record_batch_retry(
        self,
        job_id: str,
        batch_index: int,
        error_code: int | None = None,
        error_message: str | None = None,
        now: datetime | None = None,
    ) -> ExamJobBatchRecord:
        """Increment retry attempt count for an actively processing batch."""
        now_iso = (now or datetime.now(timezone.utc)).isoformat()
        try:
            with self._db.transaction() as conn:
                job_row = self._fetch_job_row(conn, job_id)
                if job_row["status"] != "processing":
                    raise JobStoreError(
                        f"Cannot retry batch {batch_index}; job status is '{job_row['status']}'.",
                        status_code=409,
                    )
                batch_row = self._fetch_batch_row(conn, job_id, batch_index)
                if batch_row["status"] != "processing":
                    raise JobStoreError(
                        f"Cannot retry batch {batch_index} in status '{batch_row['status']}'.",
                        status_code=409,
                    )
                conn.execute(
                    """
                    UPDATE exam_generation_batches
                    SET attempt_count = attempt_count + 1,
                        error_code = ?,
                        error_message = ?
                    WHERE job_id = ? AND batch_index = ? AND status = 'processing';
                    """,
                    (error_code, error_message, job_id, batch_index),
                )
                conn.execute(
                    "UPDATE exam_generation_jobs SET updated_at = ? WHERE id = ?;",
                    (now_iso, job_id),
                )
                return _row_to_batch(self._fetch_batch_row(conn, job_id, batch_index))
        except sqlite3.Error as exc:
            raise DatabaseError(f"Failed to record batch retry: {exc}") from exc

    def complete_batch(
        self,
        job_id: str,
        batch_index: int,
        questions: Sequence[Question],
        now: datetime | None = None,
    ) -> ExamJobRecord:
        """Persist validated questions for a processing batch and increment job totals atomically."""
        validated_questions = [
            validate_question(
                {
                    "id": q.id,
                    "question": q.question,
                    "options": q.options,
                    "correct_answer": q.correct_answer,
                    "explanation": q.explanation,
                    "topic": q.topic,
                    "difficulty": q.difficulty,
                }
            )
            for q in questions
        ]
        if not validated_questions:
            raise JobStoreError("Cannot complete a batch with zero validated questions.", status_code=400)

        now_iso = (now or datetime.now(timezone.utc)).isoformat()
        serialized_questions = _serialize_questions_for_storage(validated_questions)
        generated_count = len(validated_questions)

        try:
            with self._db.transaction() as conn:
                job_row = self._fetch_job_row(conn, job_id)
                if job_row["status"] != "processing":
                    raise JobStoreError(
                        f"Cannot complete batch {batch_index}; job status is '{job_row['status']}'.",
                        status_code=409,
                    )
                batch_row = self._fetch_batch_row(conn, job_id, batch_index)
                self._assert_batch_transition(batch_row["status"], "completed")

                conn.execute(
                    """
                    UPDATE exam_generation_batches
                    SET status = 'completed',
                        generated_count = ?,
                        questions_json = ?,
                        error_code = NULL,
                        error_message = NULL,
                        completed_at = ?
                    WHERE job_id = ? AND batch_index = ? AND status = 'processing';
                    """,
                    (generated_count, serialized_questions, now_iso, job_id, batch_index),
                )

                agg = conn.execute(
                    """
                    SELECT
                        COALESCE(SUM(CASE WHEN status = 'completed' THEN generated_count ELSE 0 END), 0) AS total_gen,
                        COALESCE(SUM(CASE WHEN status = 'completed' THEN 1 ELSE 0 END), 0) AS done_batches
                    FROM exam_generation_batches
                    WHERE job_id = ?;
                    """,
                    (job_id,),
                ).fetchone()

                conn.execute(
                    """
                    UPDATE exam_generation_jobs
                    SET generated_questions = ?,
                        completed_batches = ?,
                        updated_at = ?
                    WHERE id = ?;
                    """,
                    (int(agg["total_gen"]), int(agg["done_batches"]), now_iso, job_id),
                )
                return _row_to_job(self._fetch_job_row(conn, job_id))
        except sqlite3.Error as exc:
            raise DatabaseError(f"Failed to complete batch: {exc}") from exc

    def fail_batch(
        self,
        job_id: str,
        batch_index: int,
        error_code: int | None,
        error_message: str,
        now: datetime | None = None,
    ) -> ExamJobBatchRecord:
        """Mark a batch failed, clear any partial payload, and increment failed_batches."""
        now_iso = (now or datetime.now(timezone.utc)).isoformat()
        try:
            with self._db.transaction() as conn:
                job_row = self._fetch_job_row(conn, job_id)
                if job_row["status"] in TERMINAL_JOB_STATUSES:
                    raise JobStoreError(
                        f"Cannot fail batch {batch_index}; job is already '{job_row['status']}'.",
                        status_code=409,
                    )
                batch_row = self._fetch_batch_row(conn, job_id, batch_index)
                self._assert_batch_transition(batch_row["status"], "failed")

                conn.execute(
                    """
                    UPDATE exam_generation_batches
                    SET status = 'failed',
                        generated_count = 0,
                        questions_json = NULL,
                        error_code = ?,
                        error_message = ?,
                        completed_at = ?
                    WHERE job_id = ? AND batch_index = ?;
                    """,
                    (error_code, error_message, now_iso, job_id, batch_index),
                )
                conn.execute(
                    """
                    UPDATE exam_generation_jobs
                    SET failed_batches = (
                            SELECT COUNT(*) FROM exam_generation_batches
                            WHERE job_id = ? AND status = 'failed'
                        ),
                        updated_at = ?
                    WHERE id = ?;
                    """,
                    (job_id, now_iso, job_id),
                )
                return _row_to_batch(self._fetch_batch_row(conn, job_id, batch_index))
        except sqlite3.Error as exc:
            raise DatabaseError(f"Failed to mark batch failed: {exc}") from exc

    def get_completed_batch_questions(self, job_id: str) -> list[Question]:
        """Backend-only rehydration of validated Questions from completed batches."""
        try:
            with self._db.connect() as conn:
                rows = conn.execute(
                    """
                    SELECT questions_json
                    FROM exam_generation_batches
                    WHERE job_id = ? AND status = 'completed'
                    ORDER BY batch_index ASC;
                    """,
                    (job_id,),
                ).fetchall()
        except sqlite3.Error as exc:
            raise DatabaseError(f"Failed to read completed batch questions: {exc}") from exc

        collected: list[Question] = []
        for row in rows:
            raw_json = row["questions_json"]
            if not raw_json:
                continue
            entries = json.loads(raw_json)
            for item in entries:
                collected.append(validate_question(item))
        return collected

    def complete_job_with_connection(
        self,
        conn: sqlite3.Connection,
        job_id: str,
        exam_id: str,
        now: datetime | None = None,
    ) -> ExamJobRecord:
        """Complete a processing job on an active SQLite transaction and clear batch JSON."""
        if not isinstance(exam_id, str) or not exam_id.strip():
            raise JobStoreError("A valid exam_id is required to complete a job.", status_code=400)

        now_iso = (now or datetime.now(timezone.utc)).isoformat()
        clean_exam_id = exam_id.strip()

        job_row = self._fetch_job_row(conn, job_id)
        if bool(job_row["cancel_requested"]):
            raise JobStoreError(
                "Cannot complete job because cancellation was requested.",
                status_code=409,
            )
        self._assert_job_transition(job_row["status"], "completed")

        incomplete_batch = conn.execute(
            """
            SELECT COUNT(*) AS cnt FROM exam_generation_batches
            WHERE job_id = ? AND status != 'completed';
            """,
            (job_id,),
        ).fetchone()
        if incomplete_batch and int(incomplete_batch["cnt"]) > 0:
            raise JobStoreError(
                "Cannot complete job before all batches have completed.",
                status_code=409,
            )

        exam_row = conn.execute(
            "SELECT id FROM exams WHERE id = ?;",
            (clean_exam_id,),
        ).fetchone()
        if exam_row is None:
            raise JobStoreError(
                f"Referenced exam '{clean_exam_id}' does not exist.",
                status_code=400,
            )

        conn.execute(
            """
            UPDATE exam_generation_jobs
            SET status = 'completed',
                exam_id = ?,
                error_code = NULL,
                error_message = NULL,
                updated_at = ?,
                completed_at = ?
            WHERE id = ? AND status = 'processing' AND cancel_requested = 0;
            """,
            (clean_exam_id, now_iso, now_iso, job_id),
        )
        # Scrub transient batch question JSON now that exam_questions is authoritative.
        conn.execute(
            "UPDATE exam_generation_batches SET questions_json = NULL WHERE job_id = ?;",
            (job_id,),
        )
        logger.info("Completed job %s (exam_id=%s).", job_id, clean_exam_id)
        return _row_to_job(self._fetch_job_row(conn, job_id))

    def complete_job(
        self,
        job_id: str,
        exam_id: str,
        now: datetime | None = None,
    ) -> ExamJobRecord:
        """Finalize a processing job with an assembled exam_id and purge transient batch JSON."""
        try:
            with self._db.transaction() as conn:
                return self.complete_job_with_connection(
                    conn=conn,
                    job_id=job_id,
                    exam_id=exam_id,
                    now=now,
                )
        except sqlite3.Error as exc:
            raise DatabaseError(f"Failed to complete job: {exc}") from exc

    def fail_job(
        self,
        job_id: str,
        error_code: int | None,
        error_message: str,
        now: datetime | None = None,
    ) -> ExamJobRecord:
        """Transition an active job to failed, cancel pending batches, and clear payloads."""
        now_iso = (now or datetime.now(timezone.utc)).isoformat()
        try:
            with self._db.transaction() as conn:
                job_row = self._fetch_job_row(conn, job_id)
                self._assert_job_transition(job_row["status"], "failed")

                conn.execute(
                    """
                    UPDATE exam_generation_batches
                    SET status = CASE
                            WHEN status IN ('pending', 'processing') THEN 'cancelled'
                            ELSE status
                        END,
                        questions_json = NULL,
                        completed_at = COALESCE(completed_at, ?)
                    WHERE job_id = ?;
                    """,
                    (now_iso, job_id),
                )
                conn.execute(
                    """
                    UPDATE exam_generation_jobs
                    SET status = 'failed',
                        error_code = ?,
                        error_message = ?,
                        failed_batches = (
                            SELECT COUNT(*) FROM exam_generation_batches
                            WHERE job_id = ? AND status = 'failed'
                        ),
                        updated_at = ?,
                        completed_at = ?
                    WHERE id = ?;
                    """,
                    (error_code, error_message, job_id, now_iso, now_iso, job_id),
                )
                logger.warning("Failed job %s (code=%s): %s", job_id, error_code, error_message)
                return _row_to_job(self._fetch_job_row(conn, job_id))
        except sqlite3.Error as exc:
            raise DatabaseError(f"Failed to mark job failed: {exc}") from exc

    def request_cancel(
        self,
        job_id: str,
        user_scope: str = DEFAULT_USER_SCOPE,
        now: datetime | None = None,
    ) -> ExamJobRecord:
        """Cancel a queued job immediately or mark a processing job for cooperative cancel."""
        now_iso = (now or datetime.now(timezone.utc)).isoformat()
        try:
            with self._db.transaction() as conn:
                row = conn.execute(
                    "SELECT * FROM exam_generation_jobs WHERE id = ? AND user_scope = ?;",
                    (job_id.strip(), user_scope),
                ).fetchone()
                if row is None:
                    raise JobStoreError("Examination generation job not found.", status_code=404)

                current_status = row["status"]
                if current_status in TERMINAL_JOB_STATUSES:
                    raise JobStoreError(
                        f"Cannot cancel job because it is already '{current_status}'.",
                        status_code=409,
                    )

                if current_status == "queued":
                    conn.execute(
                        """
                        UPDATE exam_generation_batches
                        SET status = 'cancelled',
                            questions_json = NULL,
                            completed_at = COALESCE(completed_at, ?)
                        WHERE job_id = ? AND status = 'pending';
                        """,
                        (now_iso, row["id"]),
                    )
                    conn.execute(
                        """
                        UPDATE exam_generation_jobs
                        SET status = 'cancelled',
                            cancel_requested = 1,
                            updated_at = ?,
                            completed_at = ?
                        WHERE id = ? AND status = 'queued';
                        """,
                        (now_iso, now_iso, row["id"]),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE exam_generation_jobs
                        SET cancel_requested = 1,
                            updated_at = ?
                        WHERE id = ? AND status = 'processing';
                        """,
                        (now_iso, row["id"]),
                    )
                return _row_to_job(self._fetch_job_row(conn, row["id"]))
        except sqlite3.Error as exc:
            raise DatabaseError(f"Failed to cancel job: {exc}") from exc

    def finalize_cancelled(
        self,
        job_id: str,
        now: datetime | None = None,
    ) -> ExamJobRecord:
        """Finalize a cooperatively cancelled processing job and scrub transient batch data."""
        now_iso = (now or datetime.now(timezone.utc)).isoformat()
        try:
            with self._db.transaction() as conn:
                job_row = self._fetch_job_row(conn, job_id)
                self._assert_job_transition(job_row["status"], "cancelled")

                conn.execute(
                    """
                    UPDATE exam_generation_batches
                    SET status = CASE
                            WHEN status IN ('pending', 'processing') THEN 'cancelled'
                            ELSE status
                        END,
                        questions_json = NULL,
                        completed_at = COALESCE(completed_at, ?)
                    WHERE job_id = ?;
                    """,
                    (now_iso, job_id),
                )
                conn.execute(
                    """
                    UPDATE exam_generation_jobs
                    SET status = 'cancelled',
                        cancel_requested = 1,
                        error_message = COALESCE(error_message, 'Examination generation was cancelled by the user.'),
                        updated_at = ?,
                        completed_at = ?
                    WHERE id = ? AND status IN ('queued', 'processing');
                    """,
                    (now_iso, now_iso, job_id),
                )
                logger.info("Cancelled job %s cleanly.", job_id)
                return _row_to_job(self._fetch_job_row(conn, job_id))
        except sqlite3.Error as exc:
            raise DatabaseError(f"Failed to finalize cancelled job: {exc}") from exc

    def reconcile_interrupted_jobs(self, now: datetime | None = None) -> dict[str, int]:
        """Mark interrupted queued/processing jobs from a prior server process as failed.

        Strictly preserves already-completed, failed, and cancelled jobs.
        """
        now_iso = (now or datetime.now(timezone.utc)).isoformat()
        restart_msg = "Generation was interrupted by a server restart. Please start a new examination."
        try:
            with self._db.transaction() as conn:
                interrupted_rows = conn.execute(
                    "SELECT id FROM exam_generation_jobs WHERE status IN ('queued', 'processing');"
                ).fetchall()
                interrupted_ids = [r["id"] for r in interrupted_rows]

                if interrupted_ids:
                    placeholders = ", ".join("?" for _ in interrupted_ids)
                    conn.execute(
                        f"""
                        UPDATE exam_generation_batches
                        SET status = CASE
                                WHEN status IN ('pending', 'processing') THEN 'cancelled'
                                ELSE status
                            END,
                            questions_json = NULL,
                            completed_at = COALESCE(completed_at, ?)
                        WHERE job_id IN ({placeholders});
                        """,
                        (now_iso, *interrupted_ids),
                    )
                    conn.execute(
                        f"""
                        UPDATE exam_generation_jobs
                        SET status = 'failed',
                            error_code = 500,
                            error_message = ?,
                            updated_at = ?,
                            completed_at = ?
                        WHERE id IN ({placeholders})
                          AND status IN ('queued', 'processing');
                        """,
                        (restart_msg, now_iso, now_iso, *interrupted_ids),
                    )

                scrubbed = conn.execute(
                    """
                    UPDATE exam_generation_batches
                    SET questions_json = NULL
                    WHERE questions_json IS NOT NULL
                      AND job_id IN (
                          SELECT id FROM exam_generation_jobs
                          WHERE status IN ('completed', 'failed', 'cancelled')
                      );
                    """
                ).rowcount

                if interrupted_ids:
                    logger.warning(
                        "Reconciled %d interrupted exam generation job(s) on startup.",
                        len(interrupted_ids),
                    )
                return {
                    "reconciled_jobs": len(interrupted_ids),
                    "scrubbed_payloads": max(0, int(scrubbed or 0)),
                }
        except sqlite3.Error as exc:
            raise DatabaseError(f"Failed to reconcile interrupted jobs: {exc}") from exc

    def cleanup_terminal_and_expired_jobs(
        self,
        now: datetime | None = None,
        retention_hours: int = DEFAULT_TERMINAL_RETENTION_HOURS,
    ) -> dict[str, int]:
        """Expire abandoned active jobs and prune aged terminal job records safely."""
        if isinstance(retention_hours, bool) or not isinstance(retention_hours, int) or retention_hours < 0:
            raise ValueError("retention_hours must be a non-negative integer.")

        current_time = now or datetime.now(timezone.utc)
        now_iso = current_time.isoformat()
        cutoff_iso = (current_time - timedelta(hours=retention_hours)).isoformat()

        try:
            with self._db.transaction() as conn:
                expired_rows = conn.execute(
                    """
                    SELECT id FROM exam_generation_jobs
                    WHERE status IN ('queued', 'processing')
                      AND expires_at <= ?;
                    """,
                    (now_iso,),
                ).fetchall()
                expired_ids = [r["id"] for r in expired_rows]

                if expired_ids:
                    placeholders = ", ".join("?" for _ in expired_ids)
                    conn.execute(
                        f"""
                        UPDATE exam_generation_batches
                        SET status = CASE
                                WHEN status IN ('pending', 'processing') THEN 'cancelled'
                                ELSE status
                            END,
                            questions_json = NULL,
                            completed_at = COALESCE(completed_at, ?)
                        WHERE job_id IN ({placeholders});
                        """,
                        (now_iso, *expired_ids),
                    )
                    conn.execute(
                        f"""
                        UPDATE exam_generation_jobs
                        SET status = 'failed',
                            error_code = 504,
                            error_message = 'Examination generation job expired before completion.',
                            updated_at = ?,
                            completed_at = ?
                        WHERE id IN ({placeholders})
                          AND status IN ('queued', 'processing');
                        """,
                        (now_iso, now_iso, *expired_ids),
                    )

                scrubbed = conn.execute(
                    """
                    UPDATE exam_generation_batches
                    SET questions_json = NULL
                    WHERE questions_json IS NOT NULL
                      AND job_id IN (
                          SELECT id FROM exam_generation_jobs
                          WHERE status IN ('completed', 'failed', 'cancelled')
                      );
                    """
                ).rowcount

                deleted_old = conn.execute(
                    """
                    DELETE FROM exam_generation_jobs
                    WHERE status IN ('completed', 'failed', 'cancelled')
                      AND COALESCE(completed_at, updated_at) <= ?;
                    """,
                    (cutoff_iso,),
                ).rowcount

                return {
                    "expired_jobs": len(expired_ids),
                    "scrubbed_payloads": max(0, int(scrubbed or 0)),
                    "deleted_old_terminal_jobs": max(0, int(deleted_old or 0)),
                }
        except sqlite3.Error as exc:
            raise DatabaseError(f"Failed to clean up terminal/expired jobs: {exc}") from exc
