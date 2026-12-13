# ExamForge AI

> Your intelligent companion for smarter exam preparation.

ExamForge AI is a college-level AI-powered examination preparation platform.  
This repository currently implements **Stage 6 — Database Persistence and Performance Analytics** on top of Stages 1–5.

## Project Structure

```text
ExamforgeAI/
├── backend/
│   ├── main.py             # FastAPI app, API routes, DB startup initialization, static serving
│   ├── database.py         # SQLite DatabaseManager, schema creation, foreign keys, transactions
│   ├── exam_store.py       # ExamSessionStore interface, SQLiteExamSessionStore, InMemoryExamSessionStore
│   ├── grading_engine.py   # Authoritative exam session lifecycle, validation, grading, recovery
│   ├── analytics.py        # SQLite-backed overview, chronological trends, and topic analytics
│   ├── pdf_processor.py    # PDF validation and PyMuPDF text extraction
│   ├── question_engine.py  # Question schema, validation, QuestionProvider interface, DemoQuestionProvider
│   └── demo_questions.py   # Curated 16-question sample MCQ bank (Demo Mode)
├── data/
│   └── examforge.db        # Auto-created SQLite database (outside served frontend/, ignored by Git)
├── frontend/
│   ├── index.html          # Homepage, PDF upload UI, exam workspace, results & analytics dashboard
│   ├── css/
│   │   └── style.css       # Responsive academic-tech styling, charts, history table, review UI
│   └── js/
│       └── app.js          # Health checks, PDF upload, exam recovery, grading & analytics UI
├── requirements.txt        # Python dependencies
├── .gitignore              # Git ignore rules
└── README.md               # Project documentation
```

## Getting Started (Windows PowerShell)

### 1. Create and activate a virtual environment

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
```

### 2. Install dependencies

```powershell
pip install -r requirements.txt
```

### 3. Run the application

```powershell
uvicorn backend.main:app --reload
```

Open your browser and visit:

- **Homepage:** `http://127.0.0.1:8000`
- **Health Check API:** `http://127.0.0.1:8000/api/health`
- **Demo Questions API:** `http://127.0.0.1:8000/api/questions/demo?count=10`
- **Interactive API Docs:** `http://127.0.0.1:8000/docs`

---

## Stage 3: Question Generation Engine (Demo Mode)

### Architecture Overview

- **Canonical Question Schema (`Question`)**: Backend validation enforces `id`, `question`, `options` (exactly 4 unique strings), `correct_answer` (verified to match one option), `explanation`, `topic`, and `difficulty`. `GET /api/questions/demo` exposes only client-safe fields (`id`, `question`, `options`, `topic`, `difficulty`) while keeping `correct_answer` and `explanation` exclusively on the backend.
- **Provider Abstraction (`QuestionProvider`)**: `QuestionEngine` delegates to a pluggable `QuestionProvider`. Today `DemoQuestionProvider` serves validated questions from `backend/demo_questions.py`. In a future stage, an AI provider (e.g., Gemini) can implement the same `QuestionProvider` interface without changing the API contract or frontend exam UI.
- **Validation & Deduplication**: `validate_question()` and `validate_and_deduplicate_questions()` verify schema integrity and prevent duplicate question IDs or prompts within any response.

### API Endpoint: `GET /api/questions/demo`

- **Query Parameters**:
  - `count` (integer, optional, default `10`, allowed range `1..100`): Number of unique demo questions requested.
- **Behavior**:
  - Requests between `1` and `16` return the exact requested number of unique questions (`truncated: false`).
  - Requests above `16` (the size of the current demo bank) gracefully return all `16` available unique questions with `truncated: true` and an explanatory `message`.
  - Invalid counts (`< 1` or `> 100`) return HTTP `400 Bad Request`.

#### Testing with PowerShell

```powershell
Invoke-RestMethod -Uri "http://127.0.0.1:8000/api/questions/demo?count=10"
```

#### Example JSON Response

