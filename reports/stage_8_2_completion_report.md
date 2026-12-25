# ExamForge AI — Stage 8.2 Review & Readiness Report

**Date:** 2026-12-16  
**Scope Audited:** Stage 8.2 — Sequential Batch Generation & Cross-Batch Deduplication  
**Audit Constraints:** Read-only code inspection + execution of existing automated verification suites (no application files, frontend files, database schema, routes, or `.env` modified).

---

## 1. Files

| Status | File | Responsibilities |
| :--- | :--- | :--- |
| Created | `backend/batch_question_service.py` | Implements `BatchQuestionService`, `BatchCancelledError`, cross-batch stem normalization/deduplication (`normalize_question_stem`, `_stem_content_tokens`, `is_duplicate_question`), error classification/transient filtering (`classify_generation_error`, `is_transient_batch_error`), structural topic-hint extraction/balancing, bounded transient retries, bounded cross-batch top-up generation, SQLite job/batch progress hooks, and final whole-exam assembly. |
| Modified | `backend/gemini_provider.py` | Extended `_build_prompt()` and `GeminiQuestionProvider.get_questions()` with optional keyword-only batch context (`excluded_prompts`, `topic_counts`, `preferred_topics`, `batch_number`, `total_batches`) and `_sanitize_hint()` delimiter/whitespace sanitization while keeping `thinking_level="low"`, `store=False`, `90.0s` timeout, and unbatched single-shot behavior unchanged. |
| Created (Scratch Test) | `C:\Users\Noel Paul\.gemini\antigravity\brain\cc61b8ae-35dc-4f35-b6bb-34c0b02a4086\scratch\verify_stage8_2.py` | Isolated mocked unit/integration test suite verifying batch hints, 5–40 question sequential generation with `SQLiteJobStore`, cross-batch duplicate filtering, bounded top-ups, transient retry limits, partial failure/cancellation handling, and log safety. |
| Unmodified (Verified Intact) | `backend/database.py`, `backend/job_store.py`, `backend/main.py`, `backend/grading_engine.py`, `backend/exam_store.py`, `frontend/*`, `.env` | Preserved without Stage 8.2 edits. |

---

## 2. Batch Generation

- **Configurable Batch Size:**
  - Defaults to `DEFAULT_BATCH_SIZE = 5` (imported from `backend/job_store.py`).
  - `BatchQuestionService.validate_batch_size()` accepts integers from `1` to `MAX_CONFIGURABLE_BATCH_SIZE = 10` (rejecting booleans, non-integers, or out-of-range values with `QuestionEngineError(..., status_code=400)`).
  - `BatchQuestionService.validate_total_count()` enforces `1` to `MAX_BATCH_TOTAL_QUESTIONS = 40` (customizable via constructor parameter `max_total_questions`).
- **Sequential Generation Behaviour:**
  - `BatchQuestionService.generate_exam_questions()` splits `total_questions` into `ceil(total_questions / batch_size)` batches (with remainder handled cleanly in the final batch) and executes them sequentially from `batch_number = 1` to `total_batches`.
  - When `job_store` and `job_id` are supplied, `generate_exam_questions()` transitions `queued` → `processing` via `start_job()`, claims each batch via `start_batch()`, records transient retries via `record_batch_retry()`, and saves each validated batch via `complete_batch()`.
  - After all batches finish, final IDs are assigned sequentially across the exam as `f"ai-{assembly_prefix}-{idx:02d}"` and validated once more before returning `QuestionBatchResult(mode="ai", is_demo=False, ...)`.
- **Question Stem Exclusion:**
  - Previously accepted stems (plus candidate stems rejected during earlier deduplication/top-up attempts) are passed into `GeminiQuestionProvider.get_questions(..., excluded_prompts=...)`.
  - `_build_prompt()` sanitizes each stem with `_sanitize_hint()` (collapsing control chars/whitespace, replacing `<` and `>` with `(` and `)`, and truncating hints to 220 characters) and includes up to `MAX_EXCLUDED_STEMS_IN_PROMPT = 45` most recent stems so prompt bloat stays bounded.
  - Answer keys (`correct_answer`, `explanation`) are never placed in excluded-stem hints or returned in public question structures.
- **Cross-Batch Duplicate Detection:**
  - Each batch response is first validated and intra-batch deduplicated by `validate_and_deduplicate_questions()`.
  - Across batches, `is_duplicate_question()` rejects:
    1. Exact normalized stem matches (`normalize_question_stem()` lowercases, replaces punctuation with spaces, and collapses whitespace).
    2. Near-duplicate stems whose non-stopword token Jaccard similarity meets or exceeds `NEAR_DUPLICATE_JACCARD_THRESHOLD = 0.85` (when both stems contain at least 4 non-stopword tokens). Digits and single-character identifiers (e.g., `1` vs `5`) are preserved in `_stem_content_tokens()` to prevent false-positive collisions between legitimately distinct technical items.
