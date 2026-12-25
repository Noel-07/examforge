# ExamForge AI — Phase A Gemini Benchmark Report

**Date:** 2026-12-16  
**Scope:** Diagnostic-only end-to-end benchmark (`POST /api/upload` -> `POST /api/exams/start`) across question counts `2`, `10`, `20`, `30`, and `40` (one run per count, zero automatic test retries).  
**Environment:** Unmodified application code, SQLite isolation (`TemporaryDirectory`), `.env` (`GEMINI_MODEL=gemini-4-hydrogen`, `GEMINI_THINKING_LEVEL=low`, `DEFAULT_TIMEOUT_SECONDS=90.0`, `attempts=2` on `500/502/503/504`, `retry_connection_errors=False`, `DEFAULT_MAX_RETRIES=2`).

---

## 1. Benchmark Setup

- **Representative Study Material:** 3-page PDF (`cs_review_notes.pdf`) containing 4 CS textbook modules (Relational Databases & ACID, Operating Systems & Concurrency, Computer Networks & HTTP, Algorithms & Data Structures) — `6,651` characters, `927` extracted words (well under the `30,000`-character AI input ceiling).
- **API Question-Count Policy:** Existing validation (`MAX_REQUESTABLE_COUNT = 100` in `backend/question_engine.py`) accepts counts `1–100` on `POST /api/exams/start` (even though the frontend dropdown currently offers `5, 10, 15, 20`), so `30` and `40` were sent directly to Gemini without modifying backend validation.
- **Isolation & Cleanup:** Executed via FastAPI `TestClient` against a temporary SQLite database; `data/examforge.db` and `data/topic_mappings.json` were untouched, and all benchmark records were deleted automatically with the temporary directory.

---

## 2. Benchmark Results (`2, 10, 20, 30, 40` Questions)

| Requested Count | HTTP Status | Outcome | Total Generation Time | Actual Returned Count | Timeout Errors | Connection Errors | API Errors | Validation Retries | Schema & Answer Validation |
| :---: | :---: | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| **2** | `502` | Failed (`503` upstream) | `84.95s` | `0` | `0` | `0` | `1` (`503`) | `0` | N/A |
| **10** | `200` | **Succeeded** | `43.86s` | `10` | `0` | `0` | `0` | `0` | `10/10` valid schema & verbatim `correct_answer` |
| **20** | `504` | Failed (ReadTimeout) | `90.10s` | `0` | `1` (`90.0s`) | `0` | `0` | `0` | N/A |
| **30** | `504` | Failed (ReadTimeout) | `90.08s` | `0` | `1` (`90.0s`) | `0` | `0` | `0` | N/A |
| **40** | `504` | Failed (ReadTimeout) | `90.12s` | `0` | `1` (`90.0s`) | `0` | `0` | `0` | N/A |

*(Upload time per run ranged from `0.012s` to `0.016s`.)*

---

## 3. Question Quality, Duplicates & Error Breakdown

### Successful Run (`count = 10`)
- **Duration:** `43.86s` (`HTTP 200`, `exam_id = exam-8368cde62476`).
- **Schema & Security:** `public_keys_hidden = true` (`correct_answer` and `explanation` omitted from `/api/exams/start` response). All `10` persisted rows in `exam_questions` passed strict schema validation with `4` unique options each and verbatim `correct_answer` membership.
- **Duplicates & Coverage:** `0` exact duplicate stems; all `4` study modules were represented (`Relational Databases and Transaction Management`: 3, `Operating Systems and Concurrency`: 3, `Computer Networks and Web Protocols`: 2, `Algorithms and Data Structures`: 2) with balanced difficulty (`easy`: 5, `medium`: 5).

### Error Breakdown on Failed Runs
- **`count = 2` (`84.95s` -> `HTTP 502`):** Upstream Gemini returned `HTTP 503 service_unavailable` (*"gemini-4-hydrogen is currently experiencing high demand, spikes in demand are usually temporary. Please try again later."*). The SDK waited across its `attempts=2` (`max_retries=1`) transient-5xx retry before failing and `_translate_api_error()` mapped the final `503` to `HTTP 502`.
- **`count = 20` (`90.10s` -> `HTTP 504`), `count = 30` (`90.08s` -> `HTTP 504`), `count = 40` (`90.12s` -> `HTTP 504`):** Each call hit `httpx`/`ReadTimeout` right at the `90.0s` deadline. Thanks to `retry_connection_errors=False`, timeouts did not double to `180s` and stopped cleanly at `~90.1s`.

---

## 4. Recommendation: Is 40-Question Synchronous Generation Reliable?

**No — synchronous single-request generation is NOT reliable for 40 questions (or even 20 questions) under the current setup.**

1. **Observed Scaling Ceiling:** Even with `GEMINI_THINKING_LEVEL=low` and a modest `6,651`-character study text, `10` questions already consumed **`43.86s`** (~49% of the `90s` request budget), while `20`, `30`, and `40` questions **100% timed out at `90.1s`**.
2. **Upstream Demand Variance:** `gemini-4-hydrogen` also showed high-demand `503` spikes (`84.95s` on `count=2`), leaving almost zero latency headroom for monolithic unary JSON requests.
3. **Recommended Architecture:**
   - **Short term (lowest complexity):** Cap single-request AI generation at **`10` questions per call** and use **multi-batch generation** (e.g., `2 × 10` for 20 questions, `4 × 10` for 40 questions, passing prior question stems or running `validate_and_deduplicate_questions()` across batches to prevent duplicates).
   - **Long term (highest reliability):** Pair smaller batches (`<= 10` questions) with **Interactions API background execution (`background=True`, `store=True`) and async status polling (`interactions.get`)**, eliminating 60s–90s HTTP read-timeout ceilings entirely and allowing progress feedback in the UI.
