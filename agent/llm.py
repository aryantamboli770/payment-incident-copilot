from __future__ import annotations

from dataclasses import dataclass
import os
import random
import time
from typing import Protocol

from dotenv import load_dotenv


@dataclass(frozen=True, slots=True)
class LLMResponse:
    text: str
    prompt_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0


class LLMClient(Protocol):
    def generate(self, system_prompt: str, user_prompt: str) -> LLMResponse:
        ...


class GeminiClient:
    """Thin google-genai wrapper with timeout and 429 exponential backoff."""

    def __init__(
        self,
        *,
        env_file: str = ".env.agent",
        timeout_ms: int = 30000,
        max_retries: int = 4,
    ) -> None:
        # Load credentials strictly on host at runtime; never print or log values.
        load_dotenv(env_file, override=False)
        api_key = os.getenv("GEMINI_API_KEY", "").strip()
        model = os.getenv("GEMINI_MODEL", "").strip()
        if not api_key:
            raise RuntimeError("GEMINI_API_KEY is missing in environment / .env.agent")
        if not model:
            raise RuntimeError("GEMINI_MODEL is missing in environment / .env.agent")

        from google import genai
        from google.genai import types

        self._types = types
        self.model = model
        self.max_retries = max_retries
        self._client = genai.Client(
            api_key=api_key,
            http_options={"timeout": timeout_ms},
        )

    def generate(self, system_prompt: str, user_prompt: str) -> LLMResponse:
        last_exc: Exception | None = None
        for attempt in range(self.max_retries + 1):
            try:
                resp = self._client.models.generate_content(
                    model=self.model,
                    contents=user_prompt,
                    config=self._types.GenerateContentConfig(
                        system_instruction=system_prompt,
                        temperature=0.0,
                        response_mime_type="application/json",
                    ),
                )
                usage = getattr(resp, "usage_metadata", None)
                prompt_tok = int(getattr(usage, "prompt_token_count", 0) or 0)
                out_tok = int(getattr(usage, "candidates_token_count", 0) or 0)
                total_tok = int(getattr(usage, "total_token_count", 0) or (prompt_tok + out_tok))
                return LLMResponse(
                    text=resp.text or "",
                    prompt_tokens=prompt_tok,
                    output_tokens=out_tok,
                    total_tokens=total_tok,
                )
            except Exception as exc:
                last_exc = exc
                msg = str(exc).upper()
                is_retryable = (
                    ("429" in msg)
                    or ("RESOURCE_EXHAUSTED" in msg)
                    or ("503" in msg)
                    or ("UNAVAILABLE" in msg)
                )
                if not is_retryable or attempt >= self.max_retries:
                    raise
                delay = (2.0 ** attempt) + random.uniform(0.2, 0.8)
                time.sleep(delay)
        assert last_exc is not None
        raise last_exc
