import base64
import json
import os
import re
from pathlib import Path
from dotenv import load_dotenv
import anthropic

load_dotenv(Path(__file__).parent.parent / ".env")

DEFAULT_MODEL = "claude-sonnet-5-6"
FEEDBACK_MODEL = "claude-haiku-5-5"
# Model for the initial plan + initial write only (Outer's first inner call).
# Revisions and reviewers keep their own models.
INITIAL_DRAFT_MODEL = "claude-opus-5-6"

# Output ceiling. Prose runs ~1.4 tokens per word; the ceiling keeps a runaway
# target from requesting more than the API will return.
_TOKENS_PER_WORD = 1.4
MAX_OUTPUT_TOKENS = 32000


def max_tokens_for(target_length: str, floor: int) -> int:
    """Derive an output budget from a target length like "8,000 words".

    Returns `floor` when no count can be parsed, so an unrecognised target
    behaves exactly as it does today. Never returns less than `floor`.
    """
    match = re.search(r"[\d,]+", target_length or "")
    if not match:
        return floor
    digits = match.group().replace(",", "")
    if not digits:
        return floor
    words = int(digits)
    return max(floor, min(int(words * _TOKENS_PER_WORD), MAX_OUTPUT_TOKENS))

# Thinking can't be turned off on Opus 5.6 or Sonnet 5.6 (`{"type": "disabled"}`
# is a 400), so effort is the only control. Both default to `medium` in the API;
# it is set explicitly so the default can't move under us. Any other model (the
# Haiku 5.5 reviewers, which still accept it, or a test's override) keeps thinking
# disabled. Text extraction reads blocks by type, since a response can open with
# a thinking block.
_EFFORT_BY_MODEL = {
    "claude-opus-5-6": "medium",
    "claude-sonnet-5-6": "low",
}
_THINKING_DISABLED = {"type": "disabled"}

# Thinking counts toward max_tokens even though its text isn't returned, so a
# budget sized for the prose alone would cut the story off. Headroom is only
# billed when used.
THINKING_HEADROOM = 16000

# On a safety-classifier decline, re-run the request on the model Anthropic
# recommends for that refusal category, inside the same call. A false positive
# on dark fiction otherwise kills a run minutes and dollars in.
_FALLBACK_BETA = "server-side-fallback-2026-07-01"

# Haiku 5.5 has no server-side fallback (the API rejects the parameter), so a
# declined reviewer call is re-sent from here.
_REFUSAL_FALLBACK = {FEEDBACK_MODEL: DEFAULT_MODEL}


class RefusalError(RuntimeError):
    """The model (and any fallback) declined the request."""


class StructuredOutputError(RuntimeError):
    """A JSON-schema call came back truncated or unparseable.

    Raised instead of returning a partial dict: a revision plan cut off mid-list
    would silently drop the instructions after the cut.
    """


def _request_params(model: str, max_tokens: int, effort: str = None,
                    schema: dict = None) -> dict:
    """Model-specific thinking / effort / fallback / output-format settings for one call.

    `effort` overrides the model's default level, and is ignored on a model with
    no `_EFFORT_BY_MODEL` entry — those run thinking-disabled, where an effort
    field is not needed. `schema`, when given,
    constrains the response to that JSON schema via `output_config.format`, which
    every model here supports and which shares `output_config` with effort.
    """
    output_format = {"format": {"type": "json_schema", "schema": schema}} if schema else {}
    default = _EFFORT_BY_MODEL.get(model)
    if default is None:
        params = {"max_tokens": max_tokens, "thinking": _THINKING_DISABLED}
        if output_format:
            params["output_config"] = output_format
        return params
    return {
        "max_tokens": max_tokens + THINKING_HEADROOM,
        "output_config": {"effort": effort or default, **output_format},
        "betas": [_FALLBACK_BETA],
        "extra_body": {"fallbacks": "default"},
    }

_IMAGE_MEDIA_TYPES = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".gif": "image/gif",
    ".webp": "image/webp",
}


