"""Secure server-side examination lifecycle and grading engine (Stage 5).

Responsibilities:
- Start authoritative exam sessions and store answer keys exclusively on the backend
- Return only client-safe question fields when starting an exam
- Validate submitted question IDs, option values, and session expiration
- Prevent duplicate score recalculation or post-submission answer tampering
- Compute overall scores, topic-wise analysis, and question-wise review payloads
"""

from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from threading import Lock
from typing import Any, Mapping
import uuid

from backend.ai_question_service import AIQuestionService
from backend.database import DEFAULT_USER_SCOPE
from backend.document_models import StudyMaterial
from backend.exam_store import ExamSession, ExamSessionStore, InMemoryExamSessionStore
from backend.question_engine import DEFAULT_QUESTION_COUNT, QuestionBatchResult, QuestionEngine
from backend.upload_store import InMemoryUploadStore

MARKS_PER_QUESTION = 1
MIN_DURATION_MINUTES = 1
MAX_DURATION_MINUTES = 180
TIMEOUT_GRACE_SECONDS = 3
ALLOWED_SUBMISSION_REASONS = {"manual", "timeout"}
ALLOWED_PROVIDER_MODES = {"demo", "ai"}
MAX_REQUEST_ID_CACHE = 200


class ExamGradingError(Exception):
    """Error raised for invalid exam configurations, submissions, or expired sessions."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


class ExamService:
    """Coordinates authoritative exam session creation and server-side grading."""

    def __init__(
        self,
        question_engine: QuestionEngine | None = None,
        session_store: ExamSessionStore | None = None,
        ai_question_service: AIQuestionService | None = None,
        upload_store: InMemoryUploadStore | None = None,
    ) -> None:
        self._question_engine = question_engine or QuestionEngine()
        self._store = session_store or InMemoryExamSessionStore()
        self._ai_question_service = ai_question_service
        self._upload_store = upload_store
        self._start_lock = Lock()
        self._inflight_ai_keys: set[tuple[str, str]] = set()
        self._request_id_cache: OrderedDict[tuple[str, str], tuple[str, dict[str, Any]]] = OrderedDict()

    @property
    def store(self) -> ExamSessionStore:
        """Expose the configured session store for inspection/testing."""
        return self._store

    @staticmethod
    def _validate_provider_mode(provider_mode: str | None) -> str:
        if not isinstance(provider_mode, str) or not provider_mode.strip():
            raise ExamGradingError(
                "Invalid provider_mode. Allowed values: 'ai', 'demo'.",
                status_code=400,
            )
        normalized = provider_mode.strip().lower()
        if normalized not in ALLOWED_PROVIDER_MODES:
            raise ExamGradingError(
                f"Invalid provider_mode '{provider_mode}'. Allowed values: 'ai', 'demo'.",
                status_code=400,
            )
        return normalized

    @staticmethod
    def _validate_request_id(request_id: str | None) -> str | None:
        if request_id is None:
            return None
        if not isinstance(request_id, str) or not request_id.strip():
            raise ExamGradingError("request_id must be a non-empty string when provided.", status_code=400)
        normalized = request_id.strip()
        if len(normalized) > 128:
            raise ExamGradingError("request_id cannot exceed 128 characters.", status_code=400)
        return normalized

    def _get_cached_start_payload(
        self, user_scope: str, request_id: str, now: datetime
    ) -> dict[str, Any] | None:
        key = (user_scope, request_id)
        with self._start_lock:
            cached = self._request_id_cache.get(key)
            if cached is None:
                return None
            exam_id, payload = cached
            self._request_id_cache.move_to_end(key)

        existing = self._store.get_session(exam_id)
        if existing is None or existing.submitted or existing.status != "active" or now >= existing.expires_at:
            with self._start_lock:
                self._request_id_cache.pop(key, None)
            return None

        response = dict(payload)
        response["duplicate_request"] = True
        return response

    def _cache_start_payload(
        self, user_scope: str, request_id: str, exam_id: str, payload: dict[str, Any]
    ) -> None:
        key = (user_scope, request_id)
        with self._start_lock:
            self._request_id_cache[key] = (exam_id, dict(payload))
            self._request_id_cache.move_to_end(key)
            while len(self._request_id_cache) > MAX_REQUEST_ID_CACHE:
                self._request_id_cache.popitem(last=False)

    def _generate_exam_batch(
        self,
        normalized_mode: str,
        question_count: int,
        user_scope: str,
        upload_id: str | None,
        difficulty: str | None,
    ) -> QuestionBatchResult:
        if normalized_mode == "demo":
            batch = self._question_engine.generate(count=question_count)
            if not batch.questions:
                raise ExamGradingError(
                    "No questions available to start the examination.",
                    status_code=500,
                )
            return batch

        if not isinstance(upload_id, str) or not upload_id.strip():
            raise ExamGradingError(
                "An upload_id is required when provider_mode is 'ai'.",
                status_code=400,
            )
        if self._upload_store is None or self._ai_question_service is None:
            raise ExamGradingError(
                "AI question generation is not configured on this server.",
                status_code=500,
            )

        normalized_upload_id = upload_id.strip()
        inflight_key = (user_scope, normalized_upload_id)
        with self._start_lock:
            if inflight_key in self._inflight_ai_keys:
                raise ExamGradingError(
                    "An AI examination is already being created for this upload. Please wait.",
                    status_code=409,
                )
            self._inflight_ai_keys.add(inflight_key)

        try:
            upload_record = self._upload_store.get_upload(
                normalized_upload_id,
                user_scope=user_scope,
            )
            study_material = getattr(upload_record, "study_material", None)
            if isinstance(study_material, StudyMaterial):
                batch = self._ai_question_service.generate_from_study_material(
                    material=study_material,
                    question_count=question_count,
                    difficulty=difficulty,
                )
            else:
                batch = self._ai_question_service.generate_from_pdf_text(
                    extracted_text=upload_record.extracted_text,
                    question_count=question_count,
                    difficulty=difficulty,
                )
        finally:
            with self._start_lock:
                self._inflight_ai_keys.discard(inflight_key)

        if batch.is_demo or batch.mode != "ai":
            raise ExamGradingError(
                "AI question generation failed; silent demo fallback is disabled.",
                status_code=502,
            )
        if not batch.questions:
            raise ExamGradingError(
                "No AI questions were generated to start the examination.",
                status_code=502,
            )
        return batch

    @staticmethod
    def validate_duration_minutes(duration_minutes: int) -> int:
        """Validate requested exam duration in minutes."""
        if (
            isinstance(duration_minutes, bool)
            or not isinstance(duration_minutes, int)
            or duration_minutes < MIN_DURATION_MINUTES
            or duration_minutes > MAX_DURATION_MINUTES
        ):
            raise ExamGradingError(
                f"Exam duration must be between {MIN_DURATION_MINUTES} and {MAX_DURATION_MINUTES} minutes.",
                status_code=400,
            )
        return duration_minutes

    def build_exam_session(
        self,
        batch: QuestionBatchResult,
        duration_minutes: int = 10,
        user_scope: str = DEFAULT_USER_SCOPE,
        upload_id: str | None = None,
        now: datetime | None = None,
    ) -> tuple[ExamSession, dict[str, Any]]:
        """Construct an ExamSession and client-safe response payload without persisting yet."""
        validated_duration = self.validate_duration_minutes(duration_minutes)
        if not isinstance(batch, QuestionBatchResult) or not batch.questions:
            raise ExamGradingError(
                "No questions were available to create the examination session.",
                status_code=502,
            )

        created_at = now or datetime.now(timezone.utc)
        expires_at = created_at + timedelta(minutes=validated_duration)
        exam_id = f"exam-{uuid.uuid4().hex[:12]}"

        session = ExamSession(
            exam_id=exam_id,
            questions=list(batch.questions),
            duration_minutes=validated_duration,
            created_at=created_at,
            expires_at=expires_at,
            mode=batch.mode,
            is_demo=batch.is_demo,
            source=batch.source,
            provider=batch.provider,
            notice=batch.notice,
            user_scope=user_scope,
            status="active",
        )

        public_payload = batch.to_public_dict()
        public_payload.update(
            {
                "exam_id": exam_id,
                "user_scope": user_scope,
                "duration_minutes": validated_duration,
                "created_at": created_at.isoformat(),
                "expires_at": expires_at.isoformat(),
            }
        )
        if batch.mode == "ai" and isinstance(upload_id, str) and upload_id.strip():
            public_payload["upload_id"] = upload_id.strip()

        return session, public_payload

    def create_exam_from_batch(
        self,
        batch: QuestionBatchResult,
        duration_minutes: int = 10,
        user_scope: str = DEFAULT_USER_SCOPE,
        upload_id: str | None = None,
        now: datetime | None = None,
    ) -> tuple[ExamSession, dict[str, Any]]:
        """Persist a validated QuestionBatchResult as an active ExamSession without answer keys."""
        session, public_payload = self.build_exam_session(
            batch=batch,
            duration_minutes=duration_minutes,
            user_scope=user_scope,
            upload_id=upload_id,
            now=now,
        )
        self._store.save_session(session)
        return session, public_payload

    def start_exam(
        self,
        question_count: int = DEFAULT_QUESTION_COUNT,
        duration_minutes: int = 10,
        user_scope: str = DEFAULT_USER_SCOPE,
        provider_mode: str = "demo",
        upload_id: str | None = None,
        difficulty: str | None = "mixed",
        request_id: str | None = None,
    ) -> dict[str, Any]:
        """Create an exam session and return client-safe questions without answer keys."""
        validated_duration = self.validate_duration_minutes(duration_minutes)

        normalized_mode = self._validate_provider_mode(provider_mode)
        normalized_request_id = self._validate_request_id(request_id)
        now = datetime.now(timezone.utc)

        if normalized_request_id is not None:
            cached_payload = self._get_cached_start_payload(
                user_scope=user_scope,
                request_id=normalized_request_id,
                now=now,
            )
            if cached_payload is not None:
                return cached_payload

        batch = self._generate_exam_batch(
            normalized_mode=normalized_mode,
            question_count=question_count,
            user_scope=user_scope,
            upload_id=upload_id,
            difficulty=difficulty,
        )

        session, public_payload = self.create_exam_from_batch(
            batch=batch,
            duration_minutes=validated_duration,
            user_scope=user_scope,
            upload_id=upload_id if normalized_mode == "ai" else None,
        )

        if normalized_request_id is not None:
            self._cache_start_payload(
                user_scope=user_scope,
                request_id=normalized_request_id,
                exam_id=session.exam_id,
                payload=public_payload,
            )

        return public_payload

    def submit_exam(
        self,
        exam_id: str,
        submitted_answers: Mapping[str, object] | None,
        submission_reason: str = "manual",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Validate and grade submitted answers for an authoritative exam session."""
        if not isinstance(exam_id, str) or not exam_id.strip():
            raise ExamGradingError("A valid examination ID is required.", status_code=400)

        session = self._store.get_session(exam_id.strip())
        if session is None:
            raise ExamGradingError("Examination session not found.", status_code=404)

        # Repeated submissions return the already-recorded result immutably.
        if session.submitted and session.grading_result is not None:
            cached = dict(session.grading_result)
            cached["duplicate_submission"] = True
            cached["message"] = (
                "Examination was already submitted. Returning the recorded grading result."
            )
            return cached

        if submission_reason not in ALLOWED_SUBMISSION_REASONS:
            raise ExamGradingError(
                "Invalid submission reason. Expected 'manual' or 'timeout'.",
                status_code=400,
            )

        current_time = now or datetime.now(timezone.utc)
        allowed_deadline = session.expires_at
        if submission_reason == "timeout":
            allowed_deadline = session.expires_at + timedelta(seconds=TIMEOUT_GRACE_SECONDS)

        if session.status == "expired" or current_time > allowed_deadline:
            self._store.mark_expired(session.exam_id)
            raise ExamGradingError(
                "Examination session has expired and can no longer be submitted.",
                status_code=400,
            )

        normalized_answers = self._validate_submitted_answers(session, submitted_answers)
        result = self._grade_session(session, normalized_answers, submission_reason, current_time)

        session.status = "submitted"
        session.submitted = True
        session.submitted_at = current_time
        session.submission_reason = submission_reason
        session.submitted_answers = normalized_answers
        session.grading_result = result
        self._store.save_session(session)

        return result

    def recover_active_exam(
        self,
        exam_id: str,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Recover an active, non-expired examination without exposing answer keys."""
        if not isinstance(exam_id, str) or not exam_id.strip():
            raise ExamGradingError("A valid examination ID is required.", status_code=400)

        session = self._store.get_session(exam_id.strip())
        if session is None:
            raise ExamGradingError("Examination session not found.", status_code=404)
        if session.submitted:
            raise ExamGradingError("Examination has already been submitted.", status_code=400)

        current_time = now or datetime.now(timezone.utc)
        if session.status == "expired" or current_time >= session.expires_at:
            self._store.mark_expired(session.exam_id)
            raise ExamGradingError("Examination session has expired.", status_code=400)

        remaining_seconds = max(1, int((session.expires_at - current_time).total_seconds()))
        public_questions = [
            {
                "id": q.id,
                "question": q.question,
                "options": list(q.options),
                "topic": q.topic,
                "difficulty": q.difficulty,
            }
            for q in session.questions
        ]
        return {
            "success": True,
            "exam_id": session.exam_id,
            "user_scope": session.user_scope,
            "mode": session.mode,
            "is_demo": session.is_demo,
            "notice": session.notice,
            "duration_minutes": session.duration_minutes,
            "created_at": session.created_at.isoformat(),
            "expires_at": session.expires_at.isoformat(),
            "remaining_seconds": remaining_seconds,
            "questions": public_questions,
        }

    def get_historical_result(self, exam_id: str) -> dict[str, Any]:
        """Retrieve a previously submitted examination's full graded result."""
        if not isinstance(exam_id, str) or not exam_id.strip():
            raise ExamGradingError("A valid examination ID is required.", status_code=400)

        session = self._store.get_session(exam_id.strip())
        if session is None:
            raise ExamGradingError("Examination record not found.", status_code=404)
        if not session.submitted or session.grading_result is None:
            raise ExamGradingError(
                "Examination has not been submitted yet.",
                status_code=400,
            )
        return session.grading_result

    def get_exam_history(
        self,
        user_scope: str = DEFAULT_USER_SCOPE,
        limit: int = 10,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Return paginated examination history records for the user scope."""
        if limit < 1 or limit > 50:
            raise ExamGradingError("History limit must be between 1 and 50.", status_code=400)
        if offset < 0:
            raise ExamGradingError("History offset cannot be negative.", status_code=400)

        history = self._store.list_history(user_scope=user_scope, limit=limit, offset=offset)
        return {"success": True, **history}

    def reset_exam_history(
        self,
        user_scope: str = DEFAULT_USER_SCOPE,
    ) -> dict[str, Any]:
        """Delete all examination history records for the given user scope."""
        deleted = self._store.reset_history(user_scope=user_scope)
        with self._start_lock:
            stale_keys = [k for k in self._request_id_cache if k[0] == user_scope]
            for key in stale_keys:
                self._request_id_cache.pop(key, None)

        exams_deleted = deleted["exams_deleted"]
        message = (
            f"Deleted {exams_deleted} examination record(s) and all associated analytics data."
            if exams_deleted > 0
            else "No examination history records were found to delete."
        )
        return {
            "success": True,
            "user_scope": user_scope,
            "exams_deleted": exams_deleted,
            "questions_deleted": deleted["questions_deleted"],
            "answers_deleted": deleted["answers_deleted"],
            "message": message,
        }

    @staticmethod
    def _validate_submitted_answers(
        session: ExamSession,
        submitted_answers: Mapping[str, object] | None,
    ) -> dict[str, str | None]:
        """Ensure every submitted question ID and option belongs to this session."""
        if submitted_answers is None:
            return {}
        if not isinstance(submitted_answers, Mapping):
            raise ExamGradingError("Submitted answers must be a JSON object.", status_code=400)

        questions_by_id = session.questions_by_id
        normalized: dict[str, str | None] = {}

        for raw_qid, raw_choice in submitted_answers.items():
            if not isinstance(raw_qid, str) or raw_qid not in questions_by_id:
                raise ExamGradingError(
                    f"Invalid question ID '{raw_qid}' for this examination.",
                    status_code=400,
                )

            if raw_choice is None or raw_choice == "":
                normalized[raw_qid] = None
                continue

            if not isinstance(raw_choice, str):
                raise ExamGradingError(
                    f"Invalid answer type for question '{raw_qid}'. Expected a string option.",
                    status_code=400,
                )

            question = questions_by_id[raw_qid]
            if raw_choice not in question.options:
                raise ExamGradingError(
                    f"Invalid answer option submitted for question '{raw_qid}'.",
                    status_code=400,
                )

            normalized[raw_qid] = raw_choice

        return normalized

    @staticmethod
    def _grade_session(
        session: ExamSession,
        normalized_answers: dict[str, str | None],
        submission_reason: str,
        submitted_at: datetime,
    ) -> dict[str, Any]:
        """Compute scores, topic-wise breakdown, and question-wise review."""
        total_questions = len(session.questions)
        correct_count = 0
        incorrect_count = 0
        unanswered_count = 0

        question_reviews: list[dict[str, Any]] = []
        topic_stats: dict[str, dict[str, int]] = {}

        for index, question in enumerate(session.questions, start=1):
            selected_answer = normalized_answers.get(question.id)

            if question.topic not in topic_stats:
                topic_stats[question.topic] = {
                    "total_questions": 0,
                    "correct_answers": 0,
                    "incorrect_answers": 0,
                    "unanswered_questions": 0,
                }

            topic_entry = topic_stats[question.topic]
            topic_entry["total_questions"] += 1

            if selected_answer is None:
                status = "unanswered"
                is_correct = False
                unanswered_count += 1
                topic_entry["unanswered_questions"] += 1
            elif selected_answer == question.correct_answer:
                status = "correct"
                is_correct = True
                correct_count += 1
                topic_entry["correct_answers"] += 1
            else:
                status = "incorrect"
                is_correct = False
                incorrect_count += 1
                topic_entry["incorrect_answers"] += 1

            question_reviews.append(
                {
                    "question_number": index,
                    "id": question.id,
                    "question": question.question,
                    "options": list(question.options),
                    "topic": question.topic,
                    "difficulty": question.difficulty,
                    "selected_answer": selected_answer,
                    "correct_answer": question.correct_answer,
                    "explanation": question.explanation,
                    "status": status,
                    "is_correct": is_correct,
                }
            )

        attempted_count = correct_count + incorrect_count
        total_marks = total_questions * MARKS_PER_QUESTION
        marks_obtained = correct_count * MARKS_PER_QUESTION
        percentage = round((marks_obtained / total_marks) * 100, 2) if total_marks > 0 else 0.0
        accuracy = round((correct_count / attempted_count) * 100, 2) if attempted_count > 0 else 0.0

        topic_analysis: list[dict[str, Any]] = []
        for topic_name, counts in topic_stats.items():
            topic_total = counts["total_questions"]
            topic_correct = counts["correct_answers"]
            topic_accuracy = round((topic_correct / topic_total) * 100, 2) if topic_total > 0 else 0.0
            topic_analysis.append(
                {
                    "topic": topic_name,
                    "total_questions": topic_total,
                    "correct_answers": topic_correct,
                    "incorrect_answers": counts["incorrect_answers"],
                    "unanswered_questions": counts["unanswered_questions"],
                    "accuracy": topic_accuracy,
                }
            )

        return {
            "success": True,
            "exam_id": session.exam_id,
            "mode": session.mode,
            "is_demo": session.is_demo,
            "submission_reason": submission_reason,
            "submitted_at": submitted_at.isoformat(),
            "duplicate_submission": False,
            "message": "Examination graded successfully.",
            "summary": {
                "total_questions": total_questions,
                "correct_answers": correct_count,
                "incorrect_answers": incorrect_count,
                "unanswered_questions": unanswered_count,
                "attempted_questions": attempted_count,
                "total_marks": total_marks,
                "marks_obtained": marks_obtained,
                "percentage": percentage,
                "accuracy": accuracy,
            },
            "topic_analysis": topic_analysis,
            "question_review": question_reviews,
        }
