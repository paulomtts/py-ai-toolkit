import asyncio
import contextlib
import importlib
import json
from datetime import date
from typing import Annotated, Literal

import openai
import pytest

anthropic = pytest.importorskip("anthropic")
httpx2 = pytest.importorskip("httpx2")

from pydantic import BaseModel, ConfigDict, Field, RootModel

from py_ai_toolkit import Attachment, Hooks
from py_ai_toolkit.core.domain.errors import LLMAdapterError, LLMRefusalError
from py_ai_toolkit.core.domain.schemas import (
    CompletionResponse,
    LLMConfig,
    SingleShotValidationConfig,
)
from py_ai_toolkit.core.ports import LLMPort
from py_ai_toolkit.core.toolkit import PyAIToolkit

RULES = "The house rules, the same in every call."
TEMPLATE = "Summarise: {{ text }}"
MARK = {"type": "ephemeral"}
PDF = Attachment(data=b"%PDF-1.7 x", media_type="application/pdf")
CACHED_PDF = Attachment(data=b"%PDF-1.7 x", media_type="application/pdf", cache=True)
PROVIDERS = ("anthropic", "openai")


class Note(BaseModel):
    title: str
    body: str
    score: int = Field(ge=0)


PIECES = ['{"title": "Ol', "á", '", "body": "um', ' dois"', ', "score": 3', "}"]
ANSWER = Note(title="Olá", body="um dois", score=3)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in (
        "CLASSIFIER_API_KEY",
        "LLM_PROVIDER",
        "LLM_MAX_TOKENS",
        "LLM_REASONING_EFFORT",
    ):
        monkeypatch.delenv(name, raising=False)


def _anthropic_reply(body, pieces, stop):
    if not body.get("stream"):
        content = [{"type": "text", "text": "ok"}]
        if body.get("tools"):
            content = [
                {
                    "type": "tool_use",
                    "id": "t1",
                    "name": body["tools"][0]["name"],
                    "input": {"title": "a", "body": "b", "score": 1},
                }
            ]
        return {
            "id": "m1",
            "type": "message",
            "role": "assistant",
            "model": "claude-test",
            "content": content,
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
    usage = {
        "input_tokens": 10,
        "output_tokens": 1,
        "cache_read_input_tokens": 90,
        "cache_creation_input_tokens": 0,
    }
    message = {
        "id": "m1",
        "type": "message",
        "role": "assistant",
        "model": "claude-test",
        "content": [],
        "stop_reason": None,
        "stop_sequence": None,
        "usage": usage,
    }
    tool = {"type": "tool_use", "id": "t1", "name": "Note", "input": {}}
    thought = {"type": "thinking", "thinking": "", "signature": ""}
    thinking = {"type": "thinking_delta", "thinking": "hmm"}
    events = [
        {"type": "message_start", "message": message},
        {"type": "content_block_start", "index": 0, "content_block": thought},
        {"type": "content_block_delta", "index": 0, "delta": thinking},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1, "content_block": tool},
        *(
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "input_json_delta", "partial_json": piece},
            }
            for piece in ["", *pieces]
        ),
        {"type": "content_block_stop", "index": 1},
        {
            "type": "message_delta",
            "delta": {"stop_reason": stop or "tool_use", "stop_sequence": None},
            "usage": {"output_tokens": 25},
        },
        {"type": "message_stop"},
    ]
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in events)


def _openai_reply(body, pieces, stop):
    base = {"id": "c1", "created": 0, "model": "gpt-test"}
    if not body.get("stream"):
        content = '{"title": "a", "body": "b", "score": 1}'
        message = {"role": "assistant", "content": content}
        return {
            **base,
            "object": "chat.completion",
            "choices": [{"index": 0, "finish_reason": "stop", "message": message}],
        }
    base["object"] = "chat.completion.chunk"
    chunks = [
        {
            **base,
            "choices": [{"index": 0, "delta": {"content": p}, "finish_reason": None}],
        }
        for p in pieces
    ]
    chunks.append(
        {
            **base,
            "choices": [{"index": 0, "delta": {}, "finish_reason": stop or "stop"}],
        }
    )
    usage = {"prompt_tokens": 100, "completion_tokens": 25, "total_tokens": 125}
    usage["prompt_tokens_details"] = {"cached_tokens": 90}
    chunks.append({**base, "choices": [], "usage": usage})
    return "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"


