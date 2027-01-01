"""What both adapters share to stream a structured answer: the data read from the JSON as
it arrives, and the checks the finished answer has to pass."""

import json
import re
from collections.abc import AsyncGenerator
from typing import Any

from pydantic import ValidationError
from pydantic_core import from_json

from py_ai_toolkit.core.domain.errors import LLMAdapterError, LLMRefusalError
from py_ai_toolkit.core.domain.schemas import S

_STRING = re.compile(r'"(?:[^"\\]|\\.)*"?', re.DOTALL)
_CONTROL = re.compile(r"[\x00-\x1f]")


def _read(text: str) -> Any:
    """
    Parses JSON that may end anywhere. A model may write a raw line break or tab inside a
    string, which strict JSON refuses, so on a refusal those are escaped and it tries again.
    """
    try:
        return from_json(text, allow_partial="trailing-strings")
    except ValueError:
        escaped = _STRING.sub(
            lambda string: _CONTROL.sub(
                lambda char: f"\\u{ord(char[0]):04x}", string[0]
            ),
            text,
        )
        return from_json(escaped, allow_partial="trailing-strings")


async def partial_data(
    json_chunks: AsyncGenerator[str, None], written: list[str]
) -> AsyncGenerator[dict[str, Any] | list[Any], None]:
    """
    Yields what the JSON says so far each time that changes, and collects its pieces in
    `written`. Text that is not JSON ends the data but not the reading, so the provider's
    reason for stopping still arrives and `final_model` can name it.
    """
    last: Any = None
    readable = True
    async for chunk in json_chunks:
        written.append(chunk)
        if not readable:
            continue
        text = "".join(written).strip()
        if not text:
            continue
        try:
            data = _read(text)
        except ValueError:
            readable = False
            continue
        if isinstance(data, (dict, list)) and data and data != last:
            last = data
            yield data


def final_model(
    written: list[str],
    response_model: type[S],
    *,
    model: str,
    finish_reason: str | None,
) -> S:
    """
    The validated model of a finished answer.

    Args:
        written (list[str]): The pieces of JSON the model wrote
        response_model (Type[S]): The model the answer has to fit
        model (str): The name of the LLM, for the error messages
        finish_reason (str | None): Why it stopped, in OpenAI's words

    Raises:
        LLMRefusalError: When it stopped with a refusal.
        LLMAdapterError: When the answer was cut off, is missing or does not fit.
    """
    if finish_reason == "content_filter":
        raise LLMRefusalError(f"The model '{model}' refused to answer.")
    if finish_reason == "length":
        raise LLMAdapterError(
            f"The model '{model}' reached its token limit before the answer was complete."
        )
    text = "".join(written)
    if not text.strip():
        raise LLMAdapterError("No response content from the model")
    try:
        # A streamed string may hold a raw line break, which strict JSON refuses.
        data = json.loads(text, strict=False)
        return response_model.model_validate_json(json.dumps(data))
    except ValueError as exc:  # pydantic's ValidationError is one
        reason = (
            "does not fit" if isinstance(exc, ValidationError) else "is not JSON for"
        )
        raise LLMAdapterError(
            f"The streamed answer {reason} {response_model.__name__}: {exc}"
        ) from exc
