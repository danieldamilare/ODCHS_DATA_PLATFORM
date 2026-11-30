import os
import json
import traceback
from time import perf_counter

from google import genai
from google.genai import types
from pydantic import ValidationError
from PIL import Image
from tenacity import (
    retry,
    stop_after_attempt,
    wait_exponential,
    retry_if_exception_type,
    retry_if_exception,
    before_sleep_log,
)
import logging

from app.enrollment.llm.prompt import SYSTEM_PROMPT
from app.enrollment.schema import OCRResponse
from app import kv
from flask import current_app

logger = logging.getLogger(__name__)

GEMINI_CIRCUIT = "Gemini:circuit_breaker"
CIRCUIT_BREAKER_SECONDS = 180

MODEL_NAME = "gemini-3.5-flash-lite"


class LLMExtractionFailed(Exception):
    pass


class ServerConnectionError(Exception):
    pass


class RateLimitExceeded(Exception):
    """Raised when retries are exhausted specifically due to 429/quota errors.
    Distinct from LLMExtractionFailed so callers (e.g. the celery task) can
    retry later instead of treating it as a permanent per-form failure."""

    pass


def _is_transient(exc: BaseException) -> bool:
    err_text = str(exc).lower()
    return any(
        s in err_text
        for s in (
            "ssl",
            "eof",
            "503",
            "unavailable",
            "timeout",
            "connection",
            "disconnected",
            "reset",
        )
    )


def _is_rate_limited(exc: BaseException) -> bool:
    err_text = str(exc).lower()
    return "429" in err_text or "quota" in err_text or "rate limit" in err_text


def _is_retryable(exc: BaseException) -> bool:
    return _is_transient(exc) or _is_rate_limited(exc)


@retry(
    stop=stop_after_attempt(5),
    wait=wait_exponential(multiplier=1, min=2, max=30),
    retry=(
        retry_if_exception_type(
            (ValidationError, json.JSONDecodeError, LLMExtractionFailed)
        )
        | retry_if_exception(_is_retryable)
    ),
    before_sleep=before_sleep_log(logger, logging.WARNING),
    reraise=True,
)
def _call_gemini(image_path: str) -> OCRResponse:
    if kv.get(GEMINI_CIRCUIT):
        raise ServerConnectionError("Server is currently down. Gently waiting")

    client = genai.Client(
        api_key=current_app.config["GEMINI_API_KEY"],
        http_options=types.HttpOptions(timeout=60000),
    )
    config = types.GenerateContentConfig(
        system_instruction=SYSTEM_PROMPT,
        temperature=0,
        candidate_count=1,
        response_mime_type="application/json",
        response_schema=OCRResponse,
        media_resolution="MEDIA_RESOLUTION_HIGH",
    )

    with open(image_path, "rb") as f:
        image_bytes = f.read()

    t0 = perf_counter()
    response = client.models.generate_content(
        model=MODEL_NAME,
        contents=[
            types.Part.from_bytes(data=image_bytes, mime_type="image/webp"),
            "Extract data from the image",
        ],
        config=config,
    )
    print(f"Gemini call took {perf_counter() - t0:.3f}s")

    if not response.text:
        raise LLMExtractionFailed("Empty response text from Gemini")

    try:
        return OCRResponse.model_validate_json(response.text)
    except (ValidationError, json.JSONDecodeError):
        raise


def gemini_client(image_path: str) -> OCRResponse:
    if kv.get(GEMINI_CIRCUIT):
        raise ServerConnectionError("Server is currently down. Gently waiting")
    try:
        return _call_gemini(image_path)
    except Exception as e:
        if _is_transient(e):
            kv.setex(GEMINI_CIRCUIT, CIRCUIT_BREAKER_SECONDS, "Server error")
            raise ServerConnectionError(f"Gemini server is unstable: {e}") from e

        if _is_rate_limited(e):
            raise RateLimitExceeded(f"Rate limited after retries: {e}") from e

        print("Gemini extraction failed: ", e, traceback.format_exc())
        raise LLMExtractionFailed(f"Max retries exceeded: {e}") from e