- **Topic Distribution:**
  - `_extract_topic_hints(material)` scans `StudyMaterial.structured_content` for section headings (`text`) and slide titles (`title`), selecting up to 15 unique structural hints without logging document contents.
  - `_suggest_preferred_topics()` prioritizes unvisited structural hints first, and otherwise recommends least-represented covered topics.
  - `_build_prompt()` passes sanitized `topic_counts` (up to 25 entries) and `preferred_topics` (up to 12 entries) into subsequent batch prompts to guide balanced topic coverage.

---

## 3. Reliability

- **Transient Error Handling & Classification:**
  - `classify_generation_error(exc)` categorizes failures into `"connection"` (`504` with network connection message), `"timeout"` (`504` otherwise), `"api"` (`401`, `403`, `404`, `429`, or Gemini API failures), or `"validation"`.
  - `is_transient_batch_error(exc)` permits retries **only** for transient timeout/network failures (`status_code == 504`) and upstream provider availability errors (`status_code == 502` with upstream `500`/`502`/`503`/`504`, `service_unavailable`, `high demand`, `temporarily unavailable`, or `overloaded` signatures).
  - Authentication/model/quota errors (`400`, `401`, `403`, `404`, `429`) and `validate_question` schema/answer-key errors fail immediately without wasting retries.
- **Retry Limits:**
  - `BatchQuestionService` defaults to `DEFAULT_MAX_TRANSIENT_RETRIES = 2` (at most 3 attempts per batch or top-up call, with linear backoff `retry_backoff_seconds * attempt`).
  - `GeminiQuestionProvider` keeps `DEFAULT_MAX_RETRIES = 2` for JSON/schema validation retries, `DEFAULT_TIMEOUT_SECONDS = 90.0`, `DEFAULT_GEMINI_THINKING_LEVEL = "low"`, `store=False`, and SDK HTTP `attempts=2` with `retry_connection_errors=False`.
- **Top-Up Generation:**
  - When cross-batch duplicate filtering removes one or more candidates from a batch, `_generate_single_batch_unique()` requests only the remaining `needed` shortfall in up to `DEFAULT_MAX_TOPUP_ATTEMPTS = 2` bounded top-up calls, adding rejected stems to `excluded_prompts`.
  - If the target batch count is still unmet after top-up exhaustion, `QuestionEngineError(..., status_code=502)` is raised.
- **Partial Batch Failure & Incomplete Exam Rejection:**
  - If a later batch fails after prior batches succeeded, `fail_batch()` and `fail_job()` record the failure category and safe error message in SQLite while `SQLiteJobStore` scrubs cached `questions_json` payloads on terminal job failure and leaves historical completed-batch counts/audit status intact.
  - If cancellation is observed (`job.status in {"cancelling", "cancelled"}`) before a batch or retry attempt, `BatchCancelledError` (`status_code=499`) is raised and `finalize_cancelled()` finalizes the job cleanly.
  - Before returning, `generate_exam_questions()` runs a final `validate_and_deduplicate_questions()` pass across the assembled exam and raises `QuestionEngineError(..., status_code=502)` if `len(final_validated) != validated_total`.
  - `_call_provider_with_transient_retry()` explicitly raises `QuestionEngineError(..., status_code=502)` if a provider ever returns `is_demo=True`, preventing silent fallback to Demo Mode.

---

## 4. Testing

All suites below were executed cleanly in the existing Python virtual environment (`.\\venv\\Scripts\\python.exe`) after Stage 8.2 completion, with exit code `0` across every command:

