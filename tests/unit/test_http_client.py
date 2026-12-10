import asyncio
import importlib
import inspect

import openai
import pytest

from py_ai_toolkit import factories
from py_ai_toolkit.adapters import instructor_adapter as instructor_adapter_module
from py_ai_toolkit.adapters.instructor_adapter import InstructorAdapter
from py_ai_toolkit.core.domain.schemas import LLMConfig
from py_ai_toolkit.core.toolkit import PyAIToolkit


@pytest.fixture(autouse=True)
def _no_classifier(monkeypatch):
    monkeypatch.delenv("CLASSIFIER_API_KEY", raising=False)


def _shared_client(**kwargs):
    return openai.DefaultAsyncHttpxClient(**kwargs)


def _mock_transport_client(handler):
    # openai 2.x is built on httpx and 3.x on httpx2; mock the one installed.
    sdk_http_client = openai.DefaultAsyncHttpxClient.__mro__[1]
    http_module = importlib.import_module(sdk_http_client.__module__.split(".")[0])
    return openai.DefaultAsyncHttpxClient(
        transport=http_module.MockTransport(handler)
    ), http_module


def _capture_openai_kwargs(monkeypatch):
    calls = []
    real = instructor_adapter_module.AsyncOpenAI

    def spy(**kwargs):
        calls.append(kwargs)
        return real(**kwargs)

    monkeypatch.setattr(instructor_adapter_module, "AsyncOpenAI", spy)
    return calls


def test_adapter_hands_the_caller_client_to_openai():
    shared = _shared_client()

    adapter = InstructorAdapter(
        model="m", embedding_model="e", api_key="k", http_client=shared
    )

    assert adapter.openai_client._client is shared


def test_adapter_without_a_client_builds_openai_exactly_as_before(monkeypatch):
    calls = _capture_openai_kwargs(monkeypatch)

    InstructorAdapter(model="m", embedding_model="e", api_key="k")

    assert calls == [{"api_key": "k", "base_url": "http://localhost:11434/v1"}]


def test_create_llm_client_passes_the_client_through():
    shared = _shared_client()

    client = factories.create_llm_client(
        model="m", embedding_model="e", api_key="k", http_client=shared
    )

    assert client.openai_client._client is shared


def test_toolkit_shares_one_client_across_main_and_alternative_models():
    shared = _shared_client()

    toolkit = PyAIToolkit(
        main_model_config=LLMConfig(model="main", api_key="k"),
        alternative_models_configs=[
            LLMConfig(model="alt-1", api_key="k", base_url="http://alt-1/v1"),
            LLMConfig(model="alt-2", api_key="k", base_url="http://alt-2/v1"),
        ],
        http_client=shared,
    )

    clients = [toolkit.llm_client, *toolkit.alternative_llm_clients]
    assert len(clients) == 3
    assert all(client.openai_client._client is shared for client in clients)


def test_toolkits_built_on_one_client_share_it():
    shared = _shared_client()

    chat = PyAIToolkit(LLMConfig(model="chat", api_key="k"), http_client=shared)
    embeddings = PyAIToolkit(
        LLMConfig(embedding_model="emb", api_key="k"), http_client=shared
    )

    assert chat.llm_client.openai_client._client is shared
    assert embeddings.llm_client.openai_client._client is shared


def test_toolkit_without_a_client_gives_each_model_its_own():
    toolkit = PyAIToolkit(
        main_model_config=LLMConfig(model="main", api_key="k"),
        alternative_models_configs=[LLMConfig(model="alt", api_key="k")],
    )

    main_http = toolkit.llm_client.openai_client._client
    alt_http = toolkit.alternative_llm_clients[0].openai_client._client
    assert main_http is not alt_http


def test_toolkit_http_client_defaults_to_none():
    assert inspect.signature(PyAIToolkit).parameters["http_client"].default is None


def test_embed_request_goes_through_the_caller_client():
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return http_module.Response(
            200,
            json={
                "object": "list",
                "data": [{"object": "embedding", "index": 0, "embedding": [0.5]}],
                "model": "emb",
                "usage": {"prompt_tokens": 2, "total_tokens": 2},
            },
        )

    shared, http_module = _mock_transport_client(handler)
    toolkit = PyAIToolkit(
        LLMConfig(embedding_model="emb", api_key="k", base_url="http://provider/v1"),
        http_client=shared,
    )

    response = asyncio.run(toolkit.embed("hello"))

    assert response.embedding == [0.5]
    assert seen == ["http://provider/v1/embeddings"]


def test_classifier_factory_passes_the_client_through(monkeypatch):
    pytest.importorskip("typesafe_sdk")
    import py_ai_toolkit.adapters.jev_adapter as jev_adapter_module

    calls = []
    monkeypatch.setattr(
        jev_adapter_module,
        "AsyncTypeSafeClient",
        lambda **kwargs: calls.append(kwargs) or object(),
    )
    shared = object()

    factories.create_classifier("test-key", http_client=shared)

    assert calls == [
        {
            "api_key": "test-key",
            "model": "jev-latest",
            "base_url": None,
            "http_client": shared,
        }
    ]
