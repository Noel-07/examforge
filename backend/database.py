"""SQLite database management and schema initialization for ExamForge AI (Stage 6).

Stores database files at one consistent absolute path outside the served frontend
directory (`<project_root>/data/examforge.db`), enforces foreign keys and
parameterized SQL, and wraps multi-table mutations in explicit transactions.
"""

from contextlib import contextmanager
import logging
from pathlib import Path
import sqlite3
from threading import Lock
from typing import Iterator

logger = logging.getLogger("examforge.database")

BACKEND_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = BACKEND_DIR.parent
DEFAULT_DB_PATH = (PROJECT_ROOT / "data" / "examforge.db").resolve()
DEFAULT_USER_SCOPE = "local_demo_user"
REQUIRED_TABLES = (
    "exams",
    "exam_questions",
    "submitted_answers",
    "exam_generation_jobs",
    "exam_generation_batches",
)


class DatabaseError(Exception):
    """Error raised when a SQLite operation fails unexpectedly."""

    def __init__(self, message: str = "Database operation failed.", status_code: int = 500) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS exams (
    id TEXT PRIMARY KEY,
    user_scope TEXT NOT NULL DEFAULT 'local_demo_user',
    status TEXT NOT NULL CHECK(status IN ('active', 'submitted', 'expired')),
    mode TEXT NOT NULL,
    is_demo INTEGER NOT NULL CHECK(is_demo IN (0, 1)),
    source TEXT NOT NULL,
    provider TEXT NOT NULL,
    notice TEXT NOT NULL,
    total_questions INTEGER NOT NULL CHECK(total_questions >= 0),
    duration_minutes INTEGER NOT NULL CHECK(duration_minutes >= 1),
    started_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    submitted_at TEXT,
    submission_reason TEXT,
    score INTEGER,
    total_marks INTEGER,
    percentage REAL,
    accuracy REAL,
    correct_count INTEGER,
    incorrect_count INTEGER,
    unanswered_count INTEGER
);

CREATE TABLE IF NOT EXISTS exam_questions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    exam_id TEXT NOT NULL,
    question_order INTEGER NOT NULL,
    question_id TEXT NOT NULL,
    question_text TEXT NOT NULL,
    options_json TEXT NOT NULL,
    correct_answer TEXT NOT NULL,
    explanation TEXT NOT NULL,
    topic TEXT NOT NULL,
    difficulty TEXT NOT NULL,
    FOREIGN KEY (exam_id) REFERENCES exams(id) ON DELETE CASCADE,
    UNIQUE (exam_id, question_id)
);

CREATE TABLE IF NOT EXISTS submitted_answers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    exam_id TEXT NOT NULL,
    question_id TEXT NOT NULL,
    selected_answer TEXT,
    is_correct INTEGER NOT NULL CHECK(is_correct IN (0, 1)),
    status TEXT NOT NULL CHECK(status IN ('correct', 'incorrect', 'unanswered')),
    FOREIGN KEY (exam_id) REFERENCES exams(id) ON DELETE CASCADE,
    UNIQUE (exam_id, question_id)
);

CREATE INDEX IF NOT EXISTS idx_exams_scope_status_time
    ON exams(user_scope, status, submitted_at DESC, started_at DESC);

CREATE INDEX IF NOT EXISTS idx_exam_questions_exam_order
    ON exam_questions(exam_id, question_order);

CREATE INDEX IF NOT EXISTS idx_submitted_answers_exam_qid
    ON submitted_answers(exam_id, question_id);

