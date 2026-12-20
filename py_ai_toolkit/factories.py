from typing import Any

from py_ai_toolkit.adapters import InstructorAdapter, Jinja2Adapter, PydanticAdapter
from py_ai_toolkit.core.ports import (
    ClassifierPort,
    FormatterPort,
    LLMPort,
    ModellerPort,
)


def create_llm_client(
    model: str,
    embedding_model: str,
    api_key: str,
    base_url: str | None = None,
    reasoning_effort: str | None = None,
    http_client: Any | None = None,
    provider: str | None = "openai",
    max_tokens: int | None = None,
) -> LLMPort:
    """
    Factory function to create an LLMClient instance with default configuration.

    Args:
        model (Optional[str]): The model to use for completions. Defaults to LLM_MODEL env var.
        embedding_model (Optional[str]): The model to use for embeddings. Defaults to EMBEDDING_MODEL env var.
        http_client (Optional[Any]): An async HTTP client the installed openai SDK accepts
            (an ``httpx.AsyncClient``) for the OpenAI client to send its requests through.
            Defaults to None, which lets the SDK build its own.
        provider (Optional[str]): "openai" (default, also when None) or "anthropic".
        max_tokens (Optional[int]): The output cap for Anthropic requests, which require
            one; defaults to 16000 there. The OpenAI provider does not send it.

    Returns:
        LLMClient: Configured LLM client instance

    Raises:
        ImportError: If provider is "anthropic" and the 'anthropic' extra is missing
        ValueError: If the provider is unknown
    """
    provider = provider or "openai"
    if provider == "anthropic":
        try:
            from py_ai_toolkit.adapters.anthropic_adapter import AnthropicAdapter
        except ImportError as exc:
            raise ImportError(
                "The Anthropic provider requires the 'anthropic' extra: "
                "pip install 'py-ai-toolkit[anthropic]'."
            ) from exc
        return AnthropicAdapter(
            model=model,
            embedding_model=embedding_model,
            api_key=api_key,
            base_url=base_url,
            reasoning_effort=reasoning_effort,
            http_client=http_client,
            max_tokens=max_tokens,
        )
    if provider != "openai":
        raise ValueError(f"Unknown LLM provider {provider!r}.")
    return InstructorAdapter(
        model=model,
        embedding_model=embedding_model,
        api_key=api_key,
        base_url=base_url,
        reasoning_effort=reasoning_effort,
        http_client=http_client,
    )


def create_prompt_formatter() -> FormatterPort:
    """
    Factory function to create a PromptFormatter instance.

    Returns:
        PromptFormatter: Configured prompt formatter instance
    """
    return Jinja2Adapter()


def create_model_handler() -> ModellerPort:
    """
    Factory function to create a ResponseModelService instance.

    Returns:
        ResponseModelService: Configured model handler instance
    """
    return PydanticAdapter()


def create_classifier(
    api_key: str,
    model: str = "jev-latest",
    base_url: str | None = None,
    http_client: Any | None = None,
) -> ClassifierPort:
    """
    Factory function to create a Jev classifier instance.

    Args:
        api_key (str): The Jev API key.
        model (str): The Jev model to classify with. Defaults to "jev-latest".
        base_url (Optional[str]): Jev API base URL override. Defaults to None.
        http_client (Optional[Any]): An ``httpx2.AsyncClient`` for the TypeSafe SDK to send
            its requests through. Defaults to None, which lets the SDK build its own.

    Returns:
        ClassifierPort: Configured classifier instance backed by JevAdapter

    Raises:
        ImportError: If the optional 'jev' extra (typesafe-sdk) is not installed
    """
    try:
        from py_ai_toolkit.adapters.jev_adapter import JevAdapter
    except ImportError as exc:
        raise ImportError(
            "The Jev classifier requires the 'jev' extra: "
            "pip install 'py-ai-toolkit[jev]'."
        ) from exc
    return JevAdapter(
        api_key=api_key, model=model, base_url=base_url, http_client=http_client
    )