def _toolkit(provider, pieces=PIECES, stop=None, **config):
    """A toolkit whose provider is a fake server; returns it with the bodies it got."""
    bodies: list[dict] = []
    if provider == "anthropic":
        http, client_class = httpx2, httpx2.AsyncClient
    else:
        sdk_class = openai.DefaultAsyncHttpxClient.__mro__[1]
        http = importlib.import_module(sdk_class.__module__.split(".")[0])
        client_class = openai.DefaultAsyncHttpxClient

    def handler(request):
        body = json.loads(request.content)
        bodies.append(body)
        reply = _anthropic_reply if provider == "anthropic" else _openai_reply
        answer = reply(body, pieces, stop)
        if isinstance(answer, str):
            return http.Response(
                200,
                content=answer.encode(),
                headers={"content-type": "text/event-stream"},
            )
        return http.Response(200, json=answer)

    config = LLMConfig(
        model="test-model",
        api_key="k",
        base_url="http://fake.test/v1",
        provider=provider,
        **config,
    )
    http_client = client_class(transport=http.MockTransport(handler))
    return PyAIToolkit(main_model_config=config, http_client=http_client), bodies


async def _collect(stream):
    return [response async for response in stream]


def _stream(toolkit, **kwargs):
    return asyncio.run(
        _collect(toolkit.stream_structured(Note, TEMPLATE, text="x", **kwargs))
    )


# ── stream_structured ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("provider", PROVIDERS)
def test_the_answer_grows_and_ends_validated_with_the_usage(provider):
    toolkit, _ = _toolkit(provider)
    *partials, last = _stream(toolkit)

    assert [r.partial for r in partials] == [
        {"title": "Ol"},
        {"title": "Olá"},
        {"title": "Olá", "body": "um"},
        {"title": "Olá", "body": "um dois"},
        {"title": "Olá", "body": "um dois", "score": 3},
    ]
    assert all(r.content == "" for r in partials)
    assert last.partial is None
    assert last.content == ANSWER
    assert last.completion.usage.prompt_tokens == 100
    assert last.completion.usage.completion_tokens == 25
    assert last.completion.usage.prompt_tokens_details.cached_tokens == 90


@pytest.mark.parametrize("provider", PROVIDERS)
def test_the_request_is_the_one_asend_makes_but_streamed(provider):
    toolkit, bodies = _toolkit(provider, reasoning_effort="low")
    call = {"text": "x", "attachments": [PDF], "cached_prefix": RULES}
    asyncio.run(toolkit.asend(Note, TEMPLATE, **call))
    asyncio.run(_collect(toolkit.stream_structured(Note, TEMPLATE, **call)))

    plain, streamed = bodies
    assert streamed.pop("stream") is True
    if provider == "anthropic":
        assert streamed["tools"][0].pop("eager_input_streaming") is True
    else:
        assert streamed.pop("stream_options") == {"include_usage": True}
        assert streamed["reasoning_effort"] == "low"
    plain.pop("stream", None)
    assert streamed == plain


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize(
    "pieces",
    [
        ['{"title": "a", "body": "b", "score": -1}'],
        ['{"title": "a", "score": 1}'],
        ['{"title": "a", "body": ]'],
    ],
    ids=["breaks a rule", "misses a field", "not json"],
)
def test_an_answer_that_does_not_fit_raises_and_never_ends_as_final(provider, pieces):
    toolkit, _ = _toolkit(provider, pieces=pieces)
    seen = []

    async def run():
        async for response in toolkit.stream_structured(Note, TEMPLATE, text="x"):
            seen.append(response)

    with pytest.raises(LLMAdapterError, match="Note"):
        asyncio.run(run())
    assert all(r.partial is not None for r in seen)


@pytest.mark.parametrize(
    ("provider", "stop"), [("anthropic", "max_tokens"), ("openai", "length")]
)
def test_a_cut_off_answer_says_so(provider, stop):
    toolkit, _ = _toolkit(provider, pieces=PIECES[:3], stop=stop)
    with pytest.raises(LLMAdapterError, match="token limit"):
        _stream(toolkit)


@pytest.mark.parametrize(
    ("provider", "stop"), [("anthropic", "refusal"), ("openai", "content_filter")]
)
def test_a_refusal_raises_the_refusal_error(provider, stop):
    toolkit, _ = _toolkit(provider, pieces=PIECES[:2], stop=stop)
    with pytest.raises(LLMRefusalError):
        _stream(toolkit)


