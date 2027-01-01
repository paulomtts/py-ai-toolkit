from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator, Sequence
from typing import TypeVar

from pydantic import BaseModel

from py_ai_toolkit.core.domain.errors import LLMAdapterError
from py_ai_toolkit.core.domain.schemas import (
    Attachment,
    CompletionResponse,
    EmbeddingResponse,
)

T = TypeVar("T", bound=BaseModel)


class LLMPort(ABC):
    """
    Abstract base class for LLM ports.

    An adapter turns each attachment it is sent into its provider's own content
    part, or raises LLMAdapterError when it cannot.
    """

    @abstractmethod
    async def embed(self, text: str) -> EmbeddingResponse:
        """
        Embeds text into a vector space.
        """

    @abstractmethod
    async def embed_batch(self, texts: list[str]) -> list[EmbeddingResponse]:
        """
        Embeds multiple texts in a single API request.
        """

    @abstractmethod
    async def chat(
        self,
        messages: list[dict[str, str]],
        attachments: Sequence[Attachment] | None = None,
        cached_prefix: str | None = None,
    ) -> CompletionResponse:
        """
        Sends a message to the LLM and returns a text response.

        Args:
            messages (list[dict[str, str]]): The messages to generate a response to
            attachments (Sequence[Attachment] | None): Files sent with the messages,
                each turned into the provider's own content part
            cached_prefix (str | None): Fixed text sent before the messages and offered
                to the provider's prompt cache

        Returns:
            CompletionResponse: The response from the LLM
        """

    @abstractmethod
    async def stream(
        self,
        messages: list[dict[str, str]],
        attachments: Sequence[Attachment] | None = None,
        cached_prefix: str | None = None,
    ) -> AsyncGenerator[CompletionResponse, None]:
        """
        Sends a message to the LLM and streams the text response.

        Args:
            messages (list[dict[str, str]]): The messages to generate a response to
            attachments (Sequence[Attachment] | None): Files sent with the messages,
                each turned into the provider's own content part
            cached_prefix (str | None): Fixed text sent before the messages and offered
                to the provider's prompt cache

        Returns:
            AsyncGenerator[CompletionResponse, None]: The response from the LLM
        """
        yield  # type: ignore

    @abstractmethod
    async def asend(
        self,
        messages: list[dict[str, str]],
        response_model: type[T],
        attachments: Sequence[Attachment] | None = None,
        cached_prefix: str | None = None,
    ) -> CompletionResponse[T]:
        """
        Sends a message to the LLM asynchronously and returns an instance of the response model.

        Args:
            messages (list[dict[str, str]]): The messages to generate a response to
            response_model (Type[T]): The model to return the response as
            attachments (Sequence[Attachment] | None): Files sent with the messages,
                each turned into the provider's own content part
            cached_prefix (str | None): Fixed text sent before the messages and offered
                to the provider's prompt cache

        Returns:
            CompletionResponse[T]: The response from the LLM
        """

    async def stream_structured(
        self,
        messages: list[dict[str, str]],
        response_model: type[T],
        attachments: Sequence[Attachment] | None = None,
        cached_prefix: str | None = None,
    ) -> AsyncGenerator[CompletionResponse[T], None]:
        """
        Streams a structured answer as it is written.

        Yields one response per change with `partial=True`, then one last response with
        `partial=False` whose content is the validated model and whose completion
        carries the usage. Not abstract, so a port written before it keeps working.

        Args:
            messages (list[dict[str, str]]): The messages to generate a response to
            response_model (Type[T]): The model to return the response as
            attachments (Sequence[Attachment] | None): Files sent with the messages
            cached_prefix (str | None): Fixed text sent before the messages and offered
                to the provider's prompt cache

        Returns:
            AsyncGenerator[CompletionResponse[T], None]: The partial and final responses
        """
        raise LLMAdapterError(
            f"{type(self).__name__} does not stream structured answers; use asend()."
        )
        yield  # type: ignore
