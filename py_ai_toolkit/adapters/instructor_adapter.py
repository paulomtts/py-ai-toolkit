import base64
from collections.abc import AsyncGenerator, Iterator, Sequence
from contextlib import contextmanager
from http import HTTPStatus
from typing import Any

import instructor
from openai import AsyncOpenAI, BadRequestError, UnprocessableEntityError
from openai.types.chat import ChatCompletion, ChatCompletionChunk

from py_ai_toolkit.core.domain.errors import LLMAdapterError
from py_ai_toolkit.core.domain.schemas import (
    SUPPORTED_ATTACHMENT_MEDIA_TYPES,
    Attachment,
    CompletionResponse,
    EmbeddingResponse,
    EmbeddingUsage,
    S,
)
from py_ai_toolkit.core.ports import LLMPort

DEFAULT_PDF_FILENAME = "document.pdf"


def to_content_part(attachment: Attachment) -> dict[str, Any]:
    """
    Turns an attachment into a Chat Completions content part: a PDF into a `file`
    part, an image into an `image_url` part, both carrying a base64 data URL.

    Raises:
        LLMAdapterError: When the attachment's media type is not supported.
    """
    if attachment.media_type not in SUPPORTED_ATTACHMENT_MEDIA_TYPES:
        raise LLMAdapterError(
            f"attachment media type {attachment.media_type!r} is not supported by "
            f"the openai provider; use one of {list(SUPPORTED_ATTACHMENT_MEDIA_TYPES)}."
        )
    data_url = (
        f"data:{attachment.media_type};base64,"
        f"{base64.b64encode(attachment.data).decode('ascii')}"
    )
    if attachment.media_type == "application/pdf":
        return {
            "type": "file",
            "file": {
                "filename": attachment.name or DEFAULT_PDF_FILENAME,
                "file_data": data_url,
            },
        }
    return {"type": "image_url", "image_url": {"url": data_url}}


def with_attachments(
    messages: list[dict[str, Any]], attachments: Sequence[Attachment]
) -> list[dict[str, Any]]:
    """
    Returns a new message list carrying the attachments' content parts.

    The parts go at the start of the first user message's content, before its text;
    when there is no user message (the toolkit's lone system message), one user
    message holding only the parts is added after the messages. System messages are
    left as they are.
    """
    if not attachments:
        return messages
    parts = [to_content_part(attachment) for attachment in attachments]
    result = list(messages)
    for index, message in enumerate(result):
        if message.get("role") != "user":
            continue
        content = message["content"]
        if isinstance(content, str):
            content = [{"type": "text", "text": content}]
        result[index] = {**message, "content": [*parts, *content]}
        return result
    result.append({"role": "user", "content": parts})
    return result


_REFUSALS = (BadRequestError, UnprocessableEntityError)
_CAUSE_DEPTH = 5


def _find_refusal(
    exc: BaseException,
) -> BadRequestError | UnprocessableEntityError | None:
    """
    Looks through an exception and its causes for the provider's 400 or 422, which
    instructor may have wrapped in its own retry exception.
    """
    current: BaseException | None = exc
    for _ in range(_CAUSE_DEPTH):
        if current is None:
            return None
        if isinstance(current, _REFUSALS):
            return current
        current = current.__cause__ or current.__context__
    return None


def _provider_message(error: BadRequestError | UnprocessableEntityError) -> str:
    body = error.body
    if isinstance(body, dict) and isinstance(body.get("message"), str):
        return body["message"]
    return error.message