@pytest.mark.parametrize(
    ("stop", "error", "words"),
    [
        ("content_filter", LLMRefusalError, "refused"),
        ("length", LLMAdapterError, "token limit"),
        ("stop", LLMAdapterError, "not JSON"),
    ],
)
def test_plain_text_is_reported_by_the_reason_it_stopped(stop, error, words):
    toolkit, _ = _toolkit("openai", pieces=["I'm sorry, ", "I can't."], stop=stop)
    with pytest.raises(error, match=words):
        _stream(toolkit)


class Cat(BaseModel):
    kind: Literal["cat"]
    born: date


class Dog(BaseModel):
    kind: Literal["dog"]


class Pets(BaseModel):
    model_config = ConfigDict(strict=True)

    pets: list[Annotated[Cat | Dog, Field(discriminator="kind")]]
    seen: date

    def model_post_init(self, _context):
        self.pets[0].kind.upper()


@pytest.mark.parametrize("provider", PROVIDERS)
def test_models_whose_half_written_form_would_not_build_are_streamed(provider):
    text = '{"pets": [{"kind": "cat", "born": "2026-01-02"}], "seen": "2026-01-03"}'
    toolkit, _ = _toolkit(provider, pieces=list(text))
    *partials, last = asyncio.run(_collect(toolkit.stream_structured(Pets, "x")))
    assert {"pets": [{"kind": "cat"}]} in [r.partial for r in partials]
    assert last.content == Pets.model_validate_json(text)


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_root_model_is_streamed_as_its_list(provider):
    toolkit, _ = _toolkit(provider, pieces=["[1, ", "2, ", "3]"])
    *partials, last = asyncio.run(
        _collect(toolkit.stream_structured(RootModel[list[int]], "x"))
    )
    assert [r.partial for r in partials] == [[1], [1, 2], [1, 2, 3]]
    assert last.content.root == [1, 2, 3]


@pytest.mark.parametrize("provider", PROVIDERS)
def test_an_empty_answer_raises(provider):
    toolkit, _ = _toolkit(provider, pieces=[])
    with pytest.raises(LLMAdapterError, match="No response content"):
        _stream(toolkit)


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_raw_line_break_in_a_streamed_string_is_kept(provider):
    toolkit, _ = _toolkit(
        provider, pieces=['{"title": "a\nb", ', '"body": "c", "score": 0}']
    )
    *partials, last = _stream(toolkit)
    assert partials[0].partial == {"title": "a\nb"}
    assert partials[-1].partial == {"title": "a\nb", "body": "c", "score": 0}
    assert last.content.title == "a\nb"


@pytest.mark.parametrize("provider", PROVIDERS)
def test_a_caller_may_stop_reading_early(provider):
    toolkit, bodies = _toolkit(provider)

    async def run():
        stream = toolkit.stream_structured(Note, TEMPLATE, text="x")
        async for response in stream:
            await stream.aclose()
            return response

    assert asyncio.run(run()).partial == {"title": "Ol"}
    assert len(bodies) == 1


def test_hooks_see_the_call_and_its_final_response():
    toolkit, _ = _toolkit("anthropic")
    seen = []

    async def record(ctx):
        seen.append(ctx)

    _stream(
        toolkit,
        hooks=Hooks(before_llm_call=record, after_llm_call=record),
        cached_prefix=RULES,
    )
    before, after = seen
    assert before.response_model is Note
    assert before.cached_prefix == RULES
    assert before.messages == [{"role": "system", "content": "Summarise: x"}]
    assert after.response.content == ANSWER
    assert after.response.partial is None


# ── cached_prefix and Attachment.cache ─────────────────────────────────────────


def _call(toolkit, method, **kwargs):
    if method == "chat":
        asyncio.run(toolkit.chat(TEMPLATE, text="x", **kwargs))
    elif method == "asend":
        asyncio.run(toolkit.asend(Note, TEMPLATE, text="x", **kwargs))
    elif method == "stream":
        asyncio.run(_collect(toolkit.stream(TEMPLATE, text="x", **kwargs)))
    else:
        _stream(toolkit, **kwargs)


METHODS = ("chat", "stream", "asend", "stream_structured")


