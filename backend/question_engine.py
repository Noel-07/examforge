"""Modular MCQ question engine for ExamForge AI (Stage 3).

Defines:
- The canonical `Question` schema and validation logic
- A `QuestionProvider` interface so future AI providers (such as Gemini) can
  plug into the same response contract without changing the API or UI
- `DemoQuestionProvider` backed by the built-in demo question bank
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass
import random
from typing import Mapping, Sequence

from backend.demo_questions import DEMO_QUESTION_BANK

ALLOWED_DIFFICULTIES = {"easy", "medium", "hard"}
REQUIRED_OPTION_COUNT = 4
DEFAULT_QUESTION_COUNT = 10
MAX_REQUESTABLE_COUNT = 100


class QuestionEngineError(Exception):
    """Error raised when question parameters or question data are invalid."""

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.message = message
        self.status_code = status_code


@dataclass(frozen=True)
class Question:
    """Canonical multiple-choice question schema kept exclusively on the backend."""

    id: str
    question: str
    options: list[str]
    correct_answer: str
    explanation: str
    topic: str
    difficulty: str


@dataclass(frozen=True)
class QuestionBatchResult:
    """Structured response returned by the question engine."""

    success: bool
    mode: str
    is_demo: bool
    source: str
    provider: str
    notice: str
    requested_count: int
    returned_count: int
    available_count: int
    truncated: bool
    message: str
    questions: list[Question]

    def to_public_dict(self) -> dict[str, object]:
        """Serialize the batch for API clients without exposing answer keys."""
        public_questions = [
            {
                "id": q.id,
                "question": q.question,
                "options": list(q.options),
                "topic": q.topic,
                "difficulty": q.difficulty,
            }
            for q in self.questions
        ]
        return {
            "success": self.success,
            "mode": self.mode,
            "is_demo": self.is_demo,
            "source": self.source,
            "provider": self.provider,
            "notice": self.notice,
            "requested_count": self.requested_count,
            "returned_count": self.returned_count,
            "available_count": self.available_count,
            "truncated": self.truncated,
            "message": self.message,
            "questions": public_questions,
        }


def _require_non_empty_text(value: object, field_name: str, question_ref: str) -> str:
    """Ensure a question field is a non-empty string."""
    if not isinstance(value, str) or not value.strip():
        raise QuestionEngineError(
            f"Invalid question '{question_ref}': '{field_name}' must be a non-empty string.",
            status_code=500,
        )
    return value.strip()


def validate_question(raw_question: Mapping[str, object]) -> Question:
    """Validate a raw question dictionary and return a normalized `Question`."""
    if not isinstance(raw_question, Mapping):
        raise QuestionEngineError(
            "Invalid question entry: expected a mapping/dictionary.",
            status_code=500,
        )

    raw_id = raw_question.get("id")
    question_ref = str(raw_id) if raw_id else "<unknown>"

    question_id = _require_non_empty_text(raw_id, "id", question_ref)
    question_text = _require_non_empty_text(raw_question.get("question"), "question", question_id)
    explanation = _require_non_empty_text(raw_question.get("explanation"), "explanation", question_id)
    topic = _require_non_empty_text(raw_question.get("topic"), "topic", question_id)
    difficulty = _require_non_empty_text(raw_question.get("difficulty"), "difficulty", question_id).lower()

    if difficulty not in ALLOWED_DIFFICULTIES:
        raise QuestionEngineError(
            f"Invalid question '{question_id}': difficulty '{difficulty}' must be one of {sorted(ALLOWED_DIFFICULTIES)}.",
            status_code=500,
        )

    raw_options = raw_question.get("options")
    if not isinstance(raw_options, Sequence) or isinstance(raw_options, (str, bytes)):
        raise QuestionEngineError(
            f"Invalid question '{question_id}': 'options' must be a list of four strings.",
            status_code=500,
        )

    options = [_require_non_empty_text(opt, "options", question_id) for opt in raw_options]
    if len(options) != REQUIRED_OPTION_COUNT:
        raise QuestionEngineError(
            f"Invalid question '{question_id}': expected {REQUIRED_OPTION_COUNT} options, got {len(options)}.",
            status_code=500,
        )

    if len({opt.casefold() for opt in options}) != REQUIRED_OPTION_COUNT:
        raise QuestionEngineError(
            f"Invalid question '{question_id}': all four options must be unique.",
            status_code=500,
        )

    correct_answer = _require_non_empty_text(
        raw_question.get("correct_answer"), "correct_answer", question_id
    )
    if correct_answer not in options:
        raise QuestionEngineError(
            f"Invalid question '{question_id}': 'correct_answer' must match one of the four options.",
            status_code=500,
        )

    return Question(
        id=question_id,
        question=question_text,
        options=options,
        correct_answer=correct_answer,
        explanation=explanation,
        topic=topic,
        difficulty=difficulty,
    )


def validate_and_deduplicate_questions(
    raw_questions: Sequence[Mapping[str, object]],
) -> list[Question]:
    """Validate all questions and remove duplicates by ID or question text."""
    validated: list[Question] = []
    seen_ids: set[str] = set()
    seen_prompts: set[str] = set()

    for entry in raw_questions:
        question = validate_question(entry)
        normalized_prompt = question.question.casefold()

        if question.id in seen_ids or normalized_prompt in seen_prompts:
            continue

        seen_ids.add(question.id)
        seen_prompts.add(normalized_prompt)
        validated.append(question)

    return validated


class QuestionProvider(ABC):
    """Abstract provider interface for demo and future AI question generators."""

    mode: str
    is_demo: bool
    source: str
    notice: str

    @property
    def provider_name(self) -> str:
        return self.__class__.__name__

    @abstractmethod
    def get_questions(self, count: int) -> QuestionBatchResult:
        """Return up to `count` validated, non-duplicate questions."""


class DemoQuestionProvider(QuestionProvider):
    """Serves validated sample MCQs from the built-in demo question bank."""

    mode = "demo"
    is_demo = True
    source = "demo_question_bank"
    notice = (
        "DEMO MODE: These sample questions come from a built-in demo question bank "
        "and are NOT generated from your uploaded PDF."
    )

    def __init__(
        self,
        question_bank: Sequence[Mapping[str, object]] | None = None,
        shuffle: bool = True,
    ) -> None:
        self._raw_bank = DEMO_QUESTION_BANK if question_bank is None else question_bank
        self._shuffle = shuffle

    def get_questions(self, count: int) -> QuestionBatchResult:
        if count < 1:
            raise QuestionEngineError(
                "Requested question count must be at least 1.",
                status_code=400,
            )
        if count > MAX_REQUESTABLE_COUNT:
            raise QuestionEngineError(
                f"Requested question count cannot exceed {MAX_REQUESTABLE_COUNT}.",
                status_code=400,
            )

        unique_questions = validate_and_deduplicate_questions(self._raw_bank)
        available_count = len(unique_questions)

        if available_count == 0:
            raise QuestionEngineError(
                "No valid demo questions are currently available.",
                status_code=500,
            )

        selected_count = min(count, available_count)
        if self._shuffle:
            selected = random.sample(unique_questions, selected_count)
        else:
            selected = unique_questions[:selected_count]

        truncated = count > available_count
        if truncated:
            message = (
                f"Requested {count} demo questions, but only {available_count} unique "
                f"questions are available. Returning all {available_count}."
            )
        else:
            message = f"Loaded {selected_count} demo question(s)."

        return QuestionBatchResult(
            success=True,
            mode=self.mode,
            is_demo=self.is_demo,
            source=self.source,
            provider=self.provider_name,
            notice=self.notice,
            requested_count=count,
            returned_count=selected_count,
            available_count=available_count,
            truncated=truncated,
            message=message,
            questions=selected,
        )


class QuestionEngine:
    """Coordinates question retrieval through a pluggable QuestionProvider."""

    def __init__(self, provider: QuestionProvider | None = None) -> None:
        self._provider = provider or DemoQuestionProvider()

    def generate(self, count: int = DEFAULT_QUESTION_COUNT) -> QuestionBatchResult:
        """Fetch validated questions from the configured provider."""
        return self._provider.get_questions(count)