class InstructorAdapter(LLMPort):
    """
    Instructor implementation of the LLM port.
    """

    def __init__(
        self,
        model: str,
        embedding_model: str,
        api_key: str,
        base_url: str | None = None,
        reasoning_effort: str | None = None,
        http_client: Any | None = None,
    ):
        self._model = model
        self._embedding_model = embedding_model

        client_kwargs = {
            "api_key": api_key,
            "base_url": base_url,
        }
        if not base_url:
            client_kwargs["base_url"] = "http://localhost:11434/v1"
        if http_client is not None:
            client_kwargs["http_client"] = http_client
        self.openai_client = AsyncOpenAI(**client_kwargs)  # type: ignore
        instructor_kwargs = {
            "client": self.openai_client,
            "mode": instructor.Mode.JSON,
        }
        if reasoning_effort:
            instructor_kwargs["reasoning_effort"] = reasoning_effort
        self.client = instructor.from_openai(**instructor_kwargs)

    @contextmanager
    def _refusals(self, attachments: Sequence[Attachment] | None) -> Iterator[None]:
        """
        Turns a 400 or 422 answered to a request that carried attachments into an
        LLMAdapterError naming them, chained from the provider's error. Every other
        error, and every error of a call without attachments, passes untouched.
        """
        try:
            yield
        except Exception as exc:
            refusal = _find_refusal(exc) if attachments else None
            if refusal is None:
                raise
            media_types = ", ".join(dict.fromkeys(a.media_type for a in attachments))
            raise LLMAdapterError(
                f"the endpoint refused a request with attachments ({media_types}) "
                f"for model '{self._model}': {refusal.status_code} "
                f"{_provider_message(refusal)}"
            ) from exc

    async def embed(self, text: str) -> EmbeddingResponse:
        """
        Embeds text into a vector space.
        """
        response = await self.openai_client.embeddings.create(
            model=self._embedding_model,
            input=[text],
        )
        return EmbeddingResponse(
            embedding=response.data[0].embedding,
            usage=EmbeddingUsage(
                prompt_tokens=response.usage.prompt_tokens,
                total_tokens=response.usage.total_tokens,
            ),
        )

    async def embed_batch(self, texts: list[str]) -> list[EmbeddingResponse]:
        """
        Embeds multiple texts in a single API request.
        """
        response = await self.openai_client.embeddings.create(
            model=self._embedding_model,
            input=texts,
        )
        return [
            EmbeddingResponse(
                embedding=item.embedding,
                usage=EmbeddingUsage(
                    prompt_tokens=response.usage.prompt_tokens,
                    total_tokens=response.usage.total_tokens,
                ),
            )
            for item in response.data
        ]

    async def chat(
        self,
        messages: list[dict[str, str]],
        attachments: Sequence[Attachment] | None = None,
    ) -> CompletionResponse:
        """
        Sends a message to the LLM and returns a structured response.

        Args:
            messages (list[dict[str, str]]): The messages to generate a response to
            attachments (Sequence[Attachment] | None): Files sent with the messages

        Returns:
            str: The response from the LLM
        """
        with self._refusals(attachments):
            output: ChatCompletion = await self.openai_client.chat.completions.create(
                model=self._model,
                messages=with_attachments(messages, attachments or ()),  # type: ignore
                stream=False,
            )
        response = output.choices[0].message.content
        if not response:
            raise LLMAdapterError(
                status_code=HTTPStatus.SERVICE_UNAVAILABLE.value,
                message="No response from the model",
            )
        return CompletionResponse(
            completion=output,
            content=response,
        )

    async def stream(
        self,
        messages: list[dict[str, str]],
        attachments: Sequence[Attachment] | None = None,
    ) -> AsyncGenerator[CompletionResponse, None]:
        """
        Streams text outputs from the model.

        Args:
            messages (list[dict[str, str]]): The messages to generate a response to
            attachments (Sequence[Attachment] | None): Files sent with the messages

        Returns:
            AsyncGenerator[str, None]: The response from the LLM
        """
        with self._refusals(attachments):
            output: AsyncGenerator[
                ChatCompletionChunk, None
            ] = await self.openai_client.chat.completions.create(
                model=self._model,
                messages=with_attachments(messages, attachments or ()),  # type: ignore
                stream=True,
                stream_options={"include_usage": True},
            )
            last_chunk: ChatCompletionChunk | None = None
            async for chunk in output:
                last_chunk = chunk
                response = chunk.choices[0].delta.content if chunk.choices else None
                if not response:
                    continue
                yield CompletionResponse(
                    completion=chunk,
                    content=response,
                )
            if last_chunk is not None and last_chunk.usage is not None:
                yield CompletionResponse(
                    completion=last_chunk,
                    content="",
                )

    async def asend(
        self,
        messages: list[dict[str, str]],
        response_model: type[S],
        attachments: Sequence[Attachment] | None = None,
    ) -> CompletionResponse[S]:
        """
        Sends a message to the LLM asynchronously and returns a structured response.

        Args:
            messages (list[dict[str, str]]): The messages to generate a response to
            response_model (Type[T]): The model to return the response as
            attachments (Sequence[Attachment] | None): Files sent with the messages

        Returns:
            CompletionResponse[T]: The response from the LLM
        """
        with self._refusals(attachments):
            (
                instance,
                completion,
            ) = await self.client.chat.completions.create_with_completion(
                response_model=response_model,
                model=self._model,
                messages=with_attachments(messages, attachments or ()),  # type: ignore
            )
        if not instance:
            raise LLMAdapterError(
                status_code=HTTPStatus.SERVICE_UNAVAILABLE.value,
                message="No response content from the model",
            )
        return CompletionResponse(
            completion=completion,
            content=instance,
        )
