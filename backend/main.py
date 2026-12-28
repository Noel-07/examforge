"""ExamForge AI backend entry point.

Provides:
- Health check endpoint (`GET /api/health`)
- PDF upload and text extraction endpoint (`POST /api/upload`)
- Demo question endpoint (`GET /api/questions/demo`)
- Exam lifecycle, SQLite persistence, and history (`POST /api/exams/start`,
  `POST /api/exams/submit`, `GET /api/exams/history`, `GET /api/exams/history/{exam_id}`,
  `GET /api/exams/{exam_id}/recover`)
- Performance analytics (`GET /api/analytics`)
- Static file serving for the frontend homepage (`GET /`, `/css/*`, `/js/*`)
"""

from contextlib import asynccontextmanager
import logging
from pathlib import Path
from typing import Any, AsyncIterator

from fastapi import FastAPI, File, HTTPException, Query, Response, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from backend.ai_question_service import AIQuestionService
from backend.analytics import AnalyticsService
from backend.batch_question_service import BatchQuestionService
from backend.database import DEFAULT_DB_PATH, DatabaseError, DatabaseManager
from backend.document_models import DocumentProcessingError
from backend.document_processor import (
    build_upload_response_payload,
    process_uploaded_document,
)
from backend.exam_store import SQLiteExamSessionStore
from backend.grading_engine import ExamGradingError, ExamService
from backend.job_manager import (
    ExamJobManager,
    OPTIMIZED_AI_JOB_BATCH_SIZE,
    OPTIMIZED_AI_PARALLEL_BATCHES,
)
from backend.job_store import JobStoreError, SQLiteJobStore
from backend.pdf_processor import PDFProcessingError
from backend.question_engine import (
    DEFAULT_QUESTION_COUNT,
    QuestionEngine,
    QuestionEngineError,
)
from backend.topic_organisation import TopicOrganisationError, TopicOrganisationStore
from backend.upload_store import InMemoryUploadStore, UploadStoreError

logger = logging.getLogger("examforge.api")

# Resolve paths relative to this file so the app works from any working directory.
BACKEND_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = BACKEND_DIR.parent
FRONTEND_DIR = PROJECT_ROOT / "frontend"
INDEX_FILE = FRONTEND_DIR / "index.html"


class ExamStartRequest(BaseModel):
    """Request payload for starting a new timed examination session."""

    model_config = ConfigDict(extra="forbid")

    question_count: int = Field(default=DEFAULT_QUESTION_COUNT)
    duration_minutes: int = Field(default=10)
    provider_mode: str = Field(default="demo")
    upload_id: str | None = Field(default=None)
    difficulty: str | None = Field(default="mixed")
    request_id: str | None = Field(default=None)


class ExamJobCreateRequest(BaseModel):
    """Request payload for queuing a background batched AI examination job."""

    model_config = ConfigDict(extra="forbid")

    upload_id: str
    question_count: int = Field(default=DEFAULT_QUESTION_COUNT)
    duration_minutes: int = Field(default=10)
    difficulty: str | None = Field(default="mixed")
    batch_size: int | None = Field(default=None)
    request_id: str | None = Field(default=None)


class ExamSubmitRequest(BaseModel):
    """Request payload for submitting answers to an active examination."""

    exam_id: str
    answers: dict[str, Any] = Field(default_factory=dict)
    submission_reason: str = Field(default="manual")


class TopicRenameRequest(BaseModel):
    """Request payload for renaming a topic label in analytics."""

    model_config = ConfigDict(extra="forbid")

    source_topic: str
    target_topic: str


class TopicMergeRequest(BaseModel):
    """Request payload for merging multiple topics into one label."""

    model_config = ConfigDict(extra="forbid")

    source_topics: list[str]
    target_topic: str


def register_static_assets(application: FastAPI) -> None:
    """Mount frontend CSS and JavaScript directories if they exist."""
    css_dir = FRONTEND_DIR / "css"
    js_dir = FRONTEND_DIR / "js"

    if css_dir.is_dir():
        application.mount("/css", StaticFiles(directory=css_dir), name="css")
    if js_dir.is_dir():
        application.mount("/js", StaticFiles(directory=js_dir), name="js")


