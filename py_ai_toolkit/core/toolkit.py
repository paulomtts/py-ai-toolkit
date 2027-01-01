import os
import random
import time
from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import aclosing
from typing import Any, TypeVar

from pydantic import BaseModel

from py_ai_toolkit.core.domain.classifier import (
    ClassifierConfig,
    ClassifierResponse,
    Question,
    validate_question_names,
)
from py_ai_toolkit.core.domain.errors import ClassifierAdapterError, WorkflowError
from py_ai_toolkit.core.domain.schemas import (
    Attachment,
    CompletionResponse,
    EmbeddingResponse,
    LLMConfig,
    ValidationConfig,
)
from py_ai_toolkit.core.hooks import (
    AfterClassifyContext,
    AfterEmbedBatchContext,
    AfterEmbedContext,
    AfterLLMCallContext,
    AfterRenderContext,
    BeforeClassifyContext,
    BeforeLLMCallContext,
    BeforeRenderContext,
    Hooks,
    _fire_hook,
)
from py_ai_toolkit.core.ports import ClassifierPort
from py_ai_toolkit.factories import (
    create_classifier,
    create_llm_client,
    create_model_handler,
    create_prompt_formatter,
)

T = TypeVar("T", bound=BaseModel)


def _attachment_tuple(attachments: Any) -> tuple[Attachment, ...]:
    """
    Checks the `attachments` parameter and returns it as a tuple.

    Raises:
        TypeError: When the value is not a sequence of Attachment.
    """
    if attachments is None:
        return ()
    if (
        isinstance(attachments, (str, bytes, bytearray))
        or not isinstance(attachments, Sequence)
        or not all(isinstance(item, Attachment) for item in attachments)
    ):
        raise TypeError(
            "attachments must be a sequence of py_ai_toolkit.Attachment, got "
            f"{type(attachments).__name__}; a template variable can no longer be "
            "named 'attachments'."
        )
    return tuple(attachments)


def _checked_prefix(cached_prefix: Any) -> str | None:
    """
    Checks the `cached_prefix` parameter; a blank one counts as none.

    Raises:
        TypeError: When the value is not a string.
    """
    if cached_prefix is None:
        return None
    if not isinstance(cached_prefix, str):
        raise TypeError(
            f"cached_prefix must be a str, got {type(cached_prefix).__name__}; a "
            "template variable can no longer be named 'cached_prefix'."
        )
    return cached_prefix if cached_prefix.strip() else None


def _port_kwargs(
    attachments: tuple[Attachment, ...], cached_prefix: str | None
) -> dict[str, Any]:
    """
    The port is sent `attachments=` and `cached_prefix=` only when the call has them,
    so a port written before they existed keeps working for every other call.
    """
    kwargs: dict[str, Any] = {}
    if attachments:
        kwargs["attachments"] = attachments
    if cached_prefix is not None:
        kwargs["cached_prefix"] = cached_prefix
    return kwargs


