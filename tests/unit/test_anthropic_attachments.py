import asyncio
import base64
import json

import pytest

anthropic = pytest.importorskip("anthropic")
httpx2 = pytest.importorskip("httpx2")

from pydantic import BaseModel

from py_ai_toolkit import Attachment
from py_ai_toolkit.adapters.anthropic_adapter import (
    AnthropicAdapter,
    to_content_block,
    with_attachments,
)
from py_ai_toolkit.core.domain.errors import LLMAdapterError
from py_ai_toolkit.core.domain.schemas import LLMConfig
from py_ai_toolkit.core.toolkit import PyAIToolkit

PDF_BYTES = b"%PDF-1.7\n" + bytes(range(256)) * 4
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + bytes(range(200))
PDF = Attachment(data=PDF_BYTES, media_type="application/pdf")
NAMED_PDF = Attachment(data=PDF_BYTES, media_type="application/pdf", name="a.pdf")
PNG = Attachment(data=PNG_BYTES, media_type="image/png")
PROMPT = "Extract the purchase from the attached file."
SYSTEM_ONLY = [{"role": "system", "content": PROMPT}]


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


PDF_BLOCK = {
    "type": "document",
    "source": {
        "type": "base64",
        "media_type": "application/pdf",
        "data": _b64(PDF_BYTES),
    },
}
PNG_BLOCK = {
    "type": "image",
    "source": {"type": "base64", "media_type": "image/png", "data": _b64(PNG_BYTES)},
}
TEXT_BLOCK = {"type": "text", "text": PROMPT}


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


TEXT_REPLY = _message([{"type": "text", "text": "ok"}])
TOOL_REPLY = _message(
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
STREAM_EVENTS = [
    {
        "type": "message_start",
        "message": _message(
            [], stop_reason=None, usage={"input_tokens": 9, "output_tokens": 1}
        ),
    },
    {
        "type": "content_block_delta",
        "index": 0,
        "delta": {"type": "text_delta", "text": "ok"},
    },
    {
        "type": "message_delta",
        "delta": {"stop_reason": "end_turn", "stop_sequence": None},
        "usage": {"output_tokens": 2},
    },
    {"type": "message_stop"},
]


def _responder(method):
    if method == "stream":
        return lambda body: _sse(STREAM_EVENTS)
    reply = TOOL_REPLY if method == "asend" else TEXT_REPLY
    return lambda body: httpx2.Response(200, json=reply)


async def _call(adapter, method, messages, attachments=None):
    kwargs = {} if attachments is None else {"attachments": attachments}
    if method == "chat":
        return await adapter.chat(messages, **kwargs)
    if method == "stream":
        return [chunk async for chunk in adapter.stream(messages, **kwargs)]
    return await adapter.asend(messages, Purchase, **kwargs)


METHODS = ["chat", "stream", "asend"]


def test_a_pdf_becomes_a_document_block():
    assert to_content_block(PDF) == PDF_BLOCK


def test_a_named_pdf_carries_its_name_as_the_title():
    assert to_content_block(NAMED_PDF) == {**PDF_BLOCK, "title": "a.pdf"}


@pytest.mark.parametrize(
    "media_type", ["image/jpeg", "image/png", "image/gif", "image/webp"]
)
def test_each_image_type_becomes_an_image_block(media_type):
    block = to_content_block(
        Attachment(data=PNG_BYTES, media_type=media_type, name="ignored")
    )

    assert block == {
        "type": "image",
        "source": {
            "type": "base64",
            "media_type": media_type,
            "data": _b64(PNG_BYTES),
        },
    }


def test_the_base64_decodes_to_the_input_and_holds_no_line_break():
    data = to_content_block(PDF)["source"]["data"]

    assert "\n" not in data
    assert base64.b64decode(data, validate=True) == PDF_BYTES


def test_an_unsupported_media_type_names_it_and_the_provider():
    with pytest.raises(LLMAdapterError, match=r"text/plain.*anthropic"):
        to_content_block(Attachment(data=b"hi", media_type="text/plain"))


def test_a_string_user_turn_becomes_the_blocks_then_one_text_block():
    turns = [{"role": "user", "content": PROMPT}]

    assert with_attachments(turns, [PDF, PNG]) == [
        {"role": "user", "content": [PDF_BLOCK, PNG_BLOCK, TEXT_BLOCK]}
    ]
    assert turns == [{"role": "user", "content": PROMPT}]


def test_a_block_list_turn_gets_the_blocks_in_front():
    turns = [{"role": "user", "content": [TEXT_BLOCK]}]

    assert with_attachments(turns, [PNG]) == [
        {"role": "user", "content": [PNG_BLOCK, TEXT_BLOCK]}
    ]


def test_only_the_first_user_turn_changes():
    turns = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "reply"},
        {"role": "user", "content": "second"},
    ]

    result = with_attachments(turns, [PDF])

    assert result[0]["content"] == [PDF_BLOCK, {"type": "text", "text": "first"}]
    assert result[1:] == turns[1:]


