import asyncio

import pytest
from openai.types.chat import ChatCompletion, ChatCompletionMessage
from openai.types.chat.chat_completion import Choice
from pydantic import BaseModel, ValidationError

from py_ai_toolkit import Attachment
from py_ai_toolkit.core.domain.schemas import CompletionResponse, LLMConfig
from py_ai_toolkit.core.hooks import Hooks
from py_ai_toolkit.core.ports import LLMPort
from py_ai_toolkit.core.toolkit import PyAIToolkit

PDF = Attachment(data=b"%PDF-1.7 fake", media_type="application/pdf", name="a.pdf")
PNG = Attachment(data=b"\x89PNG fake", media_type="image/png")


class Purchase(BaseModel):
    product: str


def _completion(text: str) -> ChatCompletion:
    return ChatCompletion(
        id="c1",
        object="chat.completion",
        created=0,
        model="stub",
        choices=[
            Choice(
                index=0,
                finish_reason="stop",
                message=ChatCompletionMessage(role="assistant", content=text),
            )
        ],
    )


class RecordingPort(LLMPort):
    """A port that records each call and answers without a network."""

    def __init__(self):
        self._model = "stub"
        self._embedding_model = ""
        self.calls: list[tuple[str, dict]] = []

    async def embed(self, text):
        raise NotImplementedError

    async def embed_batch(self, texts):
        raise NotImplementedError

    async def chat(self, messages, **kwargs):
        self.calls.append(("chat", {"messages": messages, **kwargs}))
        return CompletionResponse(completion=_completion("ok"), content="ok")

    async def stream(self, messages, **kwargs):
        self.calls.append(("stream", {"messages": messages, **kwargs}))
        yield CompletionResponse(completion=_completion("ok"), content="ok")

    async def asend(self, messages, response_model, **kwargs):
        self.calls.append(("asend", {"messages": messages, **kwargs}))
        return CompletionResponse(
            completion=_completion("{}"), content=response_model(product="apple")
        )


class PortWithoutAttachments(LLMPort):
    """A port written against 0.10: its methods take no `attachments`."""

    def __init__(self):
        self._model = "old"
        self._embedding_model = ""

    async def embed(self, text):
        raise NotImplementedError

    async def embed_batch(self, texts):
        raise NotImplementedError

    async def chat(self, messages):
        return CompletionResponse(completion=_completion("ok"), content="ok")

    async def stream(self, messages):
        yield CompletionResponse(completion=_completion("ok"), content="ok")

    async def asend(self, messages, response_model):
        return CompletionResponse(
            completion=_completion("{}"), content=response_model(product="apple")
        )


class RecordingFormatter:
    def __init__(self):
        self.inputs: list[dict] = []

    def render(self, path=None, prompt=None, input=None):
        self.inputs.append(dict(input or {}))
        return prompt


@pytest.fixture(autouse=True)
def _no_classifier(monkeypatch):
    monkeypatch.delenv("CLASSIFIER_API_KEY", raising=False)


def _toolkit(port=None):
    toolkit = PyAIToolkit(LLMConfig(model="m", api_key="k"))
    toolkit.llm_client = port or RecordingPort()
    toolkit.prompt_formatter = RecordingFormatter()
    return toolkit


async def _call(toolkit, method, **kwargs):
    if method == "chat":
        return await toolkit.chat("Read it.", **kwargs)
    if method == "stream":
        return [chunk async for chunk in toolkit.stream("Read it.", **kwargs)]
    return await toolkit.asend(Purchase, "Read it.", **kwargs)


METHODS = ["chat", "stream", "asend"]


@pytest.mark.parametrize("method", METHODS)
def test_attachments_reach_the_port_in_order(method):
    toolkit = _toolkit()

    asyncio.run(_call(toolkit, method, attachments=[PDF, PNG]))

    [(called, kwargs)] = toolkit.llm_client.calls
    assert called == method
    assert kwargs["attachments"] == (PDF, PNG)


@pytest.mark.parametrize("method", METHODS)
def test_attachments_never_reach_the_formatter(method):
    toolkit = _toolkit()

    asyncio.run(_call(toolkit, method, attachments=[PDF], customer="Ann"))

    assert toolkit.prompt_formatter.inputs == [{"customer": "Ann"}]


@pytest.mark.parametrize("method", METHODS)
def test_without_attachments_the_port_is_called_without_the_keyword(method):
    toolkit = _toolkit()

    asyncio.run(_call(toolkit, method))
    asyncio.run(_call(toolkit, method, attachments=[]))

    assert [kwargs for _, kwargs in toolkit.llm_client.calls] == [
        {"messages": [{"role": "system", "content": "Read it."}]},
        {"messages": [{"role": "system", "content": "Read it."}]},
    ]


@pytest.mark.parametrize("method", METHODS)
def test_a_port_written_before_attachments_still_answers(method):
    toolkit = _toolkit(PortWithoutAttachments())

    result = asyncio.run(_call(toolkit, method))

    assert result


@pytest.mark.parametrize("method", METHODS)
@pytest.mark.parametrize("value", ["a.pdf", [b"%PDF"], PDF])
def test_a_value_that_is_not_a_sequence_of_attachments_raises_type_error(method, value):
    toolkit = _toolkit()

    with pytest.raises(TypeError, match="attachments"):
        asyncio.run(_call(toolkit, method, attachments=value))

    assert toolkit.llm_client.calls == []
    assert toolkit.prompt_formatter.inputs == []


@pytest.mark.parametrize("method", METHODS)
def test_before_llm_call_hook_sees_the_attachments_and_text_only_messages(method):
    toolkit = _toolkit()
    seen = []

    async def before(ctx):
        seen.append(ctx)

    asyncio.run(
        _call(
            toolkit,
            method,
            attachments=[PDF, PNG],
            hooks=Hooks(before_llm_call=before),
        )
    )

    [ctx] = seen
    assert ctx.attachments == (PDF, PNG)
    assert ctx.messages == [{"role": "system", "content": "Read it."}]


def test_before_llm_call_context_defaults_to_no_attachments():
    toolkit = _toolkit()
    seen = []

    async def before(ctx):
        seen.append(ctx)

    asyncio.run(toolkit.chat("Hi", hooks=Hooks(before_llm_call=before)))

    assert seen[0].attachments == ()


def test_asend_hands_the_attachments_to_the_alternative_client_it_picked():
    toolkit = _toolkit()
    alternative = RecordingPort()
    toolkit.alternative_llm_clients = [alternative]

    asyncio.run(toolkit.asend(Purchase, "Read it.", attachments=[PDF]))

    assert toolkit.llm_client.calls == []
    assert alternative.calls[0][1]["attachments"] == (PDF,)


def test_attachment_is_frozen():
    with pytest.raises(ValidationError):
        PDF.media_type = "image/png"


def test_attachment_lower_cases_the_media_type():
    attachment = Attachment(data=b"x", media_type=" Application/PDF ")

    assert attachment.media_type == "application/pdf"
    assert attachment.name is None


@pytest.mark.parametrize("media_type", ["", "   "])
def test_attachment_refuses_a_blank_media_type(media_type):
    with pytest.raises(ValidationError, match="media_type"):
        Attachment(data=b"x", media_type=media_type)


def test_attachment_refuses_empty_data():
    with pytest.raises(ValidationError, match="data"):
        Attachment(data=b"", media_type="application/pdf")
