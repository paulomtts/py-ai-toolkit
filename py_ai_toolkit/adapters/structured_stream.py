"""What both adapters share to stream a structured answer: the partial models read from
the JSON as it arrives, and the checks the finished answer has to pass."""

import json
from collections.abc import AsyncGenerator
from typing import Any

from instructor import Partial
from pydantic import ValidationError

from py_ai_toolkit.core.domain.errors import LLMAdapterError, LLMRefusalError
from py_ai_toolkit.core.domain.schemas import S


async def partial_models(
    json_chunks: AsyncGenerator[str, None], response_model: type[S]
) -> AsyncGenerator[S, None]:
    """
    Yields the model as far as it is written each time that changes, with None in the
    fields not reached yet.

    Raises:
        LLMAdapterError: When what arrived is not JSON or does not fit the model.
    """
    last: S | None = None
    try:
        async for model in Partial[response_model].model_from_chunks_async(json_chunks):
            if last is None or model != last:
                last = model
                yield model
    except ValueError as exc:  # pydantic's ValidationError is one
        raise _misfit(response_model, exc) from exc


def final_model(
    text: str, response_model: type[S], *, model: str, finish_reason: str | None
) -> S:
    """
    The validated model of a finished answer.

    Args:
        text (str): All the JSON the model wrote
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
            f"The model '{model}' reached its token limit before the answer was "
            "complete; raise max_tokens."
        )
    if not text.strip():
        raise LLMAdapterError("No response content from the model")
    try:
        # A streamed string may hold a raw line break, which strict JSON refuses.
        data: Any = json.loads(text, strict=False)
        return response_model.model_validate_json(json.dumps(data))
    except ValueError as exc:
        raise _misfit(response_model, exc) from exc


def _misfit(response_model: type[S], exc: ValueError) -> LLMAdapterError:
    reason = "does not fit" if isinstance(exc, ValidationError) else "is not JSON for"
    return LLMAdapterError(
        f"The streamed answer {reason} {response_model.__name__}: {exc}"
    )
