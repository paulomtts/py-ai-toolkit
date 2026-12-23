import asyncio
import json
import sys

import pytest

anthropic = pytest.importorskip("anthropic")
httpx2 = pytest.importorskip("httpx2")

from pydantic import BaseModel

from py_ai_toolkit import factories
from py_ai_toolkit.adapters import anthropic_adapter as anthropic_adapter_module
from py_ai_toolkit.adapters.anthropic_adapter import (
    DEFAULT_MAX_TOKENS,
    AnthropicAdapter,
    split_system,
)
from py_ai_toolkit.adapters.instructor_adapter import InstructorAdapter
from py_ai_toolkit.core.domain.errors import LLMAdapterError, LLMRefusalError
from py_ai_toolkit.core.domain.schemas import LLMConfig
from py_ai_toolkit.core.toolkit import PyAIToolkit


class Purchase(BaseModel):
    product: str
    quantity: int


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in ("CLASSIFIER_API_KEY", "LLM_PROVIDER", "LLM_MAX_TOKENS"):
        monkeypatch.delenv(name, raising=False)


def _message(content, stop_reason="end_turn", usage=None):
    return {
        "id": "msg_1",
        "type": "message",
        "role": "assistant",
        "model": "claude-test",
        "content": content,
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": usage or {"input_tokens": 11, "output_tokens": 7},
    }


def _sse(events):
    body = "".join(
        f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events
    )
    return httpx2.Response(
        200, content=body.encode(), headers={"content-type": "text/event-stream"}
    )


def _adapter(responder, **kwargs):
    """An adapter whose Anthropic client answers from `responder`; no network."""
    requests = []

    def handler(request):
        body = json.loads(request.content)
        requests.append({"url": str(request.url), "body": body})
        return responder(body)

    http_client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    adapter = AnthropicAdapter(
        model="claude-test", api_key="k", http_client=http_client, **kwargs
    )
    return adapter, requests


def _json_reply(payload):
    return lambda body: httpx2.Response(200, json=payload)


def adapter_mode():
    return AnthropicAdapter(model="claude-test", api_key="k").client.mode


SYSTEM_ONLY = [{"role": "system", "content": "Extract the purchase: 5 apples"}]


def test_provider_defaults_to_openai_and_builds_the_instructor_adapter():
    toolkit = PyAIToolkit(LLMConfig(model="gpt", api_key="k"))

    assert LLMConfig().provider is None
    assert isinstance(toolkit.llm_client, InstructorAdapter)


def test_llm_provider_env_var_selects_anthropic(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "anthropic")

    toolkit = PyAIToolkit(LLMConfig(model="claude-test", api_key="k"))

    assert isinstance(toolkit.llm_client, AnthropicAdapter)


def test_unknown_provider_is_rejected():
    with pytest.raises(ValueError):
        LLMConfig(provider="gemini")
    with pytest.raises(ValueError, match="Unknown LLM provider"):
        factories.create_llm_client(
            model="m", embedding_model="", api_key="k", provider="gemini"
        )


def test_alternative_models_keep_their_own_provider():
    toolkit = PyAIToolkit(
        main_model_config=LLMConfig(model="gpt", api_key="k"),
        alternative_models_configs=[
            LLMConfig(model="claude-test", api_key="k", provider="anthropic")
        ],
    )

    assert isinstance(toolkit.llm_client, InstructorAdapter)
    assert isinstance(toolkit.alternative_llm_clients[0], AnthropicAdapter)


def test_missing_extra_raises_a_clear_import_error(monkeypatch):
    monkeypatch.setitem(sys.modules, "anthropic", None)
    monkeypatch.delitem(sys.modules, "py_ai_toolkit.adapters.anthropic_adapter")

    with pytest.raises(ImportError, match=r"py-ai-toolkit\[anthropic\]"):
        factories.create_llm_client(
            model="m", embedding_model="", api_key="k", provider="anthropic"
        )


def test_split_system_hoists_system_and_developer_messages():
    system, turns = split_system(
        [
            {"role": "system", "content": "Be terse."},
            {"role": "developer", "content": "Answer in English."},
            {"role": "user", "content": "Hi"},
        ]
    )

    assert system == "Be terse.\n\nAnswer in English."
    assert turns == [{"role": "user", "content": "Hi"}]


