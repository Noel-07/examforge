"""Examination session storage backends for ExamForge AI (Stages 5–6).

Provides:
- `ExamSessionStore` interface
- `InMemoryExamSessionStore` (lightweight in-memory store for isolated unit tests)
- `SQLiteExamSessionStore` (authoritative SQLite persistence for exams, question
  snapshots, submitted answers, and historical results)
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
import json
import sqlite3
from threading import Lock
from typing import Any

from backend.database import DEFAULT_USER_SCOPE, DatabaseError, DatabaseManager
from backend.question_engine import Question


@dataclass
class ExamSession:
    """Authoritative backend record for an active, expired, or submitted examination."""

    exam_id: str
    questions: list[Question]
    duration_minutes: int
    created_at: datetime
    expires_at: datetime
    mode: str
    is_demo: bool
    source: str
    provider: str
    notice: str
    user_scope: str = DEFAULT_USER_SCOPE
    status: str = "active"
    submitted: bool = False
    submitted_at: datetime | None = None
    submission_reason: str | None = None
    submitted_answers: dict[str, str | None] = field(default_factory=dict)
    grading_result: dict[str, Any] | None = None

    @property
    def questions_by_id(self) -> dict[str, Question]:
        return {question.id: question for question in self.questions}


class ExamSessionStore(ABC):
    """Persistence interface for exam sessions."""

    @abstractmethod
    def save_session(self, session: ExamSession) -> None:
        """Persist a new exam session or finalize a submitted examination."""

    @abstractmethod
    def get_session(self, exam_id: str) -> ExamSession | None:
        """Retrieve an examination session by ID, or None if not found."""

    @abstractmethod
    def mark_expired(self, exam_id: str) -> None:
        """Mark an active unsubmitted examination as expired."""

    @abstractmethod
    def list_history(
        self,
        user_scope: str = DEFAULT_USER_SCOPE,
        limit: int = 10,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Return paginated examination history metadata for a user scope."""

    @abstractmethod
    def reset_history(
        self,
        user_scope: str = DEFAULT_USER_SCOPE,
    ) -> dict[str, int]:
        """Delete all persisted exam records for a user scope atomically."""


class InMemoryExamSessionStore(ExamSessionStore):
    """Thread-safe in-memory session store (kept for isolated unit testing)."""

    def __init__(self) -> None:
        self._sessions: dict[str, ExamSession] = {}
        self._lock = Lock()

    def save_session(self, session: ExamSession) -> None:
        with self._lock:
            self._sessions[session.exam_id] = session

    def get_session(self, exam_id: str) -> ExamSession | None:
        with self._lock:
            return self._sessions.get(exam_id)

    def mark_expired(self, exam_id: str) -> None:
        with self._lock:
            session = self._sessions.get(exam_id)
            if session is not None and not session.submitted:
                session.status = "expired"

    def list_history(
        self,
        user_scope: str = DEFAULT_USER_SCOPE,
        limit: int = 10,
        offset: int = 0,
    ) -> dict[str, Any]:
        with self._lock:
            scoped = [
                s for s in self._sessions.values()
                if s.user_scope == user_scope
            ]
            scoped.sort(key=lambda s: s.submitted_at or s.created_at, reverse=True)
            total_count = len(scoped)
            page = scoped[offset : offset + limit]
            exams = []
            for s in page:
                summary = (s.grading_result or {}).get("summary", {})
                exams.append(
                    {
                        "exam_id": s.exam_id,
                        "status": s.status,
                        "total_questions": len(s.questions),
                        "duration_minutes": s.duration_minutes,
                        "started_at": s.created_at.isoformat(),
                        "submitted_at": s.submitted_at.isoformat() if s.submitted_at else None,
                        "submission_reason": s.submission_reason,
                        "score": summary.get("marks_obtained"),
                        "total_marks": summary.get("total_marks"),
                        "percentage": summary.get("percentage"),
                        "accuracy": summary.get("accuracy"),
                        "correct_count": summary.get("correct_answers"),
                        "incorrect_count": summary.get("incorrect_answers"),
                        "unanswered_count": summary.get("unanswered_questions"),
                    }
                )
            return {
                "user_scope": user_scope,
                "total_count": total_count,
                "limit": limit,
                "offset": offset,
                "exams": exams,
            }

    def reset_history(
        self,
        user_scope: str = DEFAULT_USER_SCOPE,
    ) -> dict[str, int]:
        with self._lock:
            target_ids = [
                eid for eid, sess in self._sessions.items()
                if sess.user_scope == user_scope
            ]
            questions_deleted = 0
            answers_deleted = 0
            for eid in target_ids:
                sess = self._sessions.pop(eid)
                questions_deleted += len(sess.questions)
                answers_deleted += len(sess.submitted_answers)
            return {
                "exams_deleted": len(target_ids),
                "questions_deleted": questions_deleted,
                "answers_deleted": answers_deleted,
            }