def create_app(
    db_path: Path | str | None = None,
    ai_question_service: AIQuestionService | None = None,
    upload_store: InMemoryUploadStore | None = None,
    topic_store: TopicOrganisationStore | None = None,
    batch_question_service: BatchQuestionService | None = None,
    job_manager: ExamJobManager | None = None,
) -> FastAPI:
    """Create and configure the FastAPI application instance."""
    resolved_db_path = Path(db_path).resolve() if db_path is not None else DEFAULT_DB_PATH
    if topic_store is not None:
        resolved_topic_store = topic_store
    elif db_path is not None:
        resolved_topic_store = TopicOrganisationStore(
            storage_path=resolved_db_path.parent / f"{resolved_db_path.stem}_topic_mappings.json"
        )
    else:
        resolved_topic_store = TopicOrganisationStore()

    db_manager = DatabaseManager(db_path=resolved_db_path)
    db_manager.initialize()

    demo_question_engine = QuestionEngine()
    resolved_upload_store = upload_store or InMemoryUploadStore()
    resolved_ai_service = ai_question_service or AIQuestionService()
    session_store = SQLiteExamSessionStore(db_manager=db_manager)
    exam_service = ExamService(
        question_engine=demo_question_engine,
        session_store=session_store,
        ai_question_service=resolved_ai_service,
        upload_store=resolved_upload_store,
    )
    job_store = SQLiteJobStore(db_manager=db_manager)
    resolved_batch_service = batch_question_service or BatchQuestionService(
        ai_service=resolved_ai_service,
        default_batch_size=OPTIMIZED_AI_JOB_BATCH_SIZE,
        max_parallel_batches=OPTIMIZED_AI_PARALLEL_BATCHES,
    )
    resolved_job_manager = job_manager or ExamJobManager(
        job_store=job_store,
        exam_service=exam_service,
        ai_question_service=resolved_ai_service,
        upload_store=resolved_upload_store,
        batch_question_service=resolved_batch_service,
    )
    resolved_job_manager.reconcile_on_startup()
    analytics_service = AnalyticsService(
        db_manager=db_manager,
        topic_store=resolved_topic_store,
    )

    @asynccontextmanager
    async def lifespan(_application: FastAPI) -> AsyncIterator[None]:
        db_manager.initialize()
        resolved_job_manager.reconcile_on_startup()
        try:
            yield
        finally:
            resolved_job_manager.shutdown(wait=False)
            provider = getattr(resolved_ai_service, "_provider", None)
            if provider is not None and hasattr(provider, "close"):
                provider.close()

    application = FastAPI(
        title="ExamForge AI",
        description="Backend API and web server for ExamForge AI.",
        version="0.8.3",
        lifespan=lifespan,
    )

    register_static_assets(application)

    application.state.db_manager = db_manager
    application.state.upload_store = resolved_upload_store
    application.state.topic_store = resolved_topic_store
    application.state.ai_question_service = resolved_ai_service
    application.state.exam_service = exam_service
    application.state.job_store = job_store
    application.state.batch_question_service = resolved_batch_service
    application.state.job_manager = resolved_job_manager
    application.state.analytics_service = analytics_service

    @application.get("/api/health", tags=["Health"])
    def health_check() -> dict[str, str]:
        """Confirm that the FastAPI backend is running."""
        return {
            "status": "ok",
            "service": "ExamForge AI",
            "stage": "Stage 6 - Database Persistence & Performance Analytics",
            "message": "ExamForge AI backend is running.",
        }

    @application.post("/api/upload", tags=["Documents"])
    async def upload_document(file: UploadFile = File(...)) -> dict[str, Any]:
        """Receive a supported study document (PDF, DOCX, PPTX, TXT), extract text, and retain StudyMaterial."""
        try:
            material = await process_uploaded_document(file)
            if material.extraction_status in {"success", "partial"} and material.character_count > 0:
                stored_record = resolved_upload_store.save_upload(material)
                return build_upload_response_payload(
                    material,
                    upload_id=stored_record.upload_id,
                    upload_expires_at=stored_record.expires_at.isoformat(),
                )

            return build_upload_response_payload(
                material,
                upload_id=None,
                upload_expires_at=None,
            )
        except (DocumentProcessingError, PDFProcessingError, UploadStoreError) as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail=exc.message,
            ) from exc

    @application.get("/api/questions/demo", tags=["Questions"])
    def get_demo_questions(
        count: int = Query(
            default=DEFAULT_QUESTION_COUNT,
            description="Number of demo MCQ questions to retrieve.",
        ),
    ) -> dict[str, object]:
        """Return validated sample MCQs without exposing answer keys."""
        try:
            batch = demo_question_engine.generate(count=count)
            return batch.to_public_dict()
        except QuestionEngineError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail=exc.message,
            ) from exc

    @application.post("/api/exams/start", tags=["Exams"])
    def start_exam(payload: ExamStartRequest) -> dict[str, Any]:
        """Create an authoritative exam session and return client-safe questions."""
        try:
            return exam_service.start_exam(
                question_count=payload.question_count,
                duration_minutes=payload.duration_minutes,
                provider_mode=payload.provider_mode,
                upload_id=payload.upload_id,
                difficulty=payload.difficulty,
                request_id=payload.request_id,
            )
        except DatabaseError as exc:
            logger.error("Database error in /api/exams/start: %s", exc.message)
            raise HTTPException(
                status_code=exc.status_code,
                detail=exc.message,
            ) from exc
        except (UploadStoreError, QuestionEngineError, ExamGradingError) as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail=exc.message,
            ) from exc

    @application.post("/api/exams/jobs", status_code=202, tags=["Exams"])
    def create_ai_exam_job(payload: ExamJobCreateRequest) -> dict[str, Any]:
        """Queue a background batched AI examination generation job."""
        try:
            return resolved_job_manager.submit_ai_exam_job(
                upload_id=payload.upload_id,
                question_count=payload.question_count,
                duration_minutes=payload.duration_minutes,
                difficulty=payload.difficulty,
                batch_size=payload.batch_size,
                request_id=payload.request_id,
            )
        except DatabaseError as exc:
            logger.error("Database error in POST /api/exams/jobs: %s", exc.message)
            raise HTTPException(
                status_code=exc.status_code,
                detail=exc.message,
            ) from exc
        except (UploadStoreError, QuestionEngineError, ExamGradingError, JobStoreError) as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail=exc.message,
            ) from exc

    @application.get("/api/exams/jobs/{job_id}", tags=["Exams"])
    def get_ai_exam_job_status(job_id: str, response: Response) -> dict[str, Any]:
        """Retrieve client-safe progress for a background AI examination generation job."""
        response.headers["Cache-Control"] = "no-store"
        try:
            return resolved_job_manager.get_job_status(job_id=job_id)
        except DatabaseError as exc:
            logger.error("Database error in GET /api/exams/jobs/%s: %s", job_id, exc.message)
            raise HTTPException(
                status_code=exc.status_code,
                detail=exc.message,
            ) from exc
        except JobStoreError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail=exc.message,
            ) from exc

    @application.post("/api/exams/jobs/{job_id}/cancel", tags=["Exams"])
    def cancel_ai_exam_job(job_id: str) -> dict[str, Any]:
        """Cancel a queued or processing background AI examination generation job."""
        try:
            return resolved_job_manager.cancel_job(job_id=job_id)
        except DatabaseError as exc:
            logger.error("Database error in POST /api/exams/jobs/%s/cancel: %s", job_id, exc.message)
            raise HTTPException(
                status_code=exc.status_code,
                detail=exc.message,
            ) from exc
        except JobStoreError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail=exc.message,
            ) from exc

    @application.post("/api/exams/submit", tags=["Exams"])
    def submit_exam(payload: ExamSubmitRequest) -> dict[str, Any]:
        """Validate, grade, and return results for an examination submission."""
        try:
            return exam_service.submit_exam(
                exam_id=payload.exam_id,
                submitted_answers=payload.answers,
                submission_reason=payload.submission_reason,
            )
        except DatabaseError as exc:
            logger.error("Database error in /api/exams/submit: %s", exc.message)
            raise HTTPException(
                status_code=exc.status_code,
                detail=exc.message,
            ) from exc
        except ExamGradingError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail=exc.message,
            ) from exc

    @application.get("/api/exams/history", tags=["Exams"])
    def list_exam_history(
        limit: int = Query(default=10, description="Maximum history items to return (1-50)."),
        offset: int = Query(default=0, description="Pagination offset."),
    ) -> dict[str, Any]:
        """Return paginated historical examination summaries."""
        try:
            return exam_service.get_exam_history(limit=limit, offset=offset)
        except DatabaseError as exc:
            logger.error("Database error in /api/exams/history: %s", exc.message)
            raise HTTPException(
                status_code=exc.status_code,
                detail=exc.message,
            ) from exc
        except ExamGradingError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail=exc.message,
            ) from exc

    @application.delete("/api/exams/history", tags=["Exams"])
    def reset_exam_history() -> dict[str, Any]:
        """Permanently delete all exam history and performance records for the user scope."""
        try:
            return exam_service.reset_exam_history()
        except DatabaseError as exc:
            logger.error("Database error in DELETE /api/exams/history: %s", exc.message)
            raise HTTPException(
                status_code=exc.status_code,
                detail=exc.message,
            ) from exc

    @application.get("/api/exams/history/{exam_id}", tags=["Exams"])
    def get_exam_history_detail(exam_id: str) -> dict[str, Any]:
        """Retrieve a submitted examination's persisted summary and review."""
        try:
            return exam_service.get_historical_result(exam_id=exam_id)
        except DatabaseError as exc:
            logger.error("Database error in /api/exams/history/%s: %s", exam_id, exc.message)
            raise HTTPException(
                status_code=exc.status_code,
                detail=exc.message,
            ) from exc
        except ExamGradingError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail=exc.message,
            ) from exc

    @application.get("/api/exams/{exam_id}/recover", tags=["Exams"])
    def recover_exam(exam_id: str) -> dict[str, Any]:
        """Recover an active, non-expired examination without exposing answer keys."""
        try:
            return exam_service.recover_active_exam(exam_id=exam_id)
        except DatabaseError as exc:
            logger.error("Database error in /api/exams/%s/recover: %s", exam_id, exc.message)
            raise HTTPException(
                status_code=exc.status_code,
                detail=exc.message,
            ) from exc
        except ExamGradingError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail=exc.message,
            ) from exc

    @application.get("/api/analytics", tags=["Analytics"])
    def get_analytics() -> dict[str, Any]:
        """Return aggregated performance metrics, trends, and topic analysis."""
        try:
            return analytics_service.get_performance_analytics()
        except DatabaseError as exc:
            logger.error("Database error in /api/analytics: %s", exc.message)
            raise HTTPException(
                status_code=exc.status_code,
                detail=exc.message,
            ) from exc
        except TopicOrganisationError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail=exc.message,
            ) from exc

    @application.put("/api/analytics/topics/rename", tags=["Analytics"])
    def rename_analytics_topic(payload: TopicRenameRequest) -> dict[str, Any]:
        """Rename a topic label in analytics while preserving original exam snapshots."""
        try:
            raw_topics = analytics_service.get_available_raw_topics()
            resolved_topic_store.rename_topic(
                source_topic=payload.source_topic,
                target_topic=payload.target_topic,
                available_raw_topics=raw_topics,
            )
            analytics = analytics_service.get_performance_analytics()
            return {
                **analytics,
                "message": f"Renamed topic '{payload.source_topic}' to '{payload.target_topic}'.",
            }
        except DatabaseError as exc:
            logger.error("Database error in PUT /api/analytics/topics/rename: %s", exc.message)
            raise HTTPException(
                status_code=exc.status_code,
                detail=exc.message,
            ) from exc
        except TopicOrganisationError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail=exc.message,
            ) from exc

    @application.post("/api/analytics/topics/merge", tags=["Analytics"])
    def merge_analytics_topics(payload: TopicMergeRequest) -> dict[str, Any]:
        """Merge multiple topic labels into a single target label for analytics."""
        try:
            raw_topics = analytics_service.get_available_raw_topics()
            resolved_topic_store.merge_topics(
                source_topics=payload.source_topics,
                target_topic=payload.target_topic,
                available_raw_topics=raw_topics,
            )
            analytics = analytics_service.get_performance_analytics()
            return {
                **analytics,
                "message": (
                    f"Merged {len(payload.source_topics)} topic(s) into '{payload.target_topic}'."
                ),
            }
        except DatabaseError as exc:
            logger.error("Database error in POST /api/analytics/topics/merge: %s", exc.message)
            raise HTTPException(
                status_code=exc.status_code,
                detail=exc.message,
            ) from exc
        except TopicOrganisationError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail=exc.message,
            ) from exc

    @application.get("/api/analytics/topics/search", tags=["Analytics"])
    def search_analytics_topics(
        q: str = Query(default="", description="Keyword to search active topics."),
    ) -> dict[str, Any]:
        """Search visible organised topics by keyword (returns empty for blank queries)."""
        try:
            matches = analytics_service.search_topics(query=q)
            return {
                "success": True,
                "query": q.strip(),
                "topics": matches,
            }
        except DatabaseError as exc:
            logger.error("Database error in GET /api/analytics/topics/search: %s", exc.message)
            raise HTTPException(
                status_code=exc.status_code,
                detail=exc.message,
            ) from exc
        except TopicOrganisationError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail=exc.message,
            ) from exc

    @application.delete("/api/analytics/topics", tags=["Analytics"])
    def delete_analytics_topic(
        topic: str = Query(..., description="Organised topic label to delete from dashboard."),
    ) -> dict[str, Any]:
        """Remove a topic from the user's organised dashboard without deleting exam data."""
        try:
            raw_topics = analytics_service.get_available_raw_topics()
            deletion_info = resolved_topic_store.delete_topic(
                topic_name=topic,
                available_raw_topics=raw_topics,
            )
            analytics = analytics_service.get_performance_analytics()
            return {
                **analytics,
                "deleted_topic": deletion_info["deleted_topic"],
                "message": (
                    f"Removed topic '{deletion_info['deleted_topic']}' from your topic dashboard. "
                    "Historical exam records remain preserved."
                ),
            }
        except DatabaseError as exc:
            logger.error("Database error in DELETE /api/analytics/topics: %s", exc.message)
            raise HTTPException(
                status_code=exc.status_code,
                detail=exc.message,
            ) from exc
        except TopicOrganisationError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail=exc.message,
            ) from exc

    @application.delete("/api/analytics/topics/mappings", tags=["Analytics"])
    def reset_analytics_topic_mappings() -> dict[str, Any]:
        """Restore original topic labels in analytics."""
        try:
            resolved_topic_store.reset_mappings()
            analytics = analytics_service.get_performance_analytics()
            return {
                **analytics,
                "message": "Restored original topic labels.",
            }
        except DatabaseError as exc:
            logger.error("Database error in DELETE /api/analytics/topics/mappings: %s", exc.message)
            raise HTTPException(
                status_code=exc.status_code,
                detail=exc.message,
            ) from exc
        except TopicOrganisationError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail=exc.message,
            ) from exc

    @application.get("/", include_in_schema=False)
    def serve_homepage() -> FileResponse:
        """Serve the ExamForge AI frontend homepage."""
        if not INDEX_FILE.is_file():
            raise HTTPException(
                status_code=404,
                detail="Frontend homepage (frontend/index.html) was not found.",
            )
        return FileResponse(INDEX_FILE)

    return application


app = create_app()
