import os
from typing import Any, Generic, Literal, TypeVar

from openai.types.chat import ChatCompletion, ChatCompletionChunk
from pydantic import BaseModel, ConfigDict, Field, field_validator

S = TypeVar("S", bound=BaseModel)


class LLMConfig(BaseModel):
    """
    Data model for LLM configuration.
    """

    model: str | None = os.getenv("LLM_MODEL", "")
    embedding_model: str | None = os.getenv("EMBEDDING_MODEL", "")
    api_key: str | None = os.getenv("LLM_API_KEY", "")
    base_url: str | None = os.getenv("LLM_BASE_URL", "")
    reasoning_effort: str | None = os.getenv("LLM_REASONING_EFFORT", "")
    provider: Literal["openai", "anthropic"] | None = Field(
        default=os.getenv("LLM_PROVIDER") or None, validate_default=True
    )
    max_tokens: int | None = Field(
        default=os.getenv("LLM_MAX_TOKENS") or None, gt=0, validate_default=True
    )


class CompletionResponse(BaseModel, Generic[S]):
    """
    Data model for completion response.
    """

    completion: ChatCompletion | ChatCompletionChunk
    content: str | S
    partial: dict[str, Any] | list[Any] | None = None
    """On a `stream_structured()` response whose answer is still being written, the JSON
    data so far, not validated; `content` is empty then. None on every other response."""

    @property
    def response_model(self) -> S:
        """
        Returns the instance of the response model of the completion response.
        """
        if isinstance(self.content, (str, list)):
            raise ValueError("Content is not structured.")  # noqa: TRY004  public API raises ValueError; callers may catch it
        return self.content


SUPPORTED_ATTACHMENT_MEDIA_TYPES = (
    "application/pdf",
    "image/jpeg",
    "image/png",
    "image/gif",
    "image/webp",
)


class Attachment(BaseModel):
    """
    A file sent with a prompt: its bytes and its media type.

    `cache` offers the file, and everything sent before it, to the provider's prompt
    cache. Anthropic needs the mark; a provider that caches by itself ignores it.
    """

    model_config = ConfigDict(frozen=True)

    data: bytes
    media_type: str
    name: str | None = None
    cache: bool = False

    @field_validator("data")
    def validate_data(cls, v: bytes) -> bytes:
        """
        Refuses an empty file.
        """
        if not v:
            raise ValueError("data must not be empty.")
        return v

    @field_validator("media_type")
    def validate_media_type(cls, v: str) -> str:
        """
        Lower-cases the media type and refuses a blank one.
        """
        media_type = v.strip().lower()
        if not media_type:
            raise ValueError("media_type must not be blank.")
        return media_type


class EmbeddingUsage(BaseModel):
    """Token usage data from an embedding request."""

    prompt_tokens: int
    total_tokens: int


class EmbeddingResponse(BaseModel):
    """Data model for embedding response."""

    embedding: list[float]
    usage: EmbeddingUsage


class BaseValidationConfig(BaseModel):
    count: int = 1
    issues: list[str] = []
    max_retries: int = 0

    @field_validator("count")
    def validate_count(cls, v: int) -> int:
        """
        Validates the count.
        """
        if v < 1:
            raise ValueError("Count must be at least 1.")
        if v % 2 == 0:
            raise ValueError("Count must be odd.")
        return v

    @field_validator("required_ahead", check_fields=False)
    def validate_required_ahead(cls, v: int) -> int:
        """
        Validates the required ahead.
        """
        if v < 1:
            raise ValueError("Required ahead must be at least 1.")
        return v


class SingleShotValidationConfig(BaseValidationConfig):
    count: int = 1
    required_ahead: int = 1
    max_retries: int = 3

    @field_validator("count")
    def validate_count(cls, v: int) -> int:
        """
        Validates the count.
        """
        if v != 1:
            raise ValueError("Count must be 1.")
        return v


class ThresholdVotingValidationConfig(BaseValidationConfig):
    count: int = 3
    required_ahead: int = 1


class KAheadVotingValidationConfig(BaseValidationConfig):
    count: int = 5
    required_ahead: int = 3


ValidationConfig = (
    SingleShotValidationConfig
    | ThresholdVotingValidationConfig
    | KAheadVotingValidationConfig
)