```json
{
  "success": true,
  "mode": "demo",
  "is_demo": true,
  "source": "demo_question_bank",
  "provider": "DemoQuestionProvider",
  "notice": "DEMO MODE: These sample questions come from a built-in demo question bank and are NOT generated from your uploaded PDF.",
  "requested_count": 2,
  "returned_count": 2,
  "available_count": 16,
  "truncated": false,
  "message": "Loaded 2 demo question(s).",
  "questions": [
    {
      "id": "demo-py-01",
      "question": "Which built-in Python data type is immutable once created?",
      "options": ["list", "dict", "tuple", "set"],
      "topic": "Python Fundamentals",
      "difficulty": "easy"
    },
    {
      "id": "demo-db-02",
      "question": "Which SQL clause is used to filter rows returned by a SELECT query based on a condition?",
      "options": ["ORDER BY", "GROUP BY", "WHERE", "INSERT INTO"],
      "topic": "Database Fundamentals",
      "difficulty": "easy"
    }
  ]
}
```

### Demo Questions vs. Future AI-Generated Questions

- **Current (Demo Mode):** Questions come strictly from the static 16-question sample bank in `backend/demo_questions.py` covering Python fundamentals, data structures, programming concepts, and database fundamentals. They are **not** generated from the PDF you upload in Stage 2.
- **Future AI Stage:** Once an external AI service (such as Gemini) is integrated behind a separate `QuestionProvider` implementation, extracted PDF text from Stage 2 will be passed to the AI provider to generate custom questions while keeping the exact same `Question` JSON schema.

### Current Limitations

- **Single Local/Demo User Scope (No Authentication Yet):** All exam records and analytics are scoped to `DEFAULT_USER_SCOPE = "local_demo_user"` via the `user_scope` column on `exams`. Individual student accounts and authentication are not implemented yet.
- **No External AI Integration:** No API keys or external LLM calls are wired yet; questions are limited to the 16-question demo bank.
- **No PDF-to-Question Link Yet:** Uploading a PDF extracts text for preview, while examinations load static demo MCQs independently.

---

## Stage 6: SQLite Persistence & Performance Analytics

### SQLite Architecture & Location

- **Database Location:** `data/examforge.db` (created automatically on FastAPI startup outside `frontend/`, so it is never served as a static asset).
- **Concurrency & Safety:** Uses Python's built-in `sqlite3` with `PRAGMA foreign_keys = ON`, `PRAGMA journal_mode = WAL`, parameterized queries (`?`), and explicit `BEGIN IMMEDIATE` / `COMMIT` / `ROLLBACK` transactions for exam creation and submission.
- **Database Schema:**
  - **`exams`**: Stores `id` (PK), `user_scope`, `status` (`active` / `submitted` / `expired`), provider metadata, `total_questions`, `duration_minutes`, `started_at`, `expires_at`, `submitted_at`, `submission_reason`, `score`, `total_marks`, `percentage`, `accuracy`, `correct_count`, `incorrect_count`, and `unanswered_count`.
  - **`exam_questions`**: Stores the immutable per-exam question snapshot (`id`, `exam_id` FK, `question_order`, `question_id`, `question_text`, `options_json`, `correct_answer`, `explanation`, `topic`, `difficulty`) so historical reviews remain accurate even if the demo bank changes.
  - **`submitted_answers`**: Stores `id`, `exam_id` FK, `question_id`, `selected_answer`, `is_correct`, and `status` (`correct` / `incorrect` / `unanswered`).
  - **Indexes:** `idx_exams_scope_status_time`, `idx_exam_questions_exam_order`, and `idx_submitted_answers_exam_qid`.

### Persistence & Recovery Behaviour

- Starting an exam persists the `exams` row and its `exam_questions` snapshot atomically.
- Submitting an exam validates inputs, checks expiration, updates `exams` to `'submitted'`, and inserts all `submitted_answers` inside one transaction. Duplicate submissions return the stored result unchanged.
- Active non-expired exams survive FastAPI restarts and can be recovered via `GET /api/exams/{exam_id}/recover` (which never exposes `correct_answer` or `explanation`).

### Analytics Calculations (`backend/analytics.py`)

All analytics are queried from completed (`status = 'submitted'`) rows for the active `user_scope`:
- **Average Score & Percentage:** `AVG(score)` and `AVG(percentage)` (`0.0` when empty).
- **Highest Score:** `MAX(score)` (`0` when empty).
- **Overall Attempted Accuracy:** `(SUM(correct_count) / SUM(correct_count + incorrect_count)) * 100` (`0.0` when 0 questions attempted).
- **Trends Over Time:** Chronological sequence of completed exam scores/percentages.
- **Topic-Wise Performance:** Aggregates `exam_questions` joined with `submitted_answers`, computing `correct_answers / attempted_questions * 100` per topic and ranking `strongest_topics` and `weakest_topics`.