class PyAIToolkit:
    """
    A class that bundles methods for easily interacting with LLMs and manipulating pydantic BaseModels.
    """

    def __init__(
        self,
        main_model_config: LLMConfig | None = None,
        alternative_models_configs: list[LLMConfig] | None = None,
        classifier_config: ClassifierConfig | None = None,
        http_client: Any | None = None,
    ):
        """
        Args:
            main_model_config (Optional[LLMConfig]): The main model's configuration.
                Defaults to one read from the LLM_* env vars.
            alternative_models_configs (Optional[list[LLMConfig]]): Configurations for
                fallback models.
            classifier_config (Optional[ClassifierConfig]): The Jev classifier's
                configuration.
            http_client (Optional[Any]): An async HTTP client the installed openai SDK
                accepts (an ``httpx.AsyncClient``), shared by the main and every
                alternative model's OpenAI client so they reuse its connection pool.
                The caller owns it and closes it. The classifier keeps its own client.
                Defaults to None, which lets each OpenAI client build its own.
        """
        if main_model_config is None:
            main_model_config = LLMConfig()
        self.llm_client = create_llm_client(
            model=main_model_config.model or os.getenv("LLM_MODEL", ""),
            embedding_model=main_model_config.embedding_model
            or os.getenv("EMBEDDING_MODEL", ""),
            api_key=main_model_config.api_key or os.getenv("LLM_API_KEY", ""),
            base_url=main_model_config.base_url or os.getenv("LLM_BASE_URL", ""),
            reasoning_effort=main_model_config.reasoning_effort
            or os.getenv("LLM_REASONING_EFFORT", ""),
            http_client=http_client,
            provider=main_model_config.provider
            or os.getenv("LLM_PROVIDER")
            or "openai",
            max_tokens=main_model_config.max_tokens
            or int(os.getenv("LLM_MAX_TOKENS") or 0)
            or None,
        )
        self.alternative_llm_clients = []
        if alternative_models_configs:
            self.alternative_llm_clients = [
                create_llm_client(**config.model_dump(), http_client=http_client)
                for config in alternative_models_configs
            ]
        self.prompt_formatter = create_prompt_formatter()
        self.model_handler = create_model_handler()

        resolved_config = (
            classifier_config if classifier_config is not None else ClassifierConfig()
        )
        classifier_api_key = resolved_config.api_key or os.getenv("CLASSIFIER_API_KEY")
        classifier_model = (
            resolved_config.model or os.getenv("CLASSIFIER_MODEL") or "jev-latest"
        )
        classifier_base_url = resolved_config.base_url or os.getenv(
            "CLASSIFIER_BASE_URL"
        )
        self.classifier: ClassifierPort | None = None
        if classifier_config is not None and not classifier_api_key:
            raise ValueError(
                "ClassifierConfig requires an api_key or CLASSIFIER_API_KEY."
            )
        if classifier_config is not None or classifier_api_key:
            self.classifier = create_classifier(
                classifier_api_key, classifier_model, classifier_base_url
            )

    def inject_types(
        self,
        model: type[T],
        fields: list[tuple[str, Any]],
        docstring: str | None = None,
    ) -> type[T]:
        """
        Injects field types into a response model.

        Args:
            model (Type[T]): The model to inject types into
            fields (list[tuple[str, Any]]): The fields to inject types into

        Returns:
            Type[T]: The model with injected types

        Example:
            >>> ait.inject_types(Fruit, [("name", Literal[tuple(available_fruits)])])
        """
        return self.model_handler.inject_types(model, fields, docstring)

    def reduce_model_schema(
        self, model: type[T], include_description: bool = True
    ) -> str:
        """
        Reduces a response model schema into version with less tokens. Helpful for reducing prompt noise.

        Args:
            model (Type[T]): The model to reduce the schema of
            include_description (bool): Whether to include the description in the schema

        Returns:
            str: The reduced schema
        """
        return self.model_handler.reduce_model_schema(model, include_description)

    async def _prepare_messages(
        self, template: str | None = None, hooks: Hooks | None = None, **kwargs: Any
    ) -> list:
        try:
            is_path = os.path.exists(template)
        except Exception:  # noqa: BLE001  any failure to probe the template means it is not a path
            is_path = False

        for key, value in kwargs.items():
            if isinstance(value, BaseModel):
                kwargs[key] = value.model_dump_json()
            elif (
                isinstance(value, list)
                and len(value) > 0
                and all(issubclass(type(item), BaseModel) for item in value)
            ):
                kwargs[key] = [item.model_dump_json() for item in value]

        if hooks:
            await _fire_hook(
                hooks.before_render,
                BeforeRenderContext(template=template, kwargs=kwargs),
            )

        final_prompt = self.prompt_formatter.render(
            path=template if is_path else None,
            prompt=template if not is_path else None,
            input=kwargs,
        )

        if hooks:
            await _fire_hook(
                hooks.after_render,
                AfterRenderContext(prompt=final_prompt),
            )

        eval = kwargs.get("__evaluations__", None)
        if eval:
            final_prompt += f"""
                # Previous Evaluations
                You have attempted this task before and failed because of the following:
                {eval}

                Use this information to improve your next attempt.
                """

        return [
            {"role": "system", "content": final_prompt},
        ]

    async def embed(
        self, text: str, *, hooks: Hooks | None = None
    ) -> EmbeddingResponse:
        """
        Embeds text into a vector space.
        """
        start = time.perf_counter()
        response = await self.llm_client.embed(text=text)
        elapsed_ms = (time.perf_counter() - start) * 1000

        if hooks:
            await _fire_hook(
                hooks.after_embed,
                AfterEmbedContext(
                    embedding=response.embedding,
                    model=self.llm_client._embedding_model,
                    usage=response.usage,
                    elapsed_ms=elapsed_ms,
                ),
            )

        return response

    async def embed_batch(
        self, texts: list[str], *, hooks: Hooks | None = None
    ) -> list[EmbeddingResponse]:
        """
        Embeds multiple texts in a single API request.
        """
        start = time.perf_counter()
        responses = await self.llm_client.embed_batch(texts=texts)
        elapsed_ms = (time.perf_counter() - start) * 1000

        if hooks and hooks.after_embed_batch:
            await _fire_hook(
                hooks.after_embed_batch,
                AfterEmbedBatchContext(
                    embeddings=[r.embedding for r in responses],
                    model=self.llm_client._embedding_model,
                    usage=responses[0].usage if responses else None,
                    elapsed_ms=elapsed_ms,
                    count=len(texts),
                ),
            )

        return responses

    async def classify(
        self,
        state: str | dict | list,
        questions: Mapping[str, Question],
        *,
        hooks: Hooks | None = None,
    ) -> ClassifierResponse:
        """
        Classifies a state against named questions using the configured classifier.

        Args:
            state: The text or JSON-like content to classify
            questions: Question name to question definition
            hooks (Hooks | None): Optional hooks to fire before/after the classifier call

        Returns:
            ClassifierResponse: The classifier's response, unchanged
        """
        if self.classifier is None:
            raise ClassifierAdapterError(
                "Classifier not configured: pass ClassifierConfig (or set "
                "CLASSIFIER_API_KEY) and install `py-ai-toolkit[jev]`."
            )
        if not questions:
            raise ValueError("questions must not be empty.")
        validate_question_names(questions)

        if hooks:
            await _fire_hook(
                hooks.before_classify,
                BeforeClassifyContext(
                    state=state,
                    questions=questions,
                    model=self.classifier._model,
                ),
            )

        start = time.perf_counter()
        response = await self.classifier.classify(state, questions)
        elapsed_ms = (time.perf_counter() - start) * 1000

        if hooks:
            await _fire_hook(
                hooks.after_classify,
                AfterClassifyContext(
                    response=response,
                    model=self.classifier._model,
                    elapsed_ms=elapsed_ms,
                    usage=response.usage,
                ),
            )

        return response

    async def aclose(self) -> None:
        """
        Releases the classifier's resources, if a classifier is configured.
        """
        if self.classifier is not None:
            await self.classifier.aclose()

    async def chat(
        self,
        template: str | None = None,
        *,
        hooks: Hooks | None = None,
        attachments: Sequence[Attachment] | None = None,
        cached_prefix: str | None = None,
        **kwargs: Any,
    ) -> CompletionResponse:
        """
        Execute a chat task and return a text response.

        Args:
            path (str): The path to the prompt template file
            hooks (Hooks | None): Optional hooks to fire before/after LLM call
            attachments (Sequence[Attachment] | None): Files sent with the prompt;
                never passed to the prompt formatter
            cached_prefix (str | None): Fixed text sent before the prompt and offered to
                the provider's prompt cache; never passed to the prompt formatter
            **kwargs: Additional arguments to pass to the prompt formatter

        Returns:
            CompletionResponse: The response from the LLM with text content
        """
        files = _attachment_tuple(attachments)
        prefix = _checked_prefix(cached_prefix)
        messages = await self._prepare_messages(template, hooks=hooks, **kwargs)

        if hooks:
            await _fire_hook(
                hooks.before_llm_call,
                BeforeLLMCallContext(
                    messages=messages,
                    model=self.llm_client._model,
                    response_model=None,
                    attachments=files,
                    cached_prefix=prefix,
                ),
            )

        start = time.perf_counter()
        response = await self.llm_client.chat(
            messages=messages, **_port_kwargs(files, prefix)
        )
        elapsed_ms = (time.perf_counter() - start) * 1000

        if hooks:
            await _fire_hook(
                hooks.after_llm_call,
                AfterLLMCallContext(
                    response=response,
                    model=self.llm_client._model,
                    elapsed_ms=elapsed_ms,
                ),
            )

        return response

    async def stream(
        self,
        template: str | None = None,
        *,
        hooks: Hooks | None = None,
        attachments: Sequence[Attachment] | None = None,
        cached_prefix: str | None = None,
        **kwargs: Any,
    ) -> AsyncGenerator[CompletionResponse, None]:
        """
        Execute a streaming task and return a stream of text responses.

        Args:
            path (str): The path to the prompt template file
            hooks (Hooks | None): Optional hooks to fire before/after LLM call
            attachments (Sequence[Attachment] | None): Files sent with the prompt;
                never passed to the prompt formatter
            cached_prefix (str | None): Fixed text sent before the prompt and offered to
                the provider's prompt cache; never passed to the prompt formatter
            **kwargs: Additional arguments to pass to the prompt formatter

        Returns:
            AsyncGenerator[CompletionResponse, None]: Stream of responses from the LLM
        """
        files = _attachment_tuple(attachments)
        prefix = _checked_prefix(cached_prefix)
        messages = await self._prepare_messages(template, hooks=hooks, **kwargs)

        if hooks:
            await _fire_hook(
                hooks.before_llm_call,
                BeforeLLMCallContext(
                    messages=messages,
                    model=self.llm_client._model,
                    response_model=None,
                    attachments=files,
                    cached_prefix=prefix,
                ),
            )

        last_response = None
        start = time.perf_counter()
        async for response in self.llm_client.stream(
            messages=messages, **_port_kwargs(files, prefix)
        ):
            last_response = response
            yield response

        elapsed_ms = (time.perf_counter() - start) * 1000
        if hooks and last_response is not None:
            await _fire_hook(
                hooks.after_llm_call,
                AfterLLMCallContext(
                    response=last_response,
                    model=self.llm_client._model,
                    elapsed_ms=elapsed_ms,
                ),
            )

    async def asend(
        self,
        response_model: type[T],
        template: str | None = None,
        *,
        hooks: Hooks | None = None,
        attachments: Sequence[Attachment] | None = None,
        cached_prefix: str | None = None,
        **kwargs: Any,
    ) -> CompletionResponse[T]:
        """
        Execute a structured task and return a typed response.

        Args:
            response_model (Type[T]): The model to return the response as
            path (str): Path to the prompt template file
            hooks (Hooks | None): Optional hooks to fire before/after LLM call
            attachments (Sequence[Attachment] | None): Files sent with the prompt;
                never passed to the prompt formatter
            cached_prefix (str | None): Fixed text sent before the prompt and offered to
                the provider's prompt cache; never passed to the prompt formatter
            **kwargs: Additional arguments to pass to the prompt formatter

        Returns:
            CompletionResponse[T]: The response from the LLM with structured content
        """
        files = _attachment_tuple(attachments)
        prefix = _checked_prefix(cached_prefix)
        client = self.llm_client
        if self.alternative_llm_clients:
            client = random.choice(self.alternative_llm_clients)
        messages = await self._prepare_messages(template, hooks=hooks, **kwargs)

        if hooks:
            await _fire_hook(
                hooks.before_llm_call,
                BeforeLLMCallContext(
                    messages=messages,
                    model=client._model,
                    response_model=response_model,
                    attachments=files,
                    cached_prefix=prefix,
                ),
            )

        start = time.perf_counter()
        response = await client.asend(
            messages=messages,
            response_model=response_model,
            **_port_kwargs(files, prefix),
        )
        elapsed_ms = (time.perf_counter() - start) * 1000

        if hooks:
            await _fire_hook(
                hooks.after_llm_call,
                AfterLLMCallContext(
                    response=response,
                    model=client._model,
                    elapsed_ms=elapsed_ms,
                ),
            )

        if not isinstance(response.content, response_model):
            raise ValueError(  # noqa: TRY004  public API raises ValueError; callers may catch it
                f"Response content is not an instance of {response_model.__name__}"
            )
        return response

    async def stream_structured(
        self,
        response_model: type[T],
        template: str | None = None,
        *,
        hooks: Hooks | None = None,
        attachments: Sequence[Attachment] | None = None,
        cached_prefix: str | None = None,
        **kwargs: Any,
    ) -> AsyncGenerator[CompletionResponse[T], None]:
        """
        Execute a structured task and stream the answer while it is written.

        Every response but the last holds in `partial` the JSON data written so far, not
        validated. The last has `partial` None, the validated model in `content` and the
        call's usage. Nothing is retried, because what was already streamed cannot be
        taken back.

        Args:
            response_model (Type[T]): The model to return the response as
            path (str): Path to the prompt template file
            hooks (Hooks | None): Optional hooks to fire before/after LLM call
            attachments (Sequence[Attachment] | None): Files sent with the prompt;
                never passed to the prompt formatter
            cached_prefix (str | None): Fixed text sent before the prompt and offered to
                the provider's prompt cache; never passed to the prompt formatter
            **kwargs: Additional arguments to pass to the prompt formatter

        Returns:
            AsyncGenerator[CompletionResponse[T], None]: The partial and final responses

        Raises:
            LLMRefusalError: When the model refuses to answer
            LLMAdapterError: When the answer is cut off, missing or does not fit the model
        """
        files = _attachment_tuple(attachments)
        prefix = _checked_prefix(cached_prefix)
        client = self.llm_client
        if self.alternative_llm_clients:
            client = random.choice(self.alternative_llm_clients)
        messages = await self._prepare_messages(template, hooks=hooks, **kwargs)

        if hooks:
            await _fire_hook(
                hooks.before_llm_call,
                BeforeLLMCallContext(
                    messages=messages,
                    model=client._model,
                    response_model=response_model,
                    attachments=files,
                    cached_prefix=prefix,
                ),
            )

        last_response = None
        start = time.perf_counter()
        responses = client.stream_structured(
            messages=messages,
            response_model=response_model,
            **_port_kwargs(files, prefix),
        )
        async with aclosing(responses):  # a caller may stop reading early
            async for response in responses:
                last_response = response
                yield response

        elapsed_ms = (time.perf_counter() - start) * 1000
        if hooks and last_response is not None:
            await _fire_hook(
                hooks.after_llm_call,
                AfterLLMCallContext(
                    response=last_response,
                    model=client._model,
                    elapsed_ms=elapsed_ms,
                ),
            )

    async def run_task(
        self,
        template: str,
        response_model: type[T],
        kwargs: dict[str, Any],
        config: ValidationConfig | None = None,
        echo: bool = False,
        *,
        hooks: Hooks | None = None,
        attachments: Sequence[Attachment] | None = None,
        cached_prefix: str | None = None,
    ) -> T:
        """

        Args:
            template: The template to pass to the task node.
            response_model: The type of the task output.
            kwargs: The kwargs to pass to the task node.
            config: The validation configurations for the tree. Defaults to a
                fresh SingleShotValidationConfig per call.
            echo: Whether to echo the output.
            hooks: Optional hooks to fire during execution.
            attachments: Files sent with the task's prompt and with every
                validation call. Not a key of `kwargs`.
            cached_prefix: Fixed text sent before the task's prompt and before every
                validation call's, offered to the provider's prompt cache. Not a key
                of `kwargs`.

        Returns:
            The output of the task.
        """
        from py_ai_toolkit.core.base import BaseWorkflow

        files = _attachment_tuple(attachments)
        prefix = _checked_prefix(cached_prefix)
        if "attachments" in kwargs:
            raise TypeError(
                "run_task's kwargs cannot hold an 'attachments' key; pass files "
                "through the attachments parameter and rename the template variable."
            )
        if "cached_prefix" in kwargs:
            raise TypeError(
                "run_task's kwargs cannot hold a 'cached_prefix' key; pass the text "
                "through the cached_prefix parameter and rename the template variable."
            )

        workflow = BaseWorkflow(
            ai_toolkit=self,
            error_class=WorkflowError,
            echo=echo,
            hooks=hooks,
        )
        executor = await workflow.create_task_tree(
            template=template,
            response_model=response_model,
            kwargs=kwargs,
            config=config,
            echo=echo,
            attachments=files,
            cached_prefix=prefix,
        )
        results = await executor.run()
        return results[0].output
