"""Backend performance analytics module for ExamForge AI (Stage 6).

Computes overall KPIs, chronological score trends, and topic-wise strengths
and weaknesses directly from persisted SQLite examination records.
"""

import logging
import sqlite3
from typing import Any

from backend.database import DEFAULT_USER_SCOPE, DatabaseError, DatabaseManager
from backend.topic_organisation import TopicOrganisationStore, resolve_topic_label

logger = logging.getLogger("examforge.analytics")


class AnalyticsService:
    """Queries persisted exam data to compute user-scoped performance analytics."""

    def __init__(
        self,
        db_manager: DatabaseManager,
        topic_store: TopicOrganisationStore | None = None,
    ) -> None:
        self._db = db_manager
        self._topic_store = topic_store

    def get_available_raw_topics(
        self,
        user_scope: str = DEFAULT_USER_SCOPE,
    ) -> list[str]:
        """Return distinct raw topic labels present across persisted submitted exams."""
        try:
            with self._db.connect() as conn:
                rows = conn.execute(
                    """
                    SELECT DISTINCT eq.topic AS topic
                    FROM exam_questions eq
                    INNER JOIN exams e ON e.id = eq.exam_id
                    WHERE e.user_scope = ? AND e.status = 'submitted'
                    ORDER BY eq.topic ASC;
                    """,
                    (user_scope,),
                ).fetchall()
            return [str(row["topic"]) for row in rows if row["topic"]]
        except sqlite3.Error as exc:
            logger.exception("Failed to list raw topics for scope '%s'", user_scope)
            raise DatabaseError(f"Failed to retrieve exam topics: {exc}") from exc

    @staticmethod
    def _apply_topic_organisation(
        raw_topics_stats: list[dict[str, Any]],
        mappings: dict[str, str],
        hidden_topics: set[str] | None = None,
        exam_ids_by_raw_topic: dict[str, set[str]] | None = None,
    ) -> list[dict[str, Any]]:
        hidden = hidden_topics or set()
        exam_id_map = exam_ids_by_raw_topic or {}
        grouped: dict[str, dict[str, Any]] = {}

        for item in raw_topics_stats:
            raw_name = str(item["topic"])
            if raw_name in hidden:
                continue
            organized_name = resolve_topic_label(raw_name, mappings)
            if organized_name in hidden:
                continue

            bucket = grouped.get(organized_name)
            if bucket is None:
                bucket = {
                    "topic": organized_name,
                    "total_questions": 0,
                    "attempted_questions": 0,
                    "correct_answers": 0,
                    "incorrect_answers": 0,
                    "unanswered_questions": 0,
                    "source_topics": [],
                    "_exam_ids": set(),
                }
                grouped[organized_name] = bucket

            bucket["total_questions"] += int(item["total_questions"])
            bucket["attempted_questions"] += int(item["attempted_questions"])
            bucket["correct_answers"] += int(item["correct_answers"])
            bucket["incorrect_answers"] += int(item["incorrect_answers"])
            bucket["unanswered_questions"] += int(item["unanswered_questions"])
            bucket["_exam_ids"].update(exam_id_map.get(raw_name, set()))
            if raw_name not in bucket["source_topics"]:
                bucket["source_topics"].append(raw_name)

        organized_list: list[dict[str, Any]] = []
        for bucket in grouped.values():
            attempted = bucket["attempted_questions"]
            correct = bucket["correct_answers"]
            bucket["accuracy"] = (
                round((correct / attempted) * 100.0, 2) if attempted > 0 else 0.0
            )
            bucket["exam_count"] = len(bucket.pop("_exam_ids"))
            bucket["source_topics"].sort()
            organized_list.append(bucket)

        organized_list.sort(key=lambda entry: entry["topic"].casefold())
        return organized_list

    def search_topics(
        self,
        query: str,
        user_scope: str = DEFAULT_USER_SCOPE,
    ) -> list[dict[str, Any]]:
        """Search active organised topics by keyword; returns empty list for blank queries."""
        needle = (query or "").strip().casefold()
        if not needle:
            return []

        analytics = self.get_performance_analytics(user_scope=user_scope)
        topics = analytics.get("topic_analysis", [])
        return [
            item
            for item in topics
            if needle in str(item.get("topic", "")).casefold()
            or any(needle in src.casefold() for src in item.get("source_topics", []))
        ]

    def get_performance_analytics(
        self,
        user_scope: str = DEFAULT_USER_SCOPE,
        trend_limit: int = 20,
    ) -> dict[str, Any]:
        """Compute overview metrics, trends, and topic breakdown from SQLite."""
        try:
            with self._db.connect() as conn:
                overview = self._query_overview(conn, user_scope)
                trends = self._query_trends(conn, user_scope, trend_limit)
                raw_topic_analysis = self._query_topic_analysis(conn, user_scope)
                exam_ids_by_raw_topic = self._query_exam_ids_by_topic(conn, user_scope)

            if self._topic_store is not None:
                mappings, hidden_topics = self._topic_store.get_scope_state(user_scope=user_scope)
            else:
                mappings, hidden_topics = {}, set()

            topic_analysis = self._apply_topic_organisation(
                raw_topic_analysis,
                mappings=mappings,
                hidden_topics=hidden_topics,
                exam_ids_by_raw_topic=exam_ids_by_raw_topic,
            )
            raw_topics = sorted({str(item["topic"]) for item in raw_topic_analysis})

            attempted_topics = [
                item for item in topic_analysis if item["attempted_questions"] > 0
            ]
            strongest_topics = sorted(
                attempted_topics,
                key=lambda t: (-t["accuracy"], -t["attempted_questions"], t["topic"]),
            )[:3]
            weakest_topics = sorted(
                attempted_topics,
                key=lambda t: (t["accuracy"], -t["attempted_questions"], t["topic"]),
            )[:3]

            return {
                "success": True,
                "user_scope": user_scope,
                "overview": overview,
                "trends": trends,
                "topic_analysis": topic_analysis,
                "strongest_topics": strongest_topics,
                "weakest_topics": weakest_topics,
                "raw_topics": raw_topics,
                "topic_mappings": mappings,
                "hidden_topics": sorted(hidden_topics),
            }
        except sqlite3.Error as exc:
            logger.exception("Failed to compute performance analytics for scope '%s'", user_scope)
            raise DatabaseError(f"Failed to compute performance analytics: {exc}") from exc

    @staticmethod
    def _query_overview(conn: sqlite3.Connection, user_scope: str) -> dict[str, Any]:
        row = conn.execute(
            """
            SELECT
                COUNT(*) AS exams_completed,
                COALESCE(AVG(score), 0.0) AS average_score,
                COALESCE(MAX(score), 0) AS highest_score,
                COALESCE(AVG(percentage), 0.0) AS average_percentage,
                COALESCE(SUM(total_questions), 0) AS total_questions_seen,
                COALESCE(SUM(correct_count), 0) AS total_correct,
                COALESCE(SUM(incorrect_count), 0) AS total_incorrect,
                COALESCE(SUM(unanswered_count), 0) AS total_unanswered
            FROM exams
            WHERE user_scope = ? AND status = 'submitted';
            """,
            (user_scope,),
        ).fetchone()

        exams_completed = int(row["exams_completed"] or 0)
        total_correct = int(row["total_correct"] or 0)
        total_incorrect = int(row["total_incorrect"] or 0)
        total_unanswered = int(row["total_unanswered"] or 0)
        total_questions_attempted = total_correct + total_incorrect
        overall_accuracy = (
            round((total_correct / total_questions_attempted) * 100.0, 2)
            if total_questions_attempted > 0
            else 0.0
        )

        return {
            "exams_completed": exams_completed,
            "average_score": round(float(row["average_score"] or 0.0), 2),
            "highest_score": int(row["highest_score"] or 0),
            "average_percentage": round(float(row["average_percentage"] or 0.0), 2),
            "overall_accuracy": overall_accuracy,
            "total_questions_seen": int(row["total_questions_seen"] or 0),
            "total_questions_attempted": total_questions_attempted,
            "total_correct": total_correct,
            "total_incorrect": total_incorrect,
            "total_unanswered": total_unanswered,
        }

    @staticmethod
    def _query_trends(
        conn: sqlite3.Connection,
        user_scope: str,
        trend_limit: int,
    ) -> list[dict[str, Any]]:
        rows = conn.execute(
            """
            SELECT id, submitted_at, score, total_marks, percentage, accuracy, total_questions
            FROM (
                SELECT id, submitted_at, started_at, score, total_marks,
                       percentage, accuracy, total_questions
                FROM exams
                WHERE user_scope = ? AND status = 'submitted'
                ORDER BY COALESCE(submitted_at, started_at) DESC
                LIMIT ?
            )
            ORDER BY COALESCE(submitted_at, started_at) ASC;
            """,
            (user_scope, trend_limit),
        ).fetchall()

        return [
            {
                "exam_id": row["id"],
                "exam_number": idx,
                "submitted_at": row["submitted_at"],
                "score": int(row["score"] or 0),
                "total_marks": int(row["total_marks"] or row["total_questions"] or 0),
                "percentage": float(row["percentage"] or 0.0),
                "accuracy": float(row["accuracy"] or 0.0),
                "total_questions": int(row["total_questions"] or 0),
            }
            for idx, row in enumerate(rows, start=1)
        ]

    @staticmethod
    def _query_topic_analysis(
        conn: sqlite3.Connection,
        user_scope: str,
    ) -> list[dict[str, Any]]:
        rows = conn.execute(
            """
            SELECT
                eq.topic AS topic,
                COUNT(*) AS total_questions,
                COALESCE(SUM(CASE WHEN sa.status IN ('correct', 'incorrect') THEN 1 ELSE 0 END), 0)
                    AS attempted_questions,
                COALESCE(SUM(CASE WHEN sa.status = 'correct' THEN 1 ELSE 0 END), 0)
                    AS correct_answers,
                COALESCE(SUM(CASE WHEN sa.status = 'incorrect' THEN 1 ELSE 0 END), 0)
                    AS incorrect_answers,
                COALESCE(SUM(CASE WHEN sa.status = 'unanswered' THEN 1 ELSE 0 END), 0)
                    AS unanswered_questions
            FROM exam_questions eq
            INNER JOIN exams e
                ON e.id = eq.exam_id
            LEFT JOIN submitted_answers sa
                ON sa.exam_id = eq.exam_id AND sa.question_id = eq.question_id
            WHERE e.user_scope = ? AND e.status = 'submitted'
            GROUP BY eq.topic
            ORDER BY eq.topic ASC;
            """,
            (user_scope,),
        ).fetchall()

        analysis: list[dict[str, Any]] = []
        for row in rows:
            attempted = int(row["attempted_questions"] or 0)
            correct = int(row["correct_answers"] or 0)
            accuracy = round((correct / attempted) * 100.0, 2) if attempted > 0 else 0.0
            analysis.append(
                {
                    "topic": row["topic"],
                    "total_questions": int(row["total_questions"] or 0),
                    "attempted_questions": attempted,
                    "correct_answers": correct,
                    "incorrect_answers": int(row["incorrect_answers"] or 0),
                    "unanswered_questions": int(row["unanswered_questions"] or 0),
                    "accuracy": accuracy,
                }
            )
        return analysis

    @staticmethod
    def _query_exam_ids_by_topic(
        conn: sqlite3.Connection,
        user_scope: str,
    ) -> dict[str, set[str]]:
        rows = conn.execute(
            """
            SELECT DISTINCT eq.topic AS topic, eq.exam_id AS exam_id
            FROM exam_questions eq
            INNER JOIN exams e ON e.id = eq.exam_id
            WHERE e.user_scope = ? AND e.status = 'submitted';
            """,
            (user_scope,),
        ).fetchall()
        result: dict[str, set[str]] = {}
        for row in rows:
            topic_name = str(row["topic"])
            result.setdefault(topic_name, set()).add(str(row["exam_id"]))
        return result