def test_a_prompt_rendered_as_a_lone_system_message_is_sent_as_the_user_turn():
    system, turns = split_system(SYSTEM_ONLY)

    assert system is None
    assert turns == [{"role": "user", "content": SYSTEM_ONLY[0]["content"]}]


def test_asend_goes_through_instructor_tools_mode_without_forcing_the_tool():
    assert adapter_mode() == anthropic_adapter_module.instructor.Mode.TOOLS
    tool_reply = _message(
        [
            {
                "type": "tool_use",
                "id": "toolu_1",
                "name": "Purchase",
                "input": {"product": "apple", "quantity": 5},
            }
        ],
        stop_reason="tool_use",
    )
    adapter, requests = _adapter(_json_reply(tool_reply))

    response = asyncio.run(adapter.asend(SYSTEM_ONLY, Purchase))

    assert isinstance(response.content, Purchase)
    assert response.content.model_dump() == {"product": "apple", "quantity": 5}
    body = requests[0]["body"]
    assert requests[0]["url"].endswith("/v1/messages")
    assert body["max_tokens"] == DEFAULT_MAX_TOKENS
    assert body["tools"][0]["name"] == "Purchase"
    assert body["tool_choice"] == {"type": "auto", "disable_parallel_tool_use": True}
    assert body["messages"] == [
        {"role": "user", "content": "Extract the purchase: 5 apples"}
    ]
    assert "tool" in body["system"]
    assert "temperature" not in body and "top_p" not in body
    usage = response.completion.usage
    assert (usage.prompt_tokens, usage.completion_tokens, usage.total_tokens) == (
        11,
        7,
        18,
    )
    assert json.loads(response.completion.choices[0].message.content) == {
        "product": "apple",
        "quantity": 5,
    }


def test_toolkit_asend_returns_the_structured_response_on_anthropic():
    tool_reply = _message(
        [
            {
                "type": "tool_use",
                "id": "toolu_1",
                "name": "Purchase",
                "input": {"product": "pear", "quantity": 2},
            }
        ],
        stop_reason="tool_use",
    )
    adapter, _ = _adapter(_json_reply(tool_reply))
    toolkit = PyAIToolkit(LLMConfig(model="gpt", api_key="k"))
    toolkit.llm_client = adapter

    response = asyncio.run(
        toolkit.asend(Purchase, template="Extract: {{ m }}", m="2 pears")
    )

    assert response.response_model.model_dump() == {"product": "pear", "quantity": 2}


def test_chat_returns_text_and_usage_with_cache_tokens_counted_as_prompt():
    reply = _message(
        [{"type": "text", "text": "Hello"}],
        usage={
            "input_tokens": 3,
            "output_tokens": 2,
            "cache_read_input_tokens": 10,
            "cache_creation_input_tokens": 5,
        },
    )
    adapter, requests = _adapter(_json_reply(reply), max_tokens=512)

    response = asyncio.run(
        adapter.chat(
            [
                {"role": "system", "content": "Be terse."},
                {"role": "user", "content": "Hi"},
            ]
        )
    )

    assert response.content == "Hello"
    body = requests[0]["body"]
    assert body["system"] == "Be terse."
    assert body["messages"] == [{"role": "user", "content": "Hi"}]
    assert body["max_tokens"] == 512
    usage = response.completion.usage
    assert (usage.prompt_tokens, usage.completion_tokens, usage.total_tokens) == (
        18,
        2,
        20,
    )
    assert usage.prompt_tokens_details.cached_tokens == 10
    assert response.completion.choices[0].finish_reason == "stop"


def test_chat_without_text_raises():
    adapter, _ = _adapter(_json_reply(_message([])))

    with pytest.raises(LLMAdapterError):
        asyncio.run(adapter.chat(SYSTEM_ONLY))


def test_stream_yields_text_chunks_then_one_usage_chunk():
    events = [
        {
            "type": "message_start",
            "message": _message(
                [], stop_reason=None, usage={"input_tokens": 9, "output_tokens": 1}
            ),
        },
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "text", "text": ""},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "Hel"},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": "lo"},
        },
        {"type": "content_block_stop", "index": 0},
        {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn", "stop_sequence": None},
            "usage": {"output_tokens": 4},
        },
        {"type": "message_stop"},
    ]
    adapter, requests = _adapter(lambda body: _sse(events))

    async def collect():
        return [chunk async for chunk in adapter.stream(SYSTEM_ONLY)]

    chunks = asyncio.run(collect())

    assert requests[0]["body"]["stream"] is True
    assert [c.content for c in chunks] == ["Hel", "lo", ""]
    assert chunks[0].completion.choices[0].delta.content == "Hel"
    final = chunks[-1].completion
    assert final.choices == []
    assert (
        final.usage.prompt_tokens,
        final.usage.completion_tokens,
        final.usage.total_tokens,
    ) == (9, 4, 13)