@pytest.mark.parametrize("method", METHODS)
def test_anthropic_gets_the_prefix_first_and_marked(method):
    toolkit, bodies = _toolkit("anthropic")
    _call(toolkit, method, cached_prefix=RULES)

    system = bodies[0]["system"]
    assert system[0] == {"type": "text", "text": RULES, "cache_control": MARK}
    assert all("cache_control" not in block for block in system[1:])
    assert "Summarise: x" not in json.dumps(system)
    assert "Summarise: x" in json.dumps(bodies[0]["messages"])


@pytest.mark.parametrize("method", METHODS)
def test_openai_gets_the_prefix_first_and_no_mark(method):
    toolkit, bodies = _toolkit("openai")
    _call(toolkit, method, cached_prefix=RULES)

    messages = bodies[0]["messages"]
    assert [m["role"] for m in messages] == ["system"]
    assert messages[0]["content"].startswith(f"{RULES}\n\nSummarise: x")
    assert "cache_control" not in json.dumps(bodies[0])


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("method", METHODS)
def test_no_prefix_and_a_blank_one_send_the_same_request(provider, method):
    toolkit, bodies = _toolkit(provider)
    _call(toolkit, method)
    _call(toolkit, method, cached_prefix="  ")
    assert bodies[0] == bodies[1]
    assert "cache_control" not in json.dumps(bodies[0])


def test_a_prefix_is_sent_as_written_and_never_rendered():
    toolkit, bodies = _toolkit("anthropic")
    _call(toolkit, "chat", cached_prefix="Use {{ text }} literally.")
    assert bodies[0]["system"][0]["text"] == "Use {{ text }} literally."


def test_a_prefix_that_is_not_text_raises_before_any_call():
    toolkit, bodies = _toolkit("anthropic")
    with pytest.raises(TypeError, match="cached_prefix"):
        _call(toolkit, "chat", cached_prefix=["a"])
    with pytest.raises(TypeError, match="cached_prefix"):
        asyncio.run(toolkit.run_task(TEMPLATE, Note, {"cached_prefix": RULES}))
    assert bodies == []


def test_an_attachment_is_marked_for_anthropic_only():
    toolkit, bodies = _toolkit("anthropic")
    _call(toolkit, "chat", attachments=[PDF, CACHED_PDF])
    blocks = bodies[0]["messages"][0]["content"]
    assert [block.get("cache_control") for block in blocks] == [None, MARK, None]

    toolkit, bodies = _toolkit("openai")
    _call(toolkit, "chat", attachments=[PDF, CACHED_PDF])
    assert "cache_control" not in json.dumps(bodies[0])


def test_more_marks_than_anthropic_takes_raise_before_any_call():
    toolkit, bodies = _toolkit("anthropic")
    _call(toolkit, "chat", attachments=[CACHED_PDF] * 3, cached_prefix=RULES)
    with pytest.raises(LLMAdapterError, match="at most 4"):
        _call(toolkit, "chat", attachments=[CACHED_PDF] * 4, cached_prefix=RULES)
    assert len(bodies) == 1


def test_run_task_sends_the_prefix_with_the_task_and_every_validation():
    toolkit, bodies = _toolkit("anthropic")
    config = SingleShotValidationConfig(issues=["The title is short."], max_retries=0)
    with contextlib.suppress(Exception):  # the fake answers every call with a Note
        asyncio.run(
            toolkit.run_task(
                TEMPLATE, Note, {"text": "x"}, config=config, cached_prefix=RULES
            )
        )
    assert len(bodies) >= 2
    for body in bodies:
        assert body["system"][0]["text"] == RULES
        assert RULES not in json.dumps(body["messages"])


# ── ports written before these parameters ──────────────────────────────────────


class OldPort(LLMPort):
    _model = "old"
    _embedding_model = ""

    async def embed(self, text):
        raise NotImplementedError

    async def embed_batch(self, texts):
        raise NotImplementedError

    async def chat(self, messages):
        return messages

    async def stream(self, messages):
        yield messages

    async def asend(self, messages, response_model):
        raise NotImplementedError


def test_an_older_port_keeps_working_and_says_it_cannot_stream_structured():
    toolkit, _ = _toolkit("anthropic")
    toolkit.llm_client = OldPort()
    assert asyncio.run(toolkit.chat(TEMPLATE, text="x"))[0]["content"] == "Summarise: x"
    with pytest.raises(LLMAdapterError, match="OldPort"):
        _stream(toolkit)


def test_a_response_is_not_partial_unless_it_says_so():
    assert CompletionResponse.model_fields["partial"].default is None
