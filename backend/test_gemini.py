"""Isolated Gemini API connection test for ExamForge AI.

Reads GEMINI_API_KEY and GEMINI_MODEL from the root `.env` file using
python-dotenv, calls the Gemini API using Google's official `google-genai` SDK,
prints the generated response, and handles common errors without exposing keys.
"""

from pathlib import Path
import os
import sys

from dotenv import load_dotenv
from google import genai
from google.genai import errors

try:
    import httpx
except ImportError:  # pragma: no cover - httpx is a transitive dep of google-genai
    httpx = None

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = PROJECT_ROOT / ".env"
TEST_PROMPT = (
    "Generate one beginner-level multiple-choice question about Python variables. "
    "Return the question and four options."
)


def redact_secret(text: str, secret: str) -> str:
    """Remove any accidental occurrences of the API key from error output."""
    if secret and secret in text:
        return text.replace(secret, "[REDACTED]")
    return text


def format_api_error(exc: errors.APIError, model_name: str, api_key: str) -> str:
    """Translate google-genai APIError codes into clear troubleshooting messages."""
    code = getattr(exc, "code", None)
    raw_message = str(getattr(exc, "message", None) or exc)
    safe_message = redact_secret(raw_message, api_key)
    lower_msg = safe_message.lower()

    if code in (401, 403) or "api key" in lower_msg or "permission" in lower_msg:
        return (
            f"Authentication error (HTTP {code}): Invalid or unauthorized GEMINI_API_KEY. "
            "Verify your key in .env."
        )
    if code == 404 or "not found" in lower_msg:
        return (
            f"Model unavailable (HTTP {code}): Model '{model_name}' was not found or is "
            "not accessible with this API key. Check GEMINI_MODEL in .env."
        )
    if code == 429 or "quota" in lower_msg or "resource_exhausted" in lower_msg:
        return (
            f"Quota exceeded (HTTP {code}): Gemini API rate limit or quota reached. "
            "Check your API quota/billing or retry later."
        )
    if isinstance(code, int) and code >= 500:
        return f"Gemini service error (HTTP {code}): {safe_message}"

    return f"Gemini API error (HTTP {code}): {safe_message}"


def load_configuration() -> tuple[str, str]:
    """Load and validate GEMINI_API_KEY and GEMINI_MODEL from the root .env file."""
    if not ENV_FILE.is_file():
        raise RuntimeError(
            f"Missing .env file at '{ENV_FILE}'. Create it with GEMINI_API_KEY and GEMINI_MODEL."
        )

    load_dotenv(dotenv_path=ENV_FILE, override=False)

    api_key = (os.getenv("GEMINI_API_KEY") or "").strip()
    model_name = (os.getenv("GEMINI_MODEL") or "").strip()

    missing = []
    if not api_key:
        missing.append("GEMINI_API_KEY")
    if not model_name:
        missing.append("GEMINI_MODEL")

    if missing:
        raise RuntimeError(
            f"Missing required environment variable(s) in .env: {', '.join(missing)}"
        )

    return api_key, model_name


def run_connection_test() -> int:
    """Send a single test prompt to the configured Gemini model and print output."""
    try:
        api_key, model_name = load_configuration()
    except RuntimeError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 1

    print(f"Loaded .env configuration (model: {model_name}).")
    print("Sending test prompt to Gemini API...")

    client: genai.Client | None = None
    network_exceptions: tuple[type[BaseException], ...] = (OSError, ConnectionError, TimeoutError)
    if httpx is not None:
        network_exceptions = (*network_exceptions, httpx.HTTPError)

    try:
        client = genai.Client(api_key=api_key)
        interaction = client.interactions.create(
            model=model_name,
            input=TEST_PROMPT,
        )
        response_text = (interaction.output_text or "").strip()
        if not response_text:
            print("Warning: Model responded, but output_text was empty.", file=sys.stderr)
            return 1

        print("\n=== Gemini API Response ===")
        print(response_text)
        print("===========================")
        return 0
    except errors.APIError as exc:
        print(format_api_error(exc, model_name, api_key), file=sys.stderr)
        return 1
    except network_exceptions as exc:
        safe_err = redact_secret(str(exc), api_key)
        print(
            f"Network error while connecting to Gemini API: {safe_err}",
            file=sys.stderr,
        )
        return 1
    except Exception as exc:  # pragma: no cover - defensive fallback
        safe_err = redact_secret(str(exc), api_key)
        print(f"Unexpected error: {safe_err}", file=sys.stderr)
        return 1
    finally:
        if client is not None:
            client.close()


if __name__ == "__main__":
    sys.exit(run_connection_test())