class BaseAgent:
    """Shared Anthropic client and call logic for all Writing Council agents."""

    def __init__(self, model: str = DEFAULT_MODEL):
        self.model = model
        self.client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])

    @staticmethod
    def _first_text(response) -> str:
        """Return the first text block's text, tolerating a leading non-text
        (e.g. thinking) block. Raises RefusalError on a classifier decline,
        whose content may hold no text at all."""
        if getattr(response, "stop_reason", None) == "refusal":
            details = getattr(response, "stop_details", None)
            category = getattr(details, "category", None) or "unspecified"
            raise RefusalError(
                f"{getattr(response, 'model', 'model')} declined the request "
                f"(refusal category: {category})"
            )
        for block in response.content:
            if getattr(block, "type", None) == "text":
                return block.text
        return response.content[0].text

    def _stream(self, model: str, max_tokens: int, system_prompt: str, content,
                effort: str = None, schema: dict = None):
        """Stream one request and return the final message. Streaming because the
        SDK refuses a non-streaming call whose max_tokens could run past ten
        minutes (~21k tokens), which thinking headroom on a long write crosses.
        A refusal from a model in `_REFUSAL_FALLBACK` is retried once on its
        stand-in, with that model's own settings."""
        with self.client.beta.messages.stream(
            model=model,
            system=system_prompt,
            messages=[{"role": "user", "content": content}],
            **_request_params(model, max_tokens, effort, schema),
        ) as stream:
            response = stream.get_final_message()
        fallback = _REFUSAL_FALLBACK.get(model)
        if fallback and getattr(response, "stop_reason", None) == "refusal":
            print(f"[{type(self).__name__}] {model} declined; retrying on {fallback}.")
            return self._stream(fallback, max_tokens, system_prompt, content,
                                effort, schema)
        return response

    def _send(self, model: str, max_tokens: int, system_prompt: str, content,
              effort: str = None) -> str:
        return self._first_text(
            self._stream(model, max_tokens, system_prompt, content, effort))

    def _call_claude(
        self,
        system_prompt: str,
        user_prompt: str,
        model: str = None,
        max_tokens: int = 8192,
        effort: str = None,
    ) -> str:
        """Send a prompt to Claude and return the text response."""
        return self._send(model or self.model, max_tokens, system_prompt, user_prompt,
                          effort=effort)

    def _call_claude_json(
        self,
        system_prompt: str,
        user_prompt: str,
        schema: dict,
        model: str = None,
        max_tokens: int = 8192,
        effort: str = None,
    ) -> dict:
        """Send a prompt whose response is constrained to `schema`; return the parsed dict.

        A refusal raises RefusalError (via `_first_text`, before any parse). A response
        cut off at max_tokens or otherwise unparseable raises StructuredOutputError.
        """
        response = self._stream(model or self.model, max_tokens, system_prompt,
                                user_prompt, effort, schema)
        text = self._first_text(response)
        if getattr(response, "stop_reason", None) == "schema_enforcement_failed":
            raise StructuredOutputError(
                f"{type(self).__name__}: structured response did not match the schema")
        if getattr(response, "stop_reason", None) == "max_tokens":
            raise StructuredOutputError(
                f"{type(self).__name__}: structured response hit max_tokens "
                f"({max_tokens}) and is incomplete; raise the budget")
        try:
            return json.loads(text)
        except json.JSONDecodeError as exc:
            raise StructuredOutputError(
                f"{type(self).__name__}: structured response was not valid JSON: {exc}"
            ) from exc

    def _call_claude_with_image(
        self,
        system_prompt: str,
        user_prompt: str,
        images: str | list,
        model: str = None,
        max_tokens: int = 8192,
    ) -> str:
        """Send a multimodal prompt (one or more images + text) to Claude and return
        the text response.

        Args:
            images: A file path or http/https URL, or a list of such strings.
        """
        if isinstance(images, str):
            images = [images]

        image_blocks = []
        for image in images:
            if image.startswith(("http://", "https://")):
                image_blocks.append({
                    "type": "image",
                    "source": {"type": "url", "url": image},
                })
            else:
                path = Path(image)
                media_type = _IMAGE_MEDIA_TYPES.get(path.suffix.lower(), "image/jpeg")
                with open(path, "rb") as fh:
                    data = base64.standard_b64encode(fh.read()).decode("utf-8")
                image_blocks.append({
                    "type": "image",
                    "source": {"type": "base64", "media_type": media_type, "data": data},
                })

        content = [*image_blocks, {"type": "text", "text": user_prompt}]
        return self._send(model or self.model, max_tokens, system_prompt, content)
