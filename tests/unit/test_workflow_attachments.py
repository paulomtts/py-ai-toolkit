import asyncio
import base64

import pytest
from openai.types.chat import ChatCompletion, ChatCompletionMessage
from openai.types.chat.chat_completion import Choice
from pydantic import BaseModel

from py_ai_toolkit import Attachment
from py_ai_toolkit.core.base import BaseWorkflow
from py_ai_toolkit.core.domain.errors import WorkflowError
from py_ai_toolkit.core.domain.models import BaseIssue
from py_ai_toolkit.core.domain.schemas import (
    CompletionResponse,
    LLMConfig,
    SingleShotValidationConfig,
    ThresholdVotingValidationConfig,
)
from py_ai_toolkit.core.ports import LLMPort
from py_ai_toolkit.core.toolkit import PyAIToolkit

PDF_BYTES = b"%PDF-1.7 a-very-recognisable-file-body"
PDF = Attachment(data=PDF_BYTES, media_type="application/pdf")
PNG = Attachment(data=b"\x89PNG fake", media_type="image/png")
TEMPLATE = "Extract the purchase from the attached file. Customer: {{ customer }}"


class Purchase(BaseModel):
    product: str
    quantity: int


def _completion() -> ChatCompletion:
    return ChatCompletion(
        id="c1",
        object="chat.completion",
        created=0,
        model="stub",
        choices=[
            Choice(
                index=0,
                finish_reason="stop",
                message=ChatCompletionMessage(role="assistant", content="{}"),
            )
        ],
    )


class RecordingPort(LLMPort):
    """Answers a fixed purchase, and each issue from `verdicts` (default: valid)."""

    def __init__(self, verdicts=()):
        self._model = "stub"
        self._embedding_model = ""
        self.verdicts = list(verdicts)
        self.calls: list[dict] = []

    async def embed(self, text):
        raise NotImplementedError

    async def embed_batch(self, texts):
        raise NotImplementedError

    async def chat(self, messages, **kwargs):
        raise NotImplementedError

    async def stream(self, messages, **kwargs):
        raise NotImplementedError
        yield

    async def asend(self, messages, response_model, **kwargs):
        is_issue = issubclass(response_model, BaseIssue)
        self.calls.append(
            {"issue": is_issue, "messages": messages, "kwargs": dict(kwargs)}
        )
        if is_issue:
            is_valid = self.verdicts.pop(0) if self.verdicts else True
            content = response_model(is_valid=is_valid, reasoning="checked")
        else:
            content = Purchase(product="apple", quantity=5)
        return CompletionResponse(completion=_completion(), content=content)

    def task_calls(self):
        return [call for call in self.calls if not call["issue"]]

    def issue_calls(self):
        return [call for call in self.calls if call["issue"]]


@pytest.fixture(autouse=True)
def _no_classifier(monkeypatch):
    monkeypatch.delenv("CLASSIFIER_API_KEY", raising=False)


def _toolkit(port):
    toolkit = PyAIToolkit(LLMConfig(model="m", api_key="k"))
    toolkit.llm_client = port
    return toolkit


def _run_task(toolkit, **kwargs):
    return asyncio.run(
        toolkit.run_task(
            template=TEMPLATE,
            response_model=Purchase,
            kwargs={"customer": "Ann"},
            **kwargs,
        )
    )


def test_run_task_without_validation_sends_the_attachments_with_the_task():
    port = RecordingPort()

    result = _run_task(_toolkit(port), attachments=[PDF, PNG])

    assert result == Purchase(product="apple", quantity=5)
    [call] = port.calls
    assert call["kwargs"] == {"attachments": (PDF, PNG)}


def test_the_task_call_and_every_issue_call_receive_the_attachments():
    port = RecordingPort()
    config = ThresholdVotingValidationConfig(issues=["Amounts are printed."], count=3)

    _run_task(_toolkit(port), config=config, attachments=[PDF])

    assert len(port.task_calls()) == 1
    assert len(port.issue_calls()) == 3
    assert all(call["kwargs"] == {"attachments": (PDF,)} for call in port.calls)


def test_the_issue_prompt_holds_no_attachments_text_and_no_file_bytes():
    port = RecordingPort()
    config = SingleShotValidationConfig(issues=["Amounts are printed."])

    _run_task(_toolkit(port), config=config, attachments=[PDF])

    [issue_call] = port.issue_calls()
    prompt = issue_call["messages"][0]["content"]
    assert "Ann" in prompt
    assert "'attachments'" not in prompt
    assert "a-very-recognisable-file-body" not in prompt
    assert base64.b64encode(PDF_BYTES).decode()[:20] not in prompt


def test_a_retry_after_a_failed_validation_sends_the_attachments_again():
    port = RecordingPort(verdicts=[False, True])
    config = SingleShotValidationConfig(issues=["Amounts are printed."])

    _run_task(_toolkit(port), config=config, attachments=[PDF])

    assert [call["issue"] for call in port.calls] == [False, True, False, True]
    assert all(call["kwargs"] == {"attachments": (PDF,)} for call in port.calls)


@pytest.mark.parametrize("attachments", [None, []])
def test_run_task_without_attachments_calls_exactly_as_before(attachments):
    port = RecordingPort()
    config = SingleShotValidationConfig(issues=["Amounts are printed."])

    _run_task(_toolkit(port), config=config, attachments=attachments)

    assert [call["kwargs"] for call in port.calls] == [{}, {}]
    assert port.calls[0]["messages"] == [
        {
            "role": "system",
            "content": "Extract the purchase from the attached file. Customer: Ann",
        }
    ]


def test_an_attachments_key_inside_kwargs_raises_type_error():
    port = RecordingPort()

    with pytest.raises(TypeError, match="attachments"):
        asyncio.run(
            _toolkit(port).run_task(
                template=TEMPLATE,
                response_model=Purchase,
                kwargs={"customer": "Ann", "attachments": [PDF]},
            )
        )

    assert port.calls == []


def test_run_task_refuses_a_value_that_is_not_a_sequence_of_attachments():
    port = RecordingPort()

    with pytest.raises(TypeError, match="attachments"):
        _run_task(_toolkit(port), attachments=PDF)

    assert port.calls == []


def test_build_task_node_passes_the_attachments_down():
    port = RecordingPort()
    workflow = BaseWorkflow(ai_toolkit=_toolkit(port), error_class=WorkflowError)

    async def run():
        await workflow.build_task_node(
            uuid="n",
            template=TEMPLATE,
            response_model=Purchase,
            kwargs={"customer": "Ann"},
            attachments=[PDF],
        )
        await workflow.executor.run()

    asyncio.run(run())

    assert port.calls[0]["kwargs"] == {"attachments": (PDF,)}