class SQLiteExamSessionStore(ExamSessionStore):
    """Authoritative SQLite session store persisting snapshots, answers, and results."""

    def __init__(self, db_manager: DatabaseManager) -> None:
        self._db = db_manager

    def save_session_with_connection(
        self,
        conn: sqlite3.Connection,
        session: ExamSession,
    ) -> None:
        """Persist or finalize an exam session using an caller-managed SQLite transaction."""
        existing = conn.execute(
            "SELECT status FROM exams WHERE id = ?;",
            (session.exam_id,),
        ).fetchone()

        if existing is None:
            self._insert_new_exam(conn, session)
            if session.submitted and session.grading_result is not None:
                self._finalize_exam_submission(conn, session)
        elif session.submitted and session.grading_result is not None:
            # Never overwrite or recalculate an already-submitted exam.
            if existing["status"] != "submitted":
                self._finalize_exam_submission(conn, session)
        else:
            conn.execute(
                "UPDATE exams SET status = ? WHERE id = ? AND status != 'submitted';",
                (session.status, session.exam_id),
            )

    def save_session(self, session: ExamSession) -> None:
        try:
            with self._db.transaction() as conn:
                self.save_session_with_connection(conn, session)
        except sqlite3.Error as exc:
            raise DatabaseError(f"Failed to persist examination session: {exc}") from exc

    def get_session(self, exam_id: str) -> ExamSession | None:
        try:
            with self._db.connect() as conn:
                exam_row = conn.execute(
                    "SELECT * FROM exams WHERE id = ?;",
                    (exam_id,),
                ).fetchone()
                if exam_row is None:
                    return None

                question_rows = conn.execute(
                    """
                    SELECT question_id, question_text, options_json, correct_answer,
                           explanation, topic, difficulty
                    FROM exam_questions
                    WHERE exam_id = ?
                    ORDER BY question_order ASC;
                    """,
                    (exam_id,),
                ).fetchall()

                questions = [
                    Question(
                        id=row["question_id"],
                        question=row["question_text"],
                        options=list(json.loads(row["options_json"])),
                        correct_answer=row["correct_answer"],
                        explanation=row["explanation"],
                        topic=row["topic"],
                        difficulty=row["difficulty"],
                    )
                    for row in question_rows
                ]

                is_submitted = exam_row["status"] == "submitted"
                submitted_answers: dict[str, str | None] = {}
                grading_result: dict[str, Any] | None = None

                if is_submitted:
                    answer_rows = conn.execute(
                        """
                        SELECT question_id, selected_answer, is_correct, status
                        FROM submitted_answers
                        WHERE exam_id = ?;
                        """,
                        (exam_id,),
                    ).fetchall()
                    answer_map = {row["question_id"]: row for row in answer_rows}
                    for q in questions:
                        ans_row = answer_map.get(q.id)
                        submitted_answers[q.id] = ans_row["selected_answer"] if ans_row else None

                    grading_result = self._build_grading_result_from_rows(
                        exam_row, questions, answer_map
                    )

                return ExamSession(
                    exam_id=exam_row["id"],
                    questions=questions,
                    duration_minutes=int(exam_row["duration_minutes"]),
                    created_at=datetime.fromisoformat(exam_row["started_at"]),
                    expires_at=datetime.fromisoformat(exam_row["expires_at"]),
                    mode=exam_row["mode"],
                    is_demo=bool(exam_row["is_demo"]),
                    source=exam_row["source"],
                    provider=exam_row["provider"],
                    notice=exam_row["notice"],
                    user_scope=exam_row["user_scope"],
                    status=exam_row["status"],
                    submitted=is_submitted,
                    submitted_at=(
                        datetime.fromisoformat(exam_row["submitted_at"])
                        if exam_row["submitted_at"]
                        else None
                    ),
                    submission_reason=exam_row["submission_reason"],
                    submitted_answers=submitted_answers,
                    grading_result=grading_result,
                )
        except sqlite3.Error as exc:
            raise DatabaseError(f"Failed to load examination session: {exc}") from exc

    def mark_expired(self, exam_id: str) -> None:
        try:
            with self._db.transaction() as conn:
                conn.execute(
                    "UPDATE exams SET status = 'expired' WHERE id = ? AND status = 'active';",
                    (exam_id,),
                )
        except sqlite3.Error as exc:
            raise DatabaseError(f"Failed to mark examination expired: {exc}") from exc

    def list_history(
        self,
        user_scope: str = DEFAULT_USER_SCOPE,
        limit: int = 10,
        offset: int = 0,
    ) -> dict[str, Any]:
        try:
            with self._db.connect() as conn:
                count_row = conn.execute(
                    "SELECT COUNT(*) AS total FROM exams WHERE user_scope = ?;",
                    (user_scope,),
                ).fetchone()
                total_count = int(count_row["total"]) if count_row else 0

                rows = conn.execute(
                    """
                    SELECT id, status, total_questions, duration_minutes, started_at,
                           submitted_at, submission_reason, score, total_marks,
                           percentage, accuracy, correct_count, incorrect_count,
                           unanswered_count
                    FROM exams
                    WHERE user_scope = ?
                    ORDER BY COALESCE(submitted_at, started_at) DESC
                    LIMIT ? OFFSET ?;
                    """,
                    (user_scope, limit, offset),
                ).fetchall()

                exams = [
                    {
                        "exam_id": row["id"],
                        "status": row["status"],
                        "total_questions": row["total_questions"],
                        "duration_minutes": row["duration_minutes"],
                        "started_at": row["started_at"],
                        "submitted_at": row["submitted_at"],
                        "submission_reason": row["submission_reason"],
                        "score": row["score"],
                        "total_marks": row["total_marks"],
                        "percentage": row["percentage"],
                        "accuracy": row["accuracy"],
                        "correct_count": row["correct_count"],
                        "incorrect_count": row["incorrect_count"],
                        "unanswered_count": row["unanswered_count"],
                    }
                    for row in rows
                ]
                return {
                    "user_scope": user_scope,
                    "total_count": total_count,
                    "limit": limit,
                    "offset": offset,
                    "exams": exams,
                }
        except sqlite3.Error as exc:
            raise DatabaseError(f"Failed to fetch examination history: {exc}") from exc

    def reset_history(
        self,
        user_scope: str = DEFAULT_USER_SCOPE,
    ) -> dict[str, int]:
        try:
            with self._db.transaction() as conn:
                answers_cursor = conn.execute(
                    """
                    DELETE FROM submitted_answers
                    WHERE exam_id IN (SELECT id FROM exams WHERE user_scope = ?);
                    """,
                    (user_scope,),
                )
                questions_cursor = conn.execute(
                    """
                    DELETE FROM exam_questions
                    WHERE exam_id IN (SELECT id FROM exams WHERE user_scope = ?);
                    """,
                    (user_scope,),
                )
                exams_cursor = conn.execute(
                    "DELETE FROM exams WHERE user_scope = ?;",
                    (user_scope,),
                )
                return {
                    "exams_deleted": max(0, int(exams_cursor.rowcount or 0)),
                    "questions_deleted": max(0, int(questions_cursor.rowcount or 0)),
                    "answers_deleted": max(0, int(answers_cursor.rowcount or 0)),
                }
        except sqlite3.Error as exc:
            raise DatabaseError(f"Failed to reset examination history: {exc}") from exc

    @staticmethod
    def _insert_new_exam(conn: sqlite3.Connection, session: ExamSession) -> None:
        conn.execute(
            """
            INSERT INTO exams (
                id, user_scope, status, mode, is_demo, source, provider, notice,
                total_questions, duration_minutes, started_at, expires_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            (
                session.exam_id,
                session.user_scope,
                session.status,
                session.mode,
                1 if session.is_demo else 0,
                session.source,
                session.provider,
                session.notice,
                len(session.questions),
                session.duration_minutes,
                session.created_at.isoformat(),
                session.expires_at.isoformat(),
            ),
        )

        question_params = [
            (
                session.exam_id,
                order_idx,
                q.id,
                q.question,
                json.dumps(q.options),
                q.correct_answer,
                q.explanation,
                q.topic,
                q.difficulty,
            )
            for order_idx, q in enumerate(session.questions, start=1)
        ]
        conn.executemany(
            """
            INSERT INTO exam_questions (
                exam_id, question_order, question_id, question_text, options_json,
                correct_answer, explanation, topic, difficulty
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?);
            """,
            question_params,
        )

    @staticmethod
    def _finalize_exam_submission(conn: sqlite3.Connection, session: ExamSession) -> None:
        result = session.grading_result or {}
        summary = result.get("summary", {})
        reviews = result.get("question_review", [])

        conn.execute(
            """
            UPDATE exams
            SET status = 'submitted',
                submitted_at = ?,
                submission_reason = ?,
                score = ?,
                total_marks = ?,
                percentage = ?,
                accuracy = ?,
                correct_count = ?,
                incorrect_count = ?,
                unanswered_count = ?
            WHERE id = ? AND status != 'submitted';
            """,
            (
                session.submitted_at.isoformat() if session.submitted_at else None,
                session.submission_reason,
                summary.get("marks_obtained", 0),
                summary.get("total_marks", len(session.questions)),
                summary.get("percentage", 0.0),
                summary.get("accuracy", 0.0),
                summary.get("correct_answers", 0),
                summary.get("incorrect_answers", 0),
                summary.get("unanswered_questions", 0),
                session.exam_id,
            ),
        )

        answer_params = [
            (
                session.exam_id,
                item["id"],
                item["selected_answer"],
                1 if item["is_correct"] else 0,
                item["status"],
            )
            for item in reviews
        ]
        conn.executemany(
            """
            INSERT INTO submitted_answers (
                exam_id, question_id, selected_answer, is_correct, status
            )
            VALUES (?, ?, ?, ?, ?);
            """,
            answer_params,
        )

    @staticmethod
    def _build_grading_result_from_rows(
        exam_row: sqlite3.Row,
        questions: list[Question],
        answer_map: dict[str, sqlite3.Row],
    ) -> dict[str, Any]:
        """Reconstruct the full Stage 5 grading payload from persisted SQLite rows."""
        question_reviews: list[dict[str, Any]] = []
        topic_stats: dict[str, dict[str, int]] = {}

        for index, question in enumerate(questions, start=1):
            ans_row = answer_map.get(question.id)
            selected_answer = ans_row["selected_answer"] if ans_row else None
            status = ans_row["status"] if ans_row else "unanswered"
            is_correct = bool(ans_row["is_correct"]) if ans_row else False

            if question.topic not in topic_stats:
                topic_stats[question.topic] = {
                    "total_questions": 0,
                    "correct_answers": 0,
                    "incorrect_answers": 0,
                    "unanswered_questions": 0,
                }
            entry = topic_stats[question.topic]
            entry["total_questions"] += 1
            if status == "correct":
                entry["correct_answers"] += 1
            elif status == "incorrect":
                entry["incorrect_answers"] += 1
            else:
                entry["unanswered_questions"] += 1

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

        topic_analysis = []
        for topic_name, counts in topic_stats.items():
            total_q = counts["total_questions"]
            correct_q = counts["correct_answers"]
            topic_accuracy = round((correct_q / total_q) * 100, 2) if total_q > 0 else 0.0
            topic_analysis.append(
                {
                    "topic": topic_name,
                    "total_questions": total_q,
                    "correct_answers": correct_q,
                    "incorrect_answers": counts["incorrect_answers"],
                    "unanswered_questions": counts["unanswered_questions"],
                    "accuracy": topic_accuracy,
                }
            )

        correct_count = int(exam_row["correct_count"] or 0)
        incorrect_count = int(exam_row["incorrect_count"] or 0)
        unanswered_count = int(exam_row["unanswered_count"] or 0)

        return {
            "success": True,
            "exam_id": exam_row["id"],
            "mode": exam_row["mode"],
            "is_demo": bool(exam_row["is_demo"]),
            "submission_reason": exam_row["submission_reason"],
            "submitted_at": exam_row["submitted_at"],
            "duplicate_submission": False,
            "message": "Examination graded successfully.",
            "summary": {
                "total_questions": int(exam_row["total_questions"]),
                "correct_answers": correct_count,
                "incorrect_answers": incorrect_count,
                "unanswered_questions": unanswered_count,
                "attempted_questions": correct_count + incorrect_count,
                "total_marks": int(exam_row["total_marks"] or exam_row["total_questions"]),
                "marks_obtained": int(exam_row["score"] or 0),
                "percentage": float(exam_row["percentage"] or 0.0),
                "accuracy": float(exam_row["accuracy"] or 0.0),
            },
            "topic_analysis": topic_analysis,
            "question_review": question_reviews,
        }