def _refusal_events(text):
    events = [
        {
            "type": "message_start",
            "message": _message(
                [], stop_reason=None, usage={"input_tokens": 9, "output_tokens": 1}
            ),
        },
    ]
    if text:
        events += [
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": text},
            },
            {"type": "content_block_stop", "index": 0},
        ]
    events += [
        {
            "type": "message_delta",
            "delta": {"stop_reason": "refusal", "stop_sequence": None},
            "usage": {"output_tokens": 3},
        },
        {"type": "message_stop"},
    ]
    return events


@pytest.mark.parametrize("text", ["", "Par"])
def test_a_stream_that_ends_in_refusal_yields_its_usage_then_raises(text):
    adapter, _ = _adapter(lambda body: _sse(_refusal_events(text)))
    chunks = []

    async def collect():
        async for chunk in adapter.stream(SYSTEM_ONLY):
            chunks.append(chunk)

    with pytest.raises(LLMRefusalError) as raised:
        asyncio.run(collect())

    assert isinstance(raised.value, LLMAdapterError)
    assert raised.value.code == "content_filter"
    assert [c.content for c in chunks] == ([text] if text else []) + [""]
    assert chunks[-1].completion.usage.completion_tokens == 3


def test_reasoning_effort_maps_to_output_config_effort():
    adapter, requests = _adapter(
        _json_reply(_message([{"type": "text", "text": "ok"}])),
        reasoning_effort="high",
    )

    asyncio.run(adapter.chat(SYSTEM_ONLY))

    body = requests[0]["body"]
    assert body["output_config"] == {"effort": "high"}
    assert "thinking" not in body


def test_openai_only_efforts_map_to_the_lowest_anthropic_effort():
    assert anthropic_adapter_module.effort_for("minimal") == "low"
    assert anthropic_adapter_module.effort_for("none") == "low"
    assert anthropic_adapter_module.effort_for("") is None


def test_unknown_reasoning_effort_is_rejected_at_construction():
    with pytest.raises(ValueError, match="reasoning_effort"):
        AnthropicAdapter(model="claude-test", api_key="k", reasoning_effort="ultra")


def test_no_effort_sends_no_output_config():
    adapter, requests = _adapter(
        _json_reply(_message([{"type": "text", "text": "ok"}]))
    )

    asyncio.run(adapter.chat(SYSTEM_ONLY))

    assert "output_config" not in requests[0]["body"]


def test_embeddings_on_the_anthropic_provider_raise_a_clear_error():
    adapter, requests = _adapter(_json_reply({}))

    with pytest.raises(LLMAdapterError, match="no embedding model"):
        asyncio.run(adapter.embed("hello"))
    with pytest.raises(LLMAdapterError, match="no embedding model"):
        asyncio.run(adapter.embed_batch(["a", "b"]))
    assert requests == []


def test_base_url_override_reaches_the_anthropic_client():
    adapter = AnthropicAdapter(
        model="claude-test", api_key="k", base_url="http://proxy.local"
    )

    assert str(adapter.anthropic_client.base_url).startswith("http://proxy.local")


def test_llm_config_max_tokens_reaches_the_request(monkeypatch):
    monkeypatch.setenv("LLM_MAX_TOKENS", "2048")

    toolkit = PyAIToolkit(
        LLMConfig(model="claude-test", api_key="k", provider="anthropic")
    )

    assert toolkit.llm_client._max_tokens == 2048


def test_toolkit_shared_http_client_reaches_the_anthropic_client():
    import openai

    shared = openai.DefaultAsyncHttpxClient()

    toolkit = PyAIToolkit(
        LLMConfig(model="gpt", api_key="k"),
        alternative_models_configs=[
            LLMConfig(model="claude-test", api_key="k", provider="anthropic")
        ],
        http_client=shared,
    )

    assert toolkit.alternative_llm_clients[0].anthropic_client._client is shared
