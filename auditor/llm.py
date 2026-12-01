"""The only place that talks to the Claude API.

Any failure (API error, refusal, truncation, unparseable output) raises LLMError.
It never falls back to a default verdict (SAAF Guard rule 2).
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Protocol, TypeVar

from pydantic import BaseModel, ValidationError

from .guard import unique_json_fields

T = TypeVar("T", bound=BaseModel)

DEFAULT_MODEL = "claude-opus-5-5"
RESPONSE_BLOCK_TYPES = {"text", "thinking", "redacted_thinking", "fallback"}


class LLMError(RuntimeError):
    pass


@dataclass
class CallMeta:
    model: str
    request_id: str
    stop_reason: str
    input_tokens: int
    output_tokens: int


class LLM(Protocol):
    def call(self, system: str, user: str, schema: type[T]) -> tuple[T, CallMeta]: ...


class ClaudeLLM:
    def __init__(self, model: str | None = None, effort: str = "high"):
        import anthropic  # imported lazily so tests and --dry-run need no SDK credentials

        self._anthropic = anthropic
        # The pinned SDK exposes this option to validate the HTTP response envelope before parsing.
        self.client = anthropic.Anthropic(_strict_response_validation=True)
        self.model = model or os.environ.get("AUDITOR_MODEL", DEFAULT_MODEL)
        self.effort = effort

    def call(self, system: str, user: str, schema: type[T]) -> tuple[T, CallMeta]:
        a = self._anthropic
        try:
            resp = self.client.beta.messages.parse(
                model=self.model,
                max_tokens=16000,
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",  # on a policy decline the API retries on a fallback model
                output_config={"effort": self.effort},
                system=system,
                messages=[{"role": "user", "content": user}],
                output_format=schema,
            )
        except (a.APIResponseValidationError, ValidationError, json.JSONDecodeError) as e:
            raise LLMError("Model output did not match the expected schema.") from e
        except a.AuthenticationError as e:
            raise LLMError("Authentication failed: check ANTHROPIC_API_KEY.") from e
        except TypeError as e:
            if "authentication" in str(e).lower():
                raise LLMError("No Claude credentials found: set ANTHROPIC_API_KEY (see .env.example).") from e
            raise
        except a.RateLimitError as e:
            raise LLMError("Rate limited by the API; retry later.") from e
        except a.APIStatusError as e:
            raise LLMError(f"API error {e.status_code}.") from e
        except a.APIConnectionError as e:
            raise LLMError("Could not reach the API (network).") from e

        stop = getattr(resp, "stop_reason", None)
        if stop == "refusal":
            raise LLMError("The model declined the request (refusal); no verdict produced.")
        if stop == "max_tokens":
            raise LLMError("Output truncated at max_tokens; no verdict produced.")
        if stop != "end_turn":
            raise LLMError("Model did not complete a structured response.")
        content = resp.content
        if any(block.type not in RESPONSE_BLOCK_TYPES for block in content):
            raise LLMError("Unexpected model response content for a tool-free request.")
        parsed = getattr(resp, "parsed_output", None)
        text_blocks = [block for block in content if block.type == "text"]
        if len(text_blocks) != 1 or not isinstance(parsed, schema):
            raise LLMError("Model output did not match the expected schema.")
        try:
            json.loads(text_blocks[0].text, object_pairs_hook=unique_json_fields)
        except ValueError as e:
            raise LLMError("Model output must contain one JSON object with unique fields.") from e

        model = getattr(resp, "model", None)
        usage = getattr(resp, "usage", None)
        input_tokens = getattr(usage, "input_tokens", None)
        output_tokens = getattr(usage, "output_tokens", None)
        if not isinstance(model, str) or not model.strip() or any(
            type(tokens) is not int or tokens < 0 for tokens in (input_tokens, output_tokens)
        ):
            raise LLMError("Model response is missing valid model or usage metadata.")
        meta = CallMeta(model, getattr(resp, "_request_id", "") or "", stop, input_tokens, output_tokens)
        return parsed, meta
