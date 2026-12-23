import base64
import json
import time
from collections.abc import AsyncGenerator, Sequence
from typing import Any

import anthropic
import instructor
from openai.types.chat import ChatCompletion, ChatCompletionChunk, ChatCompletionMessage
from openai.types.chat.chat_completion import Choice
from openai.types.chat.chat_completion_chunk import Choice as ChunkChoice
from openai.types.chat.chat_completion_chunk import ChoiceDelta
from openai.types.completion_usage import CompletionUsage, PromptTokensDetails

from py_ai_toolkit.core.domain.errors import LLMAdapterError, LLMRefusalError
from py_ai_toolkit.core.domain.schemas import (
    SUPPORTED_ATTACHMENT_MEDIA_TYPES,
    Attachment,
    CompletionResponse,
    EmbeddingResponse,
    S,
)
from py_ai_toolkit.core.ports import LLMPort

DEFAULT_MAX_TOKENS = 16000

_SYSTEM_ROLES = {"system", "developer"}

_EFFORTS = {
    "none": "low",
    "minimal": "low",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
    "max": "max",
}

_FINISH_REASONS = {
    "end_turn": "stop",
    "stop_sequence": "stop",
    "tool_use": "stop",
    "pause_turn": "stop",
    "max_tokens": "length",
    "refusal": "content_filter",
}

# Current Claude models reject a forced tool_choice, which is instructor's default
# for TOOLS mode, so the tool is offered on auto and the prompt asks for it.
_TOOL_CHOICE = {"type": "auto", "disable_parallel_tool_use": True}
_TOOL_INSTRUCTION = "Answer only by calling the provided tool, exactly once."


def effort_for(reasoning_effort: str | None) -> str | None:
    """
    Maps the toolkit's OpenAI-style reasoning_effort to Anthropic's output_config.effort.
    """
    if not reasoning_effort:
        return None
    effort = _EFFORTS.get(reasoning_effort.lower())
    if effort is None:
        raise ValueError(
            f"reasoning_effort {reasoning_effort!r} has no Anthropic effort; "
            f"use one of {sorted(_EFFORTS)}."
        )
    return effort


def split_system(
    messages: list[dict[str, Any]],
) -> tuple[str | None, list[dict[str, Any]]]:
    """
    Hoists system and developer messages into Anthropic's top-level system prompt.

    The toolkit renders a prompt as a lone system message; Anthropic needs at least
    one user turn, so a list holding only system messages is sent as a user turn.
    """
    system_parts = [m["content"] for m in messages if m.get("role") in _SYSTEM_ROLES]
    turns = [m for m in messages if m.get("role") not in _SYSTEM_ROLES]
    system = "\n\n".join(system_parts) if system_parts else None
    if not turns and system is not None:
        return None, [{"role": "user", "content": system}]
    return system, turns


def to_content_block(attachment: Attachment) -> dict[str, Any]:
    """
    Turns an attachment into an Anthropic content block: a PDF into a `document`
    block, an image into an `image` block, both with base64 data.

    Raises:
        LLMAdapterError: When Anthropic cannot take the attachment's media type.
    """
    if attachment.media_type not in SUPPORTED_ATTACHMENT_MEDIA_TYPES:
        raise LLMAdapterError(
            f"attachment media type {attachment.media_type!r} is not supported by "
            f"the anthropic provider; use one of {list(SUPPORTED_ATTACHMENT_MEDIA_TYPES)}."
        )
    source = {
        "type": "base64",
        "media_type": attachment.media_type,
        "data": base64.b64encode(attachment.data).decode("ascii"),
    }
    if attachment.media_type == "application/pdf":
        block: dict[str, Any] = {"type": "document", "source": source}
        if attachment.name:
            block["title"] = attachment.name
        return block
    return {"type": "image", "source": source}


def with_attachments(
    turns: list[dict[str, Any]], attachments: Sequence[Attachment]
) -> list[dict[str, Any]]:
    """
    Puts the attachments' blocks at the start of the first user turn, in the order
    given, followed by that turn's own content; a string content becomes one text
    block. Returns a new list; the turns given are not changed.
    """
    if not attachments:
        return turns
    blocks = [to_content_block(attachment) for attachment in attachments]
    result = list(turns)
    for index, turn in enumerate(result):
        if turn.get("role") != "user":
            continue
        content = turn["content"]
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        result[index] = {**turn, "content": [*blocks, *content]}
        return result
    return [{"role": "user", "content": blocks}, *result]


def _usage(usage: Any) -> CompletionUsage | None:
    if usage is None or usage.output_tokens is None:
        return None
    cache_read = getattr(usage, "cache_read_input_tokens", None) or 0
    cache_write = getattr(usage, "cache_creation_input_tokens", None) or 0
    prompt_tokens = (usage.input_tokens or 0) + cache_read + cache_write
    return CompletionUsage(
        prompt_tokens=prompt_tokens,
        completion_tokens=usage.output_tokens,
        total_tokens=prompt_tokens + usage.output_tokens,
        prompt_tokens_details=PromptTokensDetails(cached_tokens=cache_read),
    )


def _content_text(message: Any) -> str:
    for block in message.content:
        if block.type == "tool_use":
            return json.dumps(block.input, ensure_ascii=False)
    return "".join(block.text for block in message.content if block.type == "text")


def to_chat_completion(message: Any) -> ChatCompletion:
    """
    Presents an Anthropic Message as the OpenAI ChatCompletion the toolkit returns,
    so callers read choices and usage the same way for either provider.
    """
    return ChatCompletion(
        id=message.id,
        object="chat.completion",
        created=int(time.time()),
        model=message.model,
        choices=[
            Choice(
                index=0,
                finish_reason=_FINISH_REASONS.get(message.stop_reason or "", "stop"),
                message=ChatCompletionMessage(
                    role="assistant", content=_content_text(message)
                ),
            )
        ],
        usage=_usage(message.usage),
    )