| Suite / Command | Scope Covered | Mocked vs Live | Result |
| :--- | :--- | :--- | :--- |
| `.\venv\Scripts\python.exe -m compileall -q backend` | Syntax & bytecode compilation of all `backend/` modules | Static / Local | **Passed** (`exit 0`) |
| `verify_stage8_2.py` | `GeminiQuestionProvider` batch hints & tag sanitization; sequential generation for **5, 10, 20, 30, and 40** questions with SQLite job tracking; cross-batch exact & near-duplicate detection (`1` vs `5` distinct); bounded top-up & exhaustion limit; invalid question rejection; bounded transient retry limits; partial batch failure; `429` fast-fail; cancellation; answer-key omission in public payloads; log-leakage check | **Mocked** Gemini client/provider | **Passed** (`PASS 1`–`PASS 5`, `exit 0`) |
| `verify_stage8_1.py` | Fresh DB init, legacy migration, 40/12 batch splits, answer-key-free payloads, duplicate/idempotency protections, transaction rollback safety, concurrency, restart reconciliation, log safety | Local SQLite (`tmp` DB) | **Passed** (`PASS 1`–`PASS 9`, `exit 0`) |
| `verify_stage7_provider.py` | `GeminiQuestionProvider` init, valid batch, missing API key, malformed JSON retry/reject, invalid `correct_answer` reject, duplicate reject, auth/quota/404/timeout errors, Demo regression | **Mocked** Gemini Responses | **Passed** (`exit 0`) |
| `verify_timeout_unit.py` | `90.0s` timeout config and SDK retry configuration | Unit / **Mocked** | **Passed** (`exit 0`) |
| `verify_stage7_2.py` | `AIQuestionService` PDF normalization, empty/whitespace/oversized/insufficient rejection, invalid counts/difficulties, API failures without demo fallback, prompt injection quarantine, regression routes | **Mocked** Gemini + FastAPI TestClient | **Passed** (`PASS 1`–`PASS 11`, `exit 0`) |
| `verify_stage7_3.py` | Demo exam compat, server-side `upload_id`, AI exam creation, answer-key hiding, `request_id` dedup, grading, SQLite restart persistence, TTL/size limits, 504 no demo fallback | **Mocked** Gemini + FastAPI TestClient | **Passed** (`PASS 1`–`PASS 11`, `exit 0`) |
| `verify_stage7_4.py` | Frontend DOM/JS/CSS contracts and Stage 7.4 AI exam API flows | **Mocked** Gemini + FastAPI TestClient | **Passed** (`PASS 1`–`PASS 2`, `exit 0`) |
| `verify_phase0_audit.py` | Landing health controls, core workflows, and 11 error scenarios | **Mocked** errors + FastAPI TestClient | **Passed** (`exit 0`) |
| `verify_phase1a_extractors.py` | `StudyMaterial` immutability + PDF, DOCX, PPTX, TXT extractors (edge cases, ZIP/macro/binary checks) | Local temporary files | **Passed** (`exit 0`) |
| `verify_phase1b.py` | Universal upload -> `StudyMaterial` -> AI exam -> grading -> history/analytics -> cleanup & log checks across PDF/DOCX/PPTX/TXT | **Mocked** Gemini + FastAPI TestClient | **Passed** (`PASS 1`–`PASS 15`, `exit 0`) |
| `verify_phase1c.py` | Universal upload frontend HTML/CSS/JS DOM contracts, zero `innerHTML`, MIME normalization, 30k advisory | Static + FastAPI TestClient | **Passed** (`PASS 1`–`PASS 3`, `exit 0`) |
| `verify_history_management.py` | Search-based topic merge, rename, delete, history reset, restart persistence | FastAPI TestClient | **Passed** (`PASS 1`–`PASS 6`, `exit 0`) |

---

## 5. Limitations

1. **Mocked vs. Live Gemini Verification:** All Stage 8.2 tests (`verify_stage8_2.py`) and Stage 7 regression suites ran against **mocked Gemini responses**. Live sequential multi-batch Gemini API runs (including 20, 30, and 40 questions against `gemini-4-hydrogen` under real latency/transient conditions) have not yet been executed in Stage 8.2 and remain for live Stage 8.4 verification.
2. **Stage 8.3 & 8.4 Components Not Yet Implemented (Out of Stage 8.2 Scope):**
   - No background `ExamJobManager` worker or FastAPI job routes (`POST /api/exams/jobs`, status polling, or cancel endpoints) exist yet.
   - `ExamService` does not yet persist a completed `BatchQuestionService` result into `exams` / `job_store.complete_job(job_id, exam_id)`.
   - FastAPI startup lifespan does not yet call `SQLiteJobStore.reconcile_interrupted_jobs()`.
   - No frontend polling/progress/cancellation UI exists yet.
3. **Question-Count Cap Alignment:** `question_engine.MAX_REQUESTABLE_COUNT` remains `100` for legacy interfaces, whereas `BatchQuestionService.MAX_BATCH_TOTAL_QUESTIONS` is `40`; Stage 8.3 route schemas for batch/background jobs must enforce the 40-question cap explicitly.
4. **Prompt Stem Exclusion Window:** `GeminiQuestionProvider._build_prompt()` sends at most the `45` most recent excluded stems (`MAX_EXCLUDED_STEMS_IN_PROMPT = 45`) to bound prompt size, while full cross-batch duplicate rejection across all accumulated stems is enforced deterministically in Python by `BatchQuestionService`.

---

## 6. Readiness

- **Integration Readiness with Stage 8.1:** **Ready.** `BatchQuestionService` already accepts optional `job_store: SQLiteJobStore` and `job_id: str`, drives `get_job`, `start_job`, `start_batch`, `record_batch_retry`, `complete_batch`, `fail_batch`, `fail_job`, and `finalize_cancelled`, and leaves a finished job in `processing` with `completed_batches == total_batches` ready for Stage 8.3 to convert the `QuestionBatchResult` into a persisted `ExamSession` and call `job_store.complete_job(job_id, exam_id)`.
- **Blockers Before Stage 8.3:** **None.** All Stage 8.1, Stage 8.2, Stage 7, Phase 0, Phase 1A/1B/1C, and history-management test suites pass with zero regressions and zero unintended edits.