CREATE TABLE IF NOT EXISTS exam_generation_jobs (
    id TEXT PRIMARY KEY,
    user_scope TEXT NOT NULL DEFAULT 'local_demo_user',
    request_id TEXT,
    upload_id TEXT NOT NULL,
    difficulty TEXT NOT NULL,
    duration_minutes INTEGER NOT NULL CHECK(duration_minutes >= 1),
    batch_size INTEGER NOT NULL CHECK(batch_size >= 1),
    status TEXT NOT NULL CHECK(status IN ('queued', 'processing', 'completed', 'failed', 'cancelled')),
    cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK(cancel_requested IN (0, 1)),
    total_questions INTEGER NOT NULL CHECK(total_questions >= 1),
    generated_questions INTEGER NOT NULL DEFAULT 0 CHECK(generated_questions >= 0),
    total_batches INTEGER NOT NULL CHECK(total_batches >= 1),
    completed_batches INTEGER NOT NULL DEFAULT 0 CHECK(completed_batches >= 0),
    failed_batches INTEGER NOT NULL DEFAULT 0 CHECK(failed_batches >= 0),
    exam_id TEXT,
    error_code INTEGER,
    error_message TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    started_at TEXT,
    completed_at TEXT,
    expires_at TEXT NOT NULL,
    FOREIGN KEY (exam_id) REFERENCES exams(id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS exam_generation_batches (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    batch_index INTEGER NOT NULL CHECK(batch_index >= 1),
    target_count INTEGER NOT NULL CHECK(target_count >= 1),
    generated_count INTEGER NOT NULL DEFAULT 0 CHECK(generated_count >= 0),
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK(attempt_count >= 0),
    status TEXT NOT NULL CHECK(status IN ('pending', 'processing', 'completed', 'failed', 'cancelled')),
    questions_json TEXT,
    error_code INTEGER,
    error_message TEXT,
    started_at TEXT,
    completed_at TEXT,
    FOREIGN KEY (job_id) REFERENCES exam_generation_jobs(id) ON DELETE CASCADE,
    UNIQUE (job_id, batch_index)
);

CREATE INDEX IF NOT EXISTS idx_jobs_scope_status_created
    ON exam_generation_jobs(user_scope, status, created_at DESC);

CREATE UNIQUE INDEX IF NOT EXISTS idx_jobs_scope_request_id
    ON exam_generation_jobs(user_scope, request_id)
    WHERE request_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_job_batches_job_order
    ON exam_generation_batches(job_id, batch_index);
"""

REQUIRED_JOB_COLUMNS = (
    "id",
    "user_scope",
    "request_id",
    "upload_id",
    "difficulty",
    "duration_minutes",
    "batch_size",
    "status",
    "cancel_requested",
    "total_questions",
    "generated_questions",
    "total_batches",
    "completed_batches",
    "failed_batches",
    "exam_id",
    "error_code",
    "error_message",
    "created_at",
    "updated_at",
    "started_at",
    "completed_at",
    "expires_at",
)

REQUIRED_BATCH_COLUMNS = (
    "id",
    "job_id",
    "batch_index",
    "target_count",
    "generated_count",
    "attempt_count",
    "status",
    "questions_json",
    "error_code",
    "error_message",
    "started_at",
    "completed_at",
)


class DatabaseManager:
    """Manages SQLite connections, schema initialization, and transactions."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self._db_path = Path(db_path).resolve() if db_path is not None else DEFAULT_DB_PATH
        self._init_lock = Lock()
        self._initialized = False

    @property
    def db_path(self) -> Path:
        return self._db_path

    def initialize(self) -> None:
        """Create the database file, tables, and indexes if missing, and verify schema."""
        with self._init_lock:
            try:
                self._db_path.parent.mkdir(parents=True, exist_ok=True)
                with self._open_raw_connection() as conn:
                    conn.execute("PRAGMA journal_mode = WAL;")
                    conn.executescript(SCHEMA_SQL)
                    existing_tables = {
                        row["name"]
                        for row in conn.execute(
                            "SELECT name FROM sqlite_master WHERE type = 'table';"
                        ).fetchall()
                    }
                    missing = [t for t in REQUIRED_TABLES if t not in existing_tables]
                    if missing:
                        raise DatabaseError(
                            f"Database schema verification failed; missing tables: {missing}"
                        )
                    self._verify_table_columns(
                        conn, "exam_generation_jobs", REQUIRED_JOB_COLUMNS
                    )
                    self._verify_table_columns(
                        conn, "exam_generation_batches", REQUIRED_BATCH_COLUMNS
                    )
                self._initialized = True
                logger.info("SQLite database initialized at %s", self._db_path)
            except sqlite3.Error as exc:
                self._initialized = False
                logger.exception("Failed to initialize SQLite database at %s", self._db_path)
                raise DatabaseError(f"Failed to initialize SQLite database: {exc}") from exc

    @staticmethod
    def _verify_table_columns(
        conn: sqlite3.Connection,
        table_name: str,
        required_columns: tuple[str, ...],
    ) -> None:
        """Verify that migrated/initialized tables expose every expected column."""
        present = {
            row["name"]
            for row in conn.execute(f"PRAGMA table_info({table_name});").fetchall()
        }
        missing_cols = [col for col in required_columns if col not in present]
        if missing_cols:
            raise DatabaseError(
                f"Database schema verification failed on '{table_name}'; "
                f"missing columns: {missing_cols}"
            )

    def _ensure_ready(self) -> None:
        """Ensure the database file and schema are initialized before use."""
        if (
            not self._initialized
            or not self._db_path.is_file()
            or self._db_path.stat().st_size == 0
        ):
            self.initialize()

    def _open_raw_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self._db_path),
            timeout=10.0,
            isolation_level=None,  # Explicit transaction control via BEGIN / COMMIT
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute("PRAGMA busy_timeout = 5000;")
        return conn

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        """Open a configured SQLite connection with foreign keys and safe cleanup."""
        self._ensure_ready()
        conn: sqlite3.Connection | None = None
        try:
            conn = self._open_raw_connection()
            yield conn
        except sqlite3.Error as exc:
            if conn is not None and conn.in_transaction:
                conn.rollback()
            logger.exception("SQLite connection/query error on %s", self._db_path)
            raise DatabaseError(f"Database connection error: {exc}") from exc
        finally:
            if conn is not None:
                conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Execute multiple SQL statements atomically inside a BEGIN IMMEDIATE transaction."""
        with self.connect() as conn:
            try:
                conn.execute("BEGIN IMMEDIATE;")
                yield conn
                conn.execute("COMMIT;")
            except Exception:
                if conn.in_transaction:
                    conn.execute("ROLLBACK;")
                raise