def test_no_attachments_returns_the_turns_as_they_were():
    turns = [{"role": "user", "content": PROMPT}]

    assert with_attachments(turns, ()) == turns


@pytest.mark.parametrize("method", METHODS)
def test_one_pdf_goes_before_the_prompt(method):
    adapter, requests = _adapter(_responder(method))

    asyncio.run(_call(adapter, method, SYSTEM_ONLY, [PDF]))

    assert requests[0]["body"]["messages"] == [
        {"role": "user", "content": [PDF_BLOCK, TEXT_BLOCK]}
    ]


@pytest.mark.parametrize("method", METHODS)
def test_a_pdf_then_an_image_keep_their_order(method):
    adapter, requests = _adapter(_responder(method))

    asyncio.run(_call(adapter, method, SYSTEM_ONLY, [NAMED_PDF, PNG]))

    assert requests[0]["body"]["messages"] == [
        {
            "role": "user",
            "content": [{**PDF_BLOCK, "title": "a.pdf"}, PNG_BLOCK, TEXT_BLOCK],
        }
    ]


def test_asend_keeps_the_tool_instruction_in_system_and_the_tool_choice():
    adapter, requests = _adapter(_responder("asend"))

    response = asyncio.run(_call(adapter, "asend", SYSTEM_ONLY, [PDF]))

    body = requests[0]["body"]
    assert response.content.model_dump() == {"product": "apple", "quantity": 5}
    assert "tool" in body["system"]
    assert body["tool_choice"] == {"type": "auto", "disable_parallel_tool_use": True}


@pytest.mark.parametrize("method", METHODS)
def test_an_unsupported_media_type_raises_before_any_request(method):
    adapter, requests = _adapter(_responder(method))
    text = Attachment(data=b"hi", media_type="text/plain")

    with pytest.raises(LLMAdapterError, match="text/plain"):
        asyncio.run(_call(adapter, method, SYSTEM_ONLY, [text]))

    assert requests == []


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("attachments", [None, ()])
def test_a_call_without_attachments_sends_the_body_it_sent_before(method, attachments):
    adapter, requests = _adapter(_responder(method))

    asyncio.run(_call(adapter, method, SYSTEM_ONLY, attachments))

    assert requests[0]["body"]["messages"] == [{"role": "user", "content": PROMPT}]


def test_toolkit_asend_sends_the_document_and_returns_the_structured_answer():
    adapter, requests = _adapter(_responder("asend"))
    toolkit = PyAIToolkit(LLMConfig(model="gpt", api_key="k"))
    toolkit.llm_client = adapter

    response = asyncio.run(toolkit.asend(Purchase, PROMPT, attachments=[PDF]))

    assert response.response_model.model_dump() == {
        "product": "apple",
        "quantity": 5,
    }
    assert requests[0]["body"]["messages"][0]["content"][0] == PDF_BLOCK
