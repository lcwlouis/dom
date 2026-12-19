"""The one judge client for Dom's offline evals (room style, cross-chat step 2, inner life; ordering plan §8, item 3).

It calls the owner's Anthropic API, never OpenRouter, with Sonnet 5.5 or Haiku 5.5 only (never Opus or Fable), stops
before a call could take a run past its spend cap, and reads the key from the environment at run time. The key is never
written anywhere, logged, put in an error or shown by `repr`. The bot never imports this module."""

from __future__ import annotations

import json
import os
import re

import httpx

from dom.anthropic_api import ANTHROPIC_VERSION, canonical_model, thinking_off
from dom.usage import anthropic_cost

KEY_ENV = "ANTHROPIC_API_KEY"
ALLOWED_MODELS = frozenset(("claude-haiku-5-5", "claude-sonnet-5-5"))
DEFAULT_CAP_USD = 2.0
URL = "https://api.anthropic.com/v1/messages"
CHARS_PER_TOKEN = 1  # a worst case (CJK text and emoji can be a token a character), so the cap is never passed


_LINK = re.compile(
    r"(?:https?://|www\.)\S+|\b[\w-]+(?:\.[\w-]+)+/\S*"
    r"|\b(?:[\w-]+\.)+(?:com|net|org|sg|my|io|co|me|app|dev|ai|ly|gg|xyz|info|edu|gov|uk|us|tv|to)\b",
    re.IGNORECASE,
)
_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b")
_HANDLE = re.compile(r"(?<![\w@])@\w{3,}")
_PHONE = re.compile(r"(?<!\w)\+?\d[\d\s.-]{6,}\d(?!\w)")


def mask(text: str) -> str:
    """Links, e-mail addresses, Telegram usernames and phone numbers masked (owner decision 3; names in text stay), so
    what a judge reads carries no contact details."""
    text = _EMAIL.sub("[email]", text)
    text = _LINK.sub("[link]", text)
    text = _HANDLE.sub("[handle]", text)
    return _PHONE.sub("[phone]", text)


class JudgeRefused(ValueError):
    """The judge will not run: no key, or a model outside ALLOWED_MODELS."""


class SpendCapReached(RuntimeError):
    """The next call could take the run past its cap, so it was not made."""


class JudgeError(RuntimeError):
    """The API refused a call or answered with nothing usable. The message never holds the key."""


def check_model(model: str) -> str:
    name = canonical_model(model)
    if name not in ALLOWED_MODELS:
        raise JudgeRefused(f"the judge runs only on {', '.join(sorted(ALLOWED_MODELS))}, not {model!r}")
    return name


class JudgeClient:
    """Plain Messages API calls with a running spend total. `transport` is for tests (httpx.MockTransport)."""

    def __init__(
        self, *, cap_usd: float = DEFAULT_CAP_USD, api_key: str | None = None,
        transport: httpx.BaseTransport | None = None, timeout: float = 60.0,
    ):
        key = os.environ.get(KEY_ENV, "") if api_key is None else api_key
        if not key.strip():
            raise JudgeRefused(f"a live judge run needs {KEY_ENV} in the environment")
        if cap_usd <= 0:
            raise JudgeRefused("the spend cap must be above zero")
        self.__key = key.strip()
        self.cap = cap_usd
        self.spent = 0.0
        self.calls = 0
        self._http = httpx.Client(transport=transport, timeout=timeout)

    def __repr__(self) -> str:
        return f"JudgeClient(cap=${self.cap:.2f}, spent=${self.spent:.4f}, calls={self.calls})"

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> JudgeClient:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def worst_case(self, model: str, system: str, prompt: str, max_tokens: int, schema: dict | None = None) -> float:
        """The most a call could cost: its prompt and its schema (as canonical JSON) at a cautious token estimate, and
        every output token used."""
        shape = json.dumps(schema, sort_keys=True, separators=(",", ":")) if schema is not None else ""
        tokens = (len(system) + len(prompt) + len(shape)) // CHARS_PER_TOKEN + 50
        return anthropic_cost(model, {"input_tokens": tokens, "output_tokens": max_tokens})[0]

    def ask(self, model: str, system: str, prompt: str, *, max_tokens: int = 400, schema: dict | None = None) -> str:
        """The model's text answer. Raises SpendCapReached before a call that could pass the cap. With `schema` the
        answer is constrained to JSON matching it (structured outputs; the API rejects `minimum`/`maximum`, so ranges
        are the caller's to check)."""
        model = check_model(model)
        if self.spent + self.worst_case(model, system, prompt, max_tokens, schema) > self.cap:
            raise SpendCapReached(f"stopped at ${self.spent:.4f} of the ${self.cap:.2f} cap after {self.calls} calls")
        body = {
            "model": model, "max_tokens": max_tokens, "system": system,
            "messages": [{"role": "user", "content": prompt}],
        }
        if (off := thinking_off(model)) is not None:  # a judge answers, it doesn't think: thinking ate the whole budget
            body["thinking"] = off
        if schema is not None:
            body["output_config"] = {"format": {"type": "json_schema", "schema": schema}}
        headers = {"x-api-key": self.__key, "anthropic-version": ANTHROPIC_VERSION, "content-type": "application/json"}
        failure = None
        try:
            response = self._http.post(URL, json=body, headers=headers)
        except httpx.HTTPError as exc:
            failure = type(exc).__name__  # raised outside this block, so no context carries the request's headers
        if failure is not None:
            raise JudgeError(f"no answer from the API ({failure})")
        self.calls += 1
        if response.status_code != 200:
            raise JudgeError(f"the API answered {response.status_code}")
        text = None
        try:
            data = response.json()
            self.spent += anthropic_cost(model, data.get("usage") or {})[0]  # counted before the answer is read
            text = "".join(block.get("text", "") for block in data.get("content", []) if block.get("type") == "text")
        except (ValueError, AttributeError, TypeError):
            pass
        if text is None:
            raise JudgeError("the API's answer could not be read")
        return text
