# ExamForge AI — Batch Question Generation & Background Job Architecture Plan

**Status:** Proposal Only (Awaiting Approval)  
**Target Capability:** Reliable AI examination generation for up to **40 questions** (`MAX_REQUESTABLE_COUNT = 100` supported at the API level, UI expanded up to `40`) while keeping existing Demo Mode, grading, analytics, universal document upload, `gemini-4-hydrogen`, `GEMINI_THINKING_LEVEL=low`, and `90.0s` per-request timeout intact.

---

## 1. Existing Files & Functions Involved

| File | Current Functions / Classes | Role in Upgrade |
| :--- | :--- | :--- |
| [database.py](file:///d:/projects/ExamforgeAI/backend/database.py) | `SCHEMA_SQL`, `REQUIRED_TABLES`, `DatabaseManager` (`initialize`, `connect`, `transaction`), `DEFAULT_USER_SCOPE` | Add `exam_generation_jobs` and `exam_generation_batches` tables + indexes inside `SCHEMA_SQL`, update `REQUIRED_TABLES`, keep all mutations transactional (`BEGIN IMMEDIATE`). |
| [question_engine.py](file:///d:/projects/ExamforgeAI/backend/question_engine.py) | `Question`, `QuestionBatchResult`, `QuestionEngineError`, `MAX_REQUESTABLE_COUNT = 100`, `validate_question`, `validate_and_deduplicate_questions` | Reuse canonical `Question` model and `validate_and_deduplicate_questions()` across every batch and at final exam assembly. |
| [gemini_provider.py](file:///d:/projects/ExamforgeAI/backend/gemini_provider.py) | `GeminiQuestionProvider` (`_default_client_factory`, `_build_prompt`, `_invoke_model`, `_parse_and_validate_output`, `get_questions`), `DEFAULT_TIMEOUT_SECONDS = 90.0`, `DEFAULT_GEMINI_THINKING_LEVEL = "low"` | Extend `_build_prompt()` and `get_questions()` with optional `excluded_prompts` / `batch_hint` parameters so sequential batches avoid repeating earlier stems and maintain topic spread; preserve schema, `thinking_level=low`, `90s` timeout, and key redaction. |
| [ai_question_service.py](file:///d:/projects/ExamforgeAI/backend/ai_question_service.py) | `AIQuestionService` (`validate_question_count`, `validate_difficulty`, `prepare_study_material`, `generate_from_study_material`) | Keep existing validation (`50`–`30,000` chars, `>= 8` words, no truncation); delegate batch-level generation cleanly or expose `prepare_study_material()` + provider access for the batch generator. |
| [upload_store.py](file:///d:/projects/ExamforgeAI/backend/upload_store.py) | `InMemoryUploadStore` (`get_upload`, `get_study_material`), `StoredUploadRecord` | Source `StudyMaterial` snapshot once when queuing a job so the background worker retains an in-memory reference to that `StudyMaterial` for the duration of the job without copying text into SQLite permanently. |
| [exam_store.py](file:///d:/projects/ExamforgeAI/backend/exam_store.py) | `ExamSession`, `SQLiteExamSessionStore` (`save_session`, `get_session`, `list_history`, `reset_history`) | Remain authoritative for `exams`, `exam_questions`, and `submitted_answers`. Assembled batch exams enter `SQLiteExamSessionStore.save_session()` only after all batches succeed, keeping exam history semantics identical. |
| [grading_engine.py](file:///d:/projects/ExamforgeAI/backend/grading_engine.py) | `ExamService` (`start_exam`, `submit_exam`, `recover_active_exam`, `get_historical_result`, `reset_exam_history`, `_inflight_ai_keys`, `_request_id_cache`) | Extract a reusable `create_exam_from_batch(...)` helper so both synchronous `start_exam()` and the finalized background job persist `ExamSession` through the exact same validation and answer-key-stripping path. |
| [main.py](file:///d:/projects/ExamforgeAI/backend/main.py) | `create_app`, `lifespan`, `ExamStartRequest`, `/api/exams/start`, `/api/exams/{exam_id}/recover`, `/api/exams/history` | Wire `SQLiteJobStore` + `ExamJobManager` in `create_app()`/`lifespan` (reconcile interrupted jobs on startup, shut down worker cleanly on exit) and register job creation/status/cancel routes. |
| [index.html](file:///d:/projects/ExamforgeAI/frontend/index.html) | `#exam-setup-panel`, `#exam-question-count`, `#exam-loading-progress`, `#exam-loading-text`, `#exam-status` | Add AI Mode question-count options (`30`, `40`) via JS, add a progress bar / question-batch progress display + Cancel Generation button inside `#exam-loading-progress`. |
| [app.js](file:///d:/projects/ExamforgeAI/frontend/js/app.js) | `AI_COUNT_OPTIONS`, `handleStartExamination`, `formatExamStartError`, `setExamLoading`, `tryRecoverActiveExamination`, `pendingAiRequest`, `sessionStorage` | Submit AI exams to the job endpoint, poll job status, display live progress, allow cancellation, persist active `job_id` in `sessionStorage` for reload recovery, and load the final `exam_id` into the existing exam UI via `/api/exams/{exam_id}/recover`. |
| [style.css](file:///d:/projects/ExamforgeAI/frontend/css/style.css) | `.upload-progress`, `.exam-setup-grid`, `.upload-status` | Style the progress track/fill bar, batch status text, and Cancel button inside the loading indicator consistently with the existing theme. |

---

## 2. Proposed New Modules & Responsibilities

1. **`backend/job_store.py`**
   - Defines immutable/structured dataclasses (`ExamJobRecord`, `ExamJobBatchRecord`) and `SQLiteJobStore`.
   - Manages parameterized CRUD and `BEGIN IMMEDIATE` transactions for `exam_generation_jobs` and `exam_generation_batches`.
   - Supports atomic state transitions (`queued -> processing -> completed | failed | cancelled`), progress updates (`generated_questions`, `completed_batches`, `failed_batches`), `request_id` idempotency lookup, startup reconciliation of orphaned `queued`/`processing` jobs, cooperative `cancel_requested` checks, and stale-job cleanup.
   - Ensures stored batch JSON snapshots stay strictly backend-only and are purged or never returned in public APIs.

2. **`backend/batch_question_service.py`**
   - Implements `BatchQuestionService` to split `total_questions` into sequential batches (`default batch_size = 5`, configurable e.g. `1..10`, e.g. `40` questions -> `8` batches of `5`).
   - Validates `StudyMaterial` once upfront via `AIQuestionService.prepare_study_material()` before starting batch 1.
   - For each batch:
     - Requests `needed = min(batch_size, target_total - len(accumulated))` (plus optional `+1` buffer only if desired, or exact `needed` with bounded top-up retries on cross-batch duplicates).
     - Passes previously accepted question stems + topic counts into `GeminiQuestionProvider.get_questions()` so Gemini avoids repeating questions and balances topics across modules.
     - Validates batch schema via `validate_and_deduplicate_questions()`.
     - Runs cross-batch deduplication (normalized `casefold` stem + high token-overlap similarity guard) against `accumulated`.
     - Invokes a `on_batch_progress` callback to persist the batch record and update job progress, checking `is_cancelled()` between attempts/batches.
   - Enforces **bounded retries per batch** (e.g., max `2` batch-level retries for transient `503`/`504` timeout or cross-batch duplicate shortfall; `0` retries for `400` bad input / `401/403` auth / `429` quota, or bounded backoff only if appropriate) and **never falls back to Demo Mode**.
   - Assembles the final `QuestionBatchResult` only when `len(accumulated) == total_questions`.

3. **`backend/job_manager.py`**
   - Implements `ExamJobManager` running a lightweight, bounded in-process `concurrent.futures.ThreadPoolExecutor(max_workers=2)` — no Redis, Celery, or external broker.
   - Manages job creation (`create_ai_exam_job()`), duplicate prevention (`request_id` idempotency + active job lock per `(user_scope, upload_id)`), background execution calling `BatchQuestionService` + `ExamService.create_exam_from_batch()`, progress polling (`get_job_status()`), cooperative cancellation (`cancel_job()`), and graceful shutdown on FastAPI lifespan exit (`shutdown(wait=False, cancel_futures=True)`).

---

## 3. Evaluation: Background Execution Architecture

**Option A — Gemini Interactions API `background=True, store=True`:**
- Moves individual LLM calls off the HTTP connection, which helps for single large responses.
- **Disadvantages for ExamForge:**
  1. Requires `store=True`, causing study material prompts and generated JSON to persist on Gemini servers (requiring extra `interactions.delete()` cleanup on success, failure, and cancellation).
  2. Still hits single-shot quality/duplication limits on `40` questions, meaning you would *still* need multi-batch orchestration *and* a second layer of remote interaction-ID tracking + two-tier polling.

**Option B — Managed Application-Side Worker (`ThreadPoolExecutor` + SQLite Job Store) with Sequential 5-Question Synchronous Calls (`store=False`):** *(Selected)*
- **Why simpler & more reliable:**
  1. Benchmarks showed `10` questions completed in `43.86s`, while `20–40` questions exceeded `90s`. Reducing each synchronous batch to **`5` questions** halves per-call output decoding well inside the existing `90.0s` per-request timeout.
  2. Keeps `store=False` (no study text retained server-side at Google).
  3. Gives true incremental progress (`5/40`, `10/40`, `15/40`, ...) and clean cancellation between batches, stored directly in SQLite with zero external brokers (no Redis/Celery).
  4. Isolates batch failures cleanly so a single transient `503` retries just that 5-question batch instead of discarding 35 already-generated questions.

---

## 4. Database Schema Changes (`backend/database.py`)

Additive tables only — `exams`, `exam_questions`, and `submitted_answers` remain unchanged so existing exam history and analytics semantics are untouched.

```sql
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
```

**Design & Hygiene Rules:**
- **Exam History Semantics Preserved:** Failed/cancelled/in-progress jobs never insert partial rows into `exams` or `exam_questions`. Only after all batches complete does `ExamService` create the `exams` row and link `exam_generation_jobs.exam_id`.
- **Transient Question Storage:** `exam_generation_batches.questions_json` holds validated batch outputs exclusively on the backend during generation and is cleared (`NULL`) once the job transitions to `completed` (after persisting to `exam_questions`), `failed`, or `cancelled`.
- **Retention / Expiry:** Jobs carry `expires_at` (e.g., `created_at + 1 hour`). Completed/failed/cancelled job metadata older than a retention window (e.g. `24 hours`) or abandoned `queued`/`processing` jobs past `expires_at` are purged/marked `failed` cleanly on startup and periodic maintenance; `ON DELETE SET NULL` ensures deleting exam history never breaks `exam_generation_jobs`.

---

## 5. API Endpoint Changes (`backend/main.py`)

Preserve all existing endpoints (`/api/health`, `/api/upload`, `/api/questions/demo`, `POST /api/exams/start`, `POST /api/exams/submit`, `GET/DELETE /api/exams/history`, `GET /api/exams/{exam_id}/recover`, `/api/analytics/*`).

Add three background job endpoints:

1. **`POST /api/exams/jobs` (`202 Accepted`):**
   - Payload mirrors AI `ExamStartRequest`: `{ upload_id, question_count, duration_minutes, difficulty, request_id }`.
   - Validates `upload_id` (via `upload_store`), `question_count` (`1..40` or `1..MAX_REQUESTABLE_COUNT`), `duration_minutes`, `difficulty`, and runs `AIQuestionService.prepare_study_material()` **synchronously before queuing** so empty/oversized/insufficient text fails fast with `HTTP 400` without spawning a background job.
   - Returns:
     ```json
     {
       "success": true,
       "job_id": "job-9f4c2a1b8e3d",
       "status": "queued",
       "total_questions": 40,
       "batch_size": 5,
       "total_batches": 8,
       "generated_questions": 0,
       "completed_batches": 0,
       "failed_batches": 0,
       "duplicate_request": false,
       "exam_id": null
     }
     ```

2. **`GET /api/exams/jobs/{job_id}` (`200 OK` / `404` / `410`):**
   - Returns sanitized job progress without any `questions_json`, `correct_answer`, `explanation`, or `source_text`:
     - `job_id`, `status` (`queued|processing|completed|failed|cancelled`), `total_questions`, `generated_questions`, `batch_size`, `total_batches`, `completed_batches`, `failed_batches`, `progress_percent`, `exam_id` (set when `completed`), `error_code`, `error_message`, `created_at`, `updated_at`.

3. **`POST /api/exams/jobs/{job_id}/cancel` (`200 OK` / `404` / `409`):**
   - Sets `cancel_requested = 1`.
   - If still `queued`, transitions immediately to `cancelled`; if `processing`, signals worker to stop before the next batch (or before final exam assembly) and clears partial `questions_json`. If already `completed`, returns `409` cleanly without altering the persisted exam.

4. **Backward Compatibility for `POST /api/exams/start`:**
   - Demo Mode (`provider_mode="demo"`) works identically.
   - AI Mode on `POST /api/exams/start` stays intact for direct callers/existing tests (`count <= 10` fast single-shot, or can stay synchronous for `<= 20` compatibility tests while frontend uses `/api/exams/jobs`).

---

## 6. Frontend Changes ([index.html](file:///d:/projects/ExamforgeAI/frontend/index.html), [app.js](file:///d:/projects/ExamforgeAI/frontend/js/app.js), [style.css](file:///d:/projects/ExamforgeAI/frontend/css/style.css))

1. **Question Count Selector:** Extend `AI_COUNT_OPTIONS` in `app.js` to `[5, 10, 15, 20, 30, 40]` while leaving `DEMO_COUNT_OPTIONS` (`[5, 10, 16, 20]`) unchanged.
2. **Async Job Flow in `handleStartExamination()`:**
   - **Demo Mode:** Unchanged synchronous `POST /api/exams/start`.
   - **AI Mode:** Sends `POST /api/exams/jobs` with `request_id`. Stores `{ jobId, uploadId, startedAt }` in `sessionStorage` (`examforge_pending_job_v1`).
3. **Polling & Progress UI:**
   - Polls `GET /api/exams/jobs/{job_id}` on a controlled interval (e.g. `1500ms`, single in-flight poll timer cleaned up on completion/error/cancel/unload).
   - Displays progress bar (`0%..100%`) and live text: e.g., `"Generating your examination with Gemini AI... 15 of 40 questions (Batch 3 of 8)"` (preserving `"Generating your examination with Gemini AI..."` prefix for UX & contract continuity).
   - Shows a `"Cancel Generation"` button (`#cancel-job-btn`) during `queued`/`processing`.
4. **Completion & Reload Recovery:**
   - On `status === "completed"` with `exam_id`, clears `examforge_pending_job_v1`, fetches `GET /api/exams/{exam_id}/recover` (client-safe questions, zero answer keys), and activates the existing exam interface, timer, navigation, and `sessionStorage` exam recovery seamlessly.
   - On page reload while a job was in flight, `tryRecoverActiveExamination()` checks `examforge_pending_job_v1` and resumes polling `GET /api/exams/jobs/{job_id}` (or attaches to the finished `exam_id`).
5. **Errors:** Uses `formatExamStartError(error_code, error_message, "ai")` on `status === "failed"` (displaying `429`, `504`, `502`, or restart interruption clearly without falling back to Demo Mode).

---

## 7. Job Lifecycle & Failure Recovery

```text
  POST /api/exams/jobs ──► [ queued ] ──(worker picks up)──► [ processing ]
                               │                                 │    │
                        (cancel before start)       (all batches │    │ (batch exhausted retries /
                               ▼                     validated)  │    │  401/403/429 / cancel / crash)
                         [ cancelled ] ◄─────────────────────────┼────┘
                                                                 ▼
                                                           [ completed ] ──► exam_id saved in exams +
                                                                              questions_json purged
```

- **Partial Batch Recovery (Within Job):** If batch `3` of `8` fails with a transient `503` or `504` timeout, batches `1` and `2` stay committed in `exam_generation_batches`; only batch `3` retries (up to `MAX_BATCH_RETRIES = 2` with short jittered backoff).
- **Duplicate Shortfall Top-Up:** If a 5-question batch yields only `4` unique non-duplicate questions after cross-batch deduplication, the batch loop records the `4` unique questions and requests the remaining `1` (within the bounded retry budget) rather than throwing away the whole job.
- **Server Restart Behavior:**
  - On FastAPI `lifespan` startup, `reconcile_interrupted_jobs()` marks any stale `queued` or `processing` rows from the prior process as `failed` (`error_message = "Generation was interrupted by a server restart. Please start a new examination."`) and clears partial `questions_json` (since `InMemoryUploadStore` also clears on restart).
  - Jobs that already reached `completed` before restart have their `exam_id` preserved in SQLite (`exams` / `exam_questions`), so reloading the frontend recovers the finished examination cleanly via `GET /api/exams/{exam_id}/recover`.
- **Abandoned / Expired Jobs:** Jobs past `expires_at` while non-terminal are transitioned to `failed`; old terminal job metadata is pruned on startup and periodic cleanup.

---

## 8. Concurrency & Duplicate-Request Protection

1. **Idempotent `request_id`:** `UNIQUE INDEX idx_jobs_scope_request_id` on `(user_scope, request_id)` guarantees double-clicks or network retries return the existing `job_id` (`duplicate_request: true`) instead of queuing duplicate Gemini workloads.
2. **Per-Upload Active Job Guard:** Reject concurrent creation of a *second* active (`queued` / `processing`) job for the same `(user_scope, upload_id)` with `HTTP 409` (`"An AI examination is already being generated for this upload."`) checked transactionally inside `SQLiteJobStore`.
3. **Bounded Worker Concurrency:** `ThreadPoolExecutor(max_workers=2)` caps parallel Gemini calls across the server, preventing thread/rate-limit stampedes; inside a single job, batches execute **sequentially** (`max 1` batch at a time per job), preventing duplicate batch execution via atomic `UPDATE ... WHERE status = 'pending'` guards.
4. **In-Memory `StudyMaterial` Pinning:** When `create_ai_exam_job()` accepts a job, it retrieves the immutable `StudyMaterial` from `InMemoryUploadStore` and passes that snapshot reference into the worker task so TTL eviction in `upload_store` mid-generation cannot break batch `6` of `8`.

---

## 9. Security Considerations

- **Answer Keys Strictly Backend-Only:** Neither `POST /api/exams/jobs`, `GET /api/exams/jobs/{job_id}`, nor `/api/exams/{exam_id}/recover` exposes `correct_answer` or `explanation` (only revealed after `POST /api/exams/submit`).
- **Zero Content / Secret Logging:** Job and batch loggers record only `job_id`, `batch_index`, `file_type`, `char_count`, `question_count`, `elapsed_s`, and redacted error types — never `GEMINI_API_KEY`, full study text, or generated answer keys.
- **Prompt Injection Boundary Preserved:** Every sequential batch uses `GeminiQuestionProvider.SYSTEM_INSTRUCTION` and `<study_material>` delimiters; previously generated question stems injected into the exclusion list are stripped/sanitized before embedding.
- **Zero Sensitive Text Permanently Written to DB on Failure/Cancel:** `exam_generation_batches.questions_json` is cleared upon completion, failure, or cancellation, and raw `source_text` is never stored in job tables.
- **No Silent Demo Fallback:** Failed jobs strictly end in `status = "failed"` with user-visible error detail.

---

## 10. Migration & Backward Compatibility

- **SQLite Migration:** Automatic via `CREATE TABLE IF NOT EXISTS` and `CREATE INDEX IF NOT EXISTS` in `DatabaseManager.initialize()` (`PRAGMA foreign_keys = ON`, WAL mode). Existing `data/examforge.db` rows remain 100% compatible without manual migration scripts.
- **Zero Impact on Existing Workflows:**
  - Demo Mode (`GET /api/questions/demo`, `POST /api/exams/start` with `provider_mode="demo"`) is completely untouched.
  - Grading (`ExamService.submit_exam`), history (`list_history`, `reset_history`), topic organisation, analytics (`AnalyticsService`), and universal upload (`POST /api/upload` for PDF/DOCX/PPTX/TXT) remain intact.
  - Note: check `ExamService.reset_exam_history()` so resetting history clears or unlinks `exam_generation_jobs` cleanly (`ON DELETE SET NULL` or deleting completed job rows for that `user_scope` too while active non-exam data like `upload_store` remains untouched).

---

## 11. Staged Implementation & Testing Plan

### Stage 8.1 — SQLite Job & Batch Persistence (`database.py`, `job_store.py`)
- **Scope:** Add `exam_generation_jobs` and `exam_generation_batches` schema + `SQLiteJobStore` (create job, `request_id` uniqueness, active `(user_scope, upload_id)` conflict check, batch progress/cleanup, restart reconciliation, stale-job pruning).
- **Tests:** Automated SQLite unit tests covering schema auto-creation on existing DBs, atomic batch persistence, duplicate `request_id`, active upload conflict, restart reconciliation (`queued`/`processing` -> `failed`, `completed` preserved), and `questions_json` cleanup.

### Stage 8.2 — Sequential Batch Generator & Cross-Batch Deduplication (`gemini_provider.py`, `batch_question_service.py`)
- **Scope:** Extend `GeminiQuestionProvider` with optional `excluded_prompts` / `batch_hint`, implement `BatchQuestionService` (default `batch_size = 5`, sequential batches, cross-batch duplicate detection + top-up, bounded retries on transient `503`/`504`, no retry on `401/403/429/400`, zero demo fallback).
- **Tests:** Mocked Gemini SDK unit tests covering: exact `5/10/20/40` assembly, cross-batch duplicate removal & top-up, transient `503`/`504` recovery on batch 3 keeping batches 1–2, exhausted retry failure without demo fallback, cancellation mid-batches, and zero API key / answer key / document leaks in logs.

### Stage 8.3 — Background Worker Manager & Job API Routes (`job_manager.py`, `grading_engine.py`, `main.py`)
- **Scope:** Implement `ExamJobManager` (`ThreadPoolExecutor`), add `ExamService.create_exam_from_batch()`, wire `POST /api/exams/jobs`, `GET /api/exams/jobs/{job_id}`, `POST /api/exams/jobs/{job_id}/cancel`, and lifespan reconciliation/shutdown.
- **Tests:** FastAPI `TestClient` integration tests for full async lifecycle (`queued -> processing -> completed -> recover -> submit -> history/analytics`), cancellation (`queued` and `processing`), `request_id` idempotency, `HTTP 409` duplicate active upload, pre-queue `400` validation for invalid/insufficient/oversized docs, answer-key hiding, restart recovery of `completed` jobs, plus full Phase 0 / Phase 1B / Stage 7.x regression runs.

### Stage 8.4 — Frontend Polling UX & 40-Question Support (`index.html`, `style.css`, `app.js`)
- **Scope:** Expand `AI_COUNT_OPTIONS` up to `40`, replace synchronous AI start with job submission + polling + progress bar + `Cancel Generation` button + `sessionStorage` reload recovery, preserve `"Generating your examination with Gemini AI..."`, `"DEMO EXAM"`, `"AI-GENERATED EXAM"`, and `?v=8.1` compatibility.
- **Tests:** Static DOM/CSS contract checks, mocked integration tests across `5`–`40` questions, Demo Mode regression, plus one **controlled live 40-question end-to-end test** (and live browser verification via Chrome DevTools) confirming `40/40` questions generated, assembled, rendered, submitted, and persisted cleanly.
