import asyncio
import base64
import importlib
import json

import openai
import pytest
from pydantic import BaseModel

from py_ai_toolkit import Attachment
from py_ai_toolkit.adapters.instructor_adapter import (
    InstructorAdapter,
    to_content_part,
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


def _data_url(media_type: str, data: bytes) -> str:
    return f"data:{media_type};base64,{base64.b64encode(data).decode('ascii')}"


PDF_PART = {
    "type": "file",
    "file": {
        "filename": "document.pdf",
        "file_data": _data_url("application/pdf", PDF_BYTES),
    },
}
NAMED_PDF_PART = {
    "type": "file",
    "file": {"filename": "a.pdf", "file_data": _data_url("application/pdf", PDF_BYTES)},
}
PNG_PART = {
    "type": "image_url",
    "image_url": {"url": _data_url("image/png", PNG_BYTES)},
}


class Purchase(BaseModel):
    product: str
    quantity: int


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in ("CLASSIFIER_API_KEY", "LLM_PROVIDER", "LLM_REASONING_EFFORT"):
        monkeypatch.delenv(name, raising=False)


def _mock_transport_client(handler):
    # openai 2.x is built on httpx and 3.x on httpx2; mock the one installed.
    sdk_http_client = openai.DefaultAsyncHttpxClient.__mro__[1]
    http_module = importlib.import_module(sdk_http_client.__module__.split(".")[0])
    return openai.DefaultAsyncHttpxClient(
        transport=http_module.MockTransport(handler)
    ), http_module


def _completion(content: str) -> dict:
    return {
        "id": "chatcmpl-1",
        "object": "chat.completion",
        "created": 0,
        "model": "gpt-test",
        "choices": [
            {
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": content},
            }
        ],
        "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
    }


def _sse_body() -> bytes:
    chunks = [
        {
            "id": "chatcmpl-1",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "gpt-test",
            "choices": [{"index": 0, "delta": {"content": "ok"}}],
        },
        {
            "id": "chatcmpl-1",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "gpt-test",
            "choices": [],
            "usage": {"prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6},
        },
    ]
    lines = [f"data: {json.dumps(chunk)}\n\n" for chunk in chunks]
    return ("".join(lines) + "data: [DONE]\n\n").encode()


def _ok(method):
    def respond(http_module, body):
        if method == "stream":
            return http_module.Response(
                200, content=_sse_body(), headers={"content-type": "text/event-stream"}
            )
        content = (
            json.dumps({"product": "apple", "quantity": 5})
            if method == "asend"
            else "ok"
        )
        return http_module.Response(200, json=_completion(content))

    return respond


def _error(status, message="this model cannot read files"):
    def respond(http_module, body):
        return http_module.Response(
            status,
            json={"error": {"message": message, "type": "invalid_request_error"}},
        )

    return respond


def _adapter(respond):
    """An adapter whose OpenAI client answers from `respond`; no network."""
    requests = []

    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        return respond(http_module, body)

    http_client, http_module = _mock_transport_client(handler)
    adapter = InstructorAdapter(
        model="gpt-test",
        embedding_model="",
        api_key="k",
        base_url="http://provider/v1",
        http_client=http_client,
    )
    adapter.openai_client.max_retries = 0
    return adapter, requests


async def _call(adapter, method, messages, attachments=None):
    kwargs = {} if attachments is None else {"attachments": attachments}
    if method == "chat":
        return await adapter.chat(messages, **kwargs)
    if method == "stream":
        return [chunk async for chunk in adapter.stream(messages, **kwargs)]
    return await adapter.asend(messages, Purchase, **kwargs)


METHODS = ["chat", "stream", "asend"]


def _text(content) -> str:
    """A message's text, whether sent as a string or as text parts."""
    if isinstance(content, str):
        return content
    return "".join(part["text"] for part in content if part["type"] == "text")


def test_a_pdf_becomes_a_file_part_named_document_pdf():
    assert to_content_part(PDF) == PDF_PART


def test_a_named_pdf_keeps_its_name_as_the_filename():
    assert to_content_part(NAMED_PDF) == NAMED_PDF_PART


@pytest.mark.parametrize(
    "media_type", ["image/jpeg", "image/png", "image/gif", "image/webp"]
)
def test_each_image_type_becomes_an_image_url_data_url(media_type):
    part = to_content_part(Attachment(data=PNG_BYTES, media_type=media_type))

    assert part == {
        "type": "image_url",
        "image_url": {"url": _data_url(media_type, PNG_BYTES)},
    }


def test_an_unsupported_media_type_names_it_and_the_provider():
    with pytest.raises(LLMAdapterError, match=r"text/plain.*openai"):
        to_content_part(Attachment(data=b"hi", media_type="text/plain"))


def test_a_lone_system_message_gains_one_user_message_holding_the_parts():
    messages = [{"role": "system", "content": PROMPT}]

    result = with_attachments(messages, [PDF, PNG])

    assert result == [
        {"role": "system", "content": PROMPT},
        {"role": "user", "content": [PDF_PART, PNG_PART]},
    ]
    assert result[0] is messages[0]
    assert messages == [{"role": "system", "content": PROMPT}]


def test_a_string_user_message_becomes_the_parts_then_one_text_part():
    messages = [{"role": "user", "content": "Read it."}]

    assert with_attachments(messages, [PDF]) == [
        {"role": "user", "content": [PDF_PART, {"type": "text", "text": "Read it."}]}
    ]
    assert messages == [{"role": "user", "content": "Read it."}]


def test_only_the_first_user_message_changes():
    messages = [
        {"role": "system", "content": "Be terse."},
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "reply"},
        {"role": "user", "content": "second"},
    ]

    result = with_attachments(messages, [PNG])

    assert result[1]["content"] == [PNG_PART, {"type": "text", "text": "first"}]
    assert [result[0], *result[2:]] == [messages[0], *messages[2:]]


def test_no_attachments_returns_the_messages_as_they_were():
    assert with_attachments(SYSTEM_ONLY, ()) == SYSTEM_ONLY


@pytest.mark.parametrize("method", METHODS)
def test_one_pdf_is_sent_in_a_user_message_after_the_system_prompt(method):
    adapter, requests = _adapter(_ok(method))

    asyncio.run(_call(adapter, method, [{"role": "system", "content": PROMPT}], [PDF]))

    messages = requests[0]["messages"]
    assert messages[0]["role"] == "system"
    assert _text(messages[0]["content"]).startswith(PROMPT)
    assert messages[1:] == [{"role": "user", "content": [PDF_PART]}]


@pytest.mark.parametrize("method", METHODS)
def test_a_pdf_then_an_image_keep_their_order(method):
    adapter, requests = _adapter(_ok(method))

    asyncio.run(
        _call(adapter, method, [{"role": "system", "content": PROMPT}], [PDF, PNG])
    )

    assert requests[0]["messages"][1:] == [
        {"role": "user", "content": [PDF_PART, PNG_PART]}
    ]


def test_asend_keeps_the_json_instruction_in_the_system_message_and_parses():
    adapter, requests = _adapter(_ok("asend"))

    response = asyncio.run(
        _call(adapter, "asend", [{"role": "system", "content": PROMPT}], [PDF])
    )

    system = requests[0]["messages"][0]
    assert response.content.model_dump() == {"product": "apple", "quantity": 5}
    assert system["role"] == "system"
    assert _text(system["content"]).startswith(PROMPT)
    assert "json_schema" in _text(system["content"])


@pytest.mark.parametrize("method", METHODS)
def test_an_unsupported_media_type_raises_before_any_request(method):
    adapter, requests = _adapter(_ok(method))
    text = Attachment(data=b"hi", media_type="text/plain")

    with pytest.raises(LLMAdapterError, match="text/plain"):
        asyncio.run(_call(adapter, method, SYSTEM_ONLY, [text]))

    assert requests == []


@pytest.mark.parametrize("method", ["chat", "stream"])
@pytest.mark.parametrize("attachments", [None, ()])
def test_a_call_without_attachments_sends_the_body_it_sent_before(method, attachments):
    adapter, requests = _adapter(_ok(method))

    asyncio.run(_call(adapter, method, SYSTEM_ONLY, attachments))

    assert requests[0]["messages"] == SYSTEM_ONLY


@pytest.mark.parametrize("attachments", [None, ()])
def test_asend_without_attachments_sends_only_the_system_message(attachments):
    adapter, requests = _adapter(_ok("asend"))

    asyncio.run(
        _call(adapter, "asend", [{"role": "system", "content": PROMPT}], attachments)
    )

    [system] = requests[0]["messages"]
    assert system["role"] == "system"
    assert _text(system["content"]).startswith(PROMPT)


def test_toolkit_asend_sends_the_file_part_and_returns_the_structured_answer():
    adapter, requests = _adapter(_ok("asend"))
    toolkit = PyAIToolkit(LLMConfig(model="gpt-test", api_key="k"))
    toolkit.llm_client = adapter

    response = asyncio.run(toolkit.asend(Purchase, PROMPT, attachments=[PDF]))

    assert response.response_model.model_dump() == {"product": "apple", "quantity": 5}
    assert requests[0]["messages"][1] == {"role": "user", "content": [PDF_PART]}


def _causes(exc: BaseException) -> list[BaseException]:
    chain = []
    current: BaseException | None = exc
    while current is not None and len(chain) < 10:
        chain.append(current)
        current = current.__cause__ or current.__context__
    return chain


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize(
    ("status", "provider_error"),
    [(400, openai.BadRequestError), (422, openai.UnprocessableEntityError)],
)
def test_a_refused_request_with_attachments_raises_a_clear_error(
    method, status, provider_error
):
    adapter, requests = _adapter(_error(status))

    with pytest.raises(LLMAdapterError) as raised:
        asyncio.run(_call(adapter, method, SYSTEM_ONLY, [PDF, PNG]))

    message = str(raised.value)
    assert message == (
        "the endpoint refused a request with attachments (application/pdf, "
        f"image/png) for model 'gpt-test': {status} this model cannot read files"
    )
    assert raised.value.__cause__ is not None
    assert any(isinstance(cause, provider_error) for cause in _causes(raised.value))
    assert len(requests) == 1


@pytest.mark.parametrize("method", METHODS)
def test_the_refusal_error_holds_no_file_bytes(method):
    adapter, _ = _adapter(_error(400))

    with pytest.raises(LLMAdapterError) as raised:
        asyncio.run(_call(adapter, method, SYSTEM_ONLY, [PDF]))

    message = str(raised.value)
    assert "base64" not in message
    assert _data_url("application/pdf", PDF_BYTES).split(",")[1][:40] not in message
    assert len(message) < 200


async def _sdk_call(adapter, method):
    """The provider call the adapter wraps, made directly: the unchanged path."""
    if method == "asend":
        return await adapter.client.chat.completions.create_with_completion(
            response_model=Purchase, model="gpt-test", messages=SYSTEM_ONLY
        )
    return await adapter.openai_client.chat.completions.create(
        model="gpt-test", messages=SYSTEM_ONLY, stream=method == "stream"
    )


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("attachments", [None, ()])
def test_a_refused_request_without_attachments_raises_what_it_raised_before(
    method, attachments
):
    adapter, _ = _adapter(_error(400))
    control, _ = _adapter(_error(400))

    with pytest.raises(Exception) as raised:
        asyncio.run(_call(adapter, method, SYSTEM_ONLY, attachments))
    with pytest.raises(Exception) as unchanged_path:
        asyncio.run(_sdk_call(control, method))

    assert not isinstance(raised.value, LLMAdapterError)
    assert type(raised.value) is type(unchanged_path.value)
    assert any(isinstance(c, openai.BadRequestError) for c in _causes(raised.value))


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize(
    ("status", "provider_error"),
    [(429, openai.RateLimitError), (500, openai.InternalServerError)],
)
def test_other_statuses_with_attachments_are_not_turned_into_the_refusal(
    method, status, provider_error
):
    adapter, _ = _adapter(_error(status))

    with pytest.raises(Exception) as raised:
        asyncio.run(_call(adapter, method, SYSTEM_ONLY, [PDF]))

    assert not isinstance(raised.value, LLMAdapterError)
    assert any(isinstance(cause, provider_error) for cause in _causes(raised.value))