### Stage 6 API Endpoints

- `GET /api/exams/history?limit=10&offset=0` — Paginated examination history (recent first).
- `GET /api/exams/history/{exam_id}` — Full persisted results and question-wise review for a submitted exam (`400` if still active).
- `GET /api/exams/{exam_id}/recover` — Recovers an active, non-expired exam without exposing answer keys.
- `GET /api/analytics` — Overview KPIs, score trends, and cross-exam topic analysis.

---

## Stage 5: Backend Grading & Results Dashboard

### Architecture & Security

- **Authoritative Session Store (`backend/exam_store.py`):** `ExamService` stores each started exam (`exam_id`, ordered `Question` list with `correct_answer` and `explanation`, `expires_at`, and graded result) inside `InMemoryExamSessionStore` (abstracted by `ExamSessionStore` for future SQLite support).
- **Pre-Submission Answer-Key Protection:** `POST /api/exams/start` and `GET /api/questions/demo` strip `correct_answer` and `explanation`, returning only `id`, `question`, `options`, `topic`, and `difficulty`.
- **Server-Side Validation & Grading (`backend/grading_engine.py`):**
  - Rejects unknown `exam_id` (`404`), invalid question IDs (`400`), invalid option values (`400`), and expired sessions (`400`, with a 3-second clock-skew grace for `"timeout"` auto-submissions).
  - Grades strictly on the backend (`1` mark per question), computing `percentage` (`marks_obtained / total_marks * 100`) and attempted `accuracy` (`correct_answers / attempted_questions * 100`).
  - **Idempotent Duplicate Submission:** Repeated calls to `POST /api/exams/submit` for an already-submitted `exam_id` return the stored `grading_result` with `duplicate_submission: true` without recalculating or altering scores.

### Stage 5 API Endpoints

- **`POST /api/exams/start`** — Creates a timed exam session and returns `exam_id`, `expires_at`, and client-safe questions:

  ```powershell
  Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/exams/start" -ContentType "application/json" -Body '{"question_count": 5, "duration_minutes": 10}'
  ```

- **`POST /api/exams/submit`** — Validates and grades `{ exam_id, answers, submission_reason }`, returning `summary`, `topic_analysis`, and `question_review` (including `selected_answer`, `correct_answer`, `explanation`, and `status`):

  ```powershell
  Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8000/api/exams/submit" -ContentType "application/json" -Body '{"exam_id": "exam-123", "answers": {}, "submission_reason": "manual"}'
  ```

---

## Stage 4: Examination Interface

- **Exam Configuration:** Users can choose the number of questions (`5`, `10`, `16`, `20`) and exam duration (`1`, `5`, `10`, `15`, `30` minutes) before clicking **Start Examination**.
- **Countdown Timer:** Starts when questions load, displays `MM:SS` remaining (clamped at `00:00`), highlights low remaining time (`<= 60s`), stops any prior interval to prevent duplicate timers, and triggers automatic submission at `00:00`.
- **Navigation & Question Palette:** Supports **Previous** / **Next** buttons and direct jumping via a numbered palette displaying distinct visual states for **Current**, **Answered**, and **Unanswered** questions while preserving selections per `questionId`.
- **Confirmation & Submission Locking:** Clicking **Submit Examination** opens a confirmation `<dialog>` showing answered and unanswered counts with an option to return to the exam; confirming (or timing out) stops the timer, locks all inputs, and shows a neutral submission summary without exposing answer keys or scores.

---

## Stage 1 & Stage 2 Endpoint Reference

- **Health Check (`GET /api/health`)**:

  ```powershell
  Invoke-RestMethod -Uri http://127.0.0.1:8000/api/health
  ```

- **PDF Upload & Text Extraction (`POST /api/upload`)**:

  ```powershell
  curl.exe -X POST -F "file=@sample.pdf;type=application/pdf" http://127.0.0.1:8000/api/upload
  ```
