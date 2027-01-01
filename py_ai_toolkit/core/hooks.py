from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from py_ai_toolkit.core.domain.classifier import (
    ClassifierResponse,
    ClassifierUsage,
    Question,
)
from py_ai_toolkit.core.domain.schemas import (
    Attachment,
    CompletionResponse,
    EmbeddingUsage,
    ValidationConfig,
)


@dataclass(frozen=True)
class BeforeRenderContext:
    template: str | None
    kwargs: dict[str, Any]


@dataclass(frozen=True)
class AfterRenderContext:
    prompt: str


@dataclass(frozen=True)
class BeforeLLMCallContext:
    messages: list[dict[str, str]]
    model: str
    response_model: type | None
    attachments: tuple[Attachment, ...] = ()
    cached_prefix: str | None = None


@dataclass(frozen=True)
class AfterLLMCallContext:
    response: CompletionResponse
    model: str
    elapsed_ms: float


@dataclass(frozen=True)
class AfterEmbedContext:
    embedding: list[float]
    model: str
    usage: EmbeddingUsage
    elapsed_ms: float


@dataclass(frozen=True)
class AfterEmbedBatchContext:
    embeddings: list[list[float]]
    model: str
    usage: EmbeddingUsage | None
    elapsed_ms: float
    count: int


@dataclass(frozen=True)
class BeforeValidationContext:
    output: BaseModel
    config: ValidationConfig


@dataclass(frozen=True)
class AfterValidationContext:
    is_valid: bool
    failure_reasons: list[str]


@dataclass(frozen=True)
class OnRetryContext:
    current_retry: int
    max_retries: int
    evaluations: str


@dataclass(frozen=True)
class BeforeClassifyContext:
    state: str | dict[str, Any] | list[Any]
    questions: Mapping[str, Question]
    model: str


@dataclass(frozen=True)
class AfterClassifyContext:
    response: ClassifierResponse
    model: str
    elapsed_ms: float
    usage: ClassifierUsage


BeforeRenderHook = Callable[[BeforeRenderContext], Awaitable[None]]
AfterRenderHook = Callable[[AfterRenderContext], Awaitable[None]]
BeforeLLMCallHook = Callable[[BeforeLLMCallContext], Awaitable[None]]
AfterLLMCallHook = Callable[[AfterLLMCallContext], Awaitable[None]]
AfterEmbedHook = Callable[[AfterEmbedContext], Awaitable[None]]
AfterEmbedBatchHook = Callable[[AfterEmbedBatchContext], Awaitable[None]]
BeforeValidationHook = Callable[[BeforeValidationContext], Awaitable[None]]
AfterValidationHook = Callable[[AfterValidationContext], Awaitable[None]]
OnRetryHook = Callable[[OnRetryContext], Awaitable[None]]
BeforeClassifyHook = Callable[[BeforeClassifyContext], Awaitable[None]]
AfterClassifyHook = Callable[[AfterClassifyContext], Awaitable[None]]


@dataclass
class Hooks:
    before_render: BeforeRenderHook | None = None
    after_render: AfterRenderHook | None = None
    before_llm_call: BeforeLLMCallHook | None = None
    after_llm_call: AfterLLMCallHook | None = None
    after_embed: AfterEmbedHook | None = None
    after_embed_batch: AfterEmbedBatchHook | None = None
    before_validation: BeforeValidationHook | None = None
    after_validation: AfterValidationHook | None = None
    on_retry: OnRetryHook | None = None
    before_classify: BeforeClassifyHook | None = None
    after_classify: AfterClassifyHook | None = None


async def _fire_hook(hook: Callable | None, ctx: Any) -> None:
    if hook is not None:
        await hook(ctx)