def _chunk(
    message_id: str,
    model: str,
    text: str | None = None,
    usage: CompletionUsage | None = None,
) -> ChatCompletionChunk:
    choices = []
    if text is not None:
        choices = [ChunkChoice(index=0, delta=ChoiceDelta(content=text))]
    return ChatCompletionChunk(
        id=message_id,
        object="chat.completion.chunk",
        created=int(time.time()),
        model=model,
        choices=choices,
        usage=usage,
    )


class AnthropicAdapter(LLMPort):
    """
    Anthropic implementation of the LLM port.
    """

    def __init__(
        self,
        model: str,
        embedding_model: str = "",
        api_key: str | None = None,
        base_url: str | None = None,
        reasoning_effort: str | None = None,
        http_client: Any | None = None,
        max_tokens: int | None = None,
    ):
        self._model = model
        self._embedding_model = embedding_model
        self._max_tokens = max_tokens or DEFAULT_MAX_TOKENS
        self._effort = effort_for(reasoning_effort)

        client_kwargs: dict[str, Any] = {}
        if api_key:
            client_kwargs["api_key"] = api_key
        if base_url:
            client_kwargs["base_url"] = base_url
        if http_client is not None:
            client_kwargs["http_client"] = http_client
        self.anthropic_client = anthropic.AsyncAnthropic(**client_kwargs)
        self.client = instructor.from_anthropic(
            self.anthropic_client, mode=instructor.Mode.TOOLS
        )

    def _request_kwargs(
        self,
        messages: list[dict[str, Any]],
        instruction: str | None = None,
        attachments: Sequence[Attachment] = (),
    ) -> dict[str, Any]:
        system, turns = split_system(messages)
        turns = with_attachments(turns, attachments)
        if instruction is not None:
            system = f"{system}\n\n{instruction}" if system else instruction
        kwargs: dict[str, Any] = {
            "model": self._model,
            "max_tokens": self._max_tokens,
            "messages": turns,
        }
        if system is not None:
            kwargs["system"] = system
        if self._effort is not None:
            kwargs["output_config"] = {"effort": self._effort}
        return kwargs

    async def embed(self, text: str) -> EmbeddingResponse:
        raise LLMAdapterError(
            "Anthropic has no embedding model; build the toolkit that embeds with "
            "provider='openai' (or another OpenAI-compatible endpoint)."
        )

    async def embed_batch(self, texts: list[str]) -> list[EmbeddingResponse]:
        return [await self.embed(text) for text in texts]

    async def chat(
        self,
        messages: list[dict[str, str]],
        attachments: Sequence[Attachment] | None = None,
    ) -> CompletionResponse:
        """
        Sends a message to the model and returns its text response.
        """
        message = await self.anthropic_client.messages.create(
            **self._request_kwargs(messages, attachments=attachments or ())
        )
        completion = to_chat_completion(message)
        content = completion.choices[0].message.content
        if not content:
            raise LLMAdapterError("No response from the model")
        return CompletionResponse(completion=completion, content=content)

    async def stream(
        self,
        messages: list[dict[str, str]],
        attachments: Sequence[Attachment] | None = None,
    ) -> AsyncGenerator[CompletionResponse, None]:
        """
        Streams text outputs from the model, then one empty chunk carrying the usage.

        Raises LLMRefusalError after the usage chunk when the model stops with a refusal.
        """
        events = await self.anthropic_client.messages.create(
            **self._request_kwargs(messages, attachments=attachments or ()),
            stream=True,
        )
        message_id, model = "", self._model
        usage: Any = None
        stop_reason: str | None = None
        async for event in events:
            if event.type == "message_start":
                message_id, model = event.message.id, event.message.model
                usage = event.message.usage.model_copy()
            elif (
                event.type == "content_block_delta" and event.delta.type == "text_delta"
            ):
                if event.delta.text:
                    yield CompletionResponse(
                        completion=_chunk(message_id, model, text=event.delta.text),
                        content=event.delta.text,
                    )
            elif event.type == "message_delta":
                stop_reason = getattr(event.delta, "stop_reason", None) or stop_reason
                if usage is None:
                    continue
                for field in (
                    "output_tokens",
                    "input_tokens",
                    "cache_read_input_tokens",
                    "cache_creation_input_tokens",
                ):
                    value = getattr(event.usage, field, None)
                    if value is not None:
                        setattr(usage, field, value)
        if usage is not None:
            yield CompletionResponse(
                completion=_chunk(message_id, model, usage=_usage(usage)),
                content="",
            )
        if stop_reason == "refusal":
            raise LLMRefusalError(
                f"The model '{model}' refused to answer (stop_reason=refusal)."
            )

    async def asend(
        self,
        messages: list[dict[str, str]],
        response_model: type[S],
        attachments: Sequence[Attachment] | None = None,
    ) -> CompletionResponse[S]:
        """
        Sends a message to the model and returns an instance of the response model.
        """
        kwargs = self._request_kwargs(
            messages,
            instruction=_TOOL_INSTRUCTION,
            attachments=attachments or (),
        )
        instance, message = await self.client.create_with_completion(
            response_model=response_model,
            tool_choice=_TOOL_CHOICE,
            **kwargs,
        )
        if not instance:
            raise LLMAdapterError("No response content from the model")
        return CompletionResponse(
            completion=to_chat_completion(message),
            content=instance,
        )
