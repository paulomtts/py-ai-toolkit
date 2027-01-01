# Attachments

An attachment is a file sent with a prompt: a PDF for the model to read, or an image for it to look at. You pass it beside the template, not inside it; the template stays text.

## The Attachment Value

```python
from py_ai_toolkit import Attachment

pdf = Attachment(data=pdf_bytes, media_type="application/pdf", name="invoice.pdf")
```

| Field | Type | Meaning |
|---|---|---|
| `data` | `bytes` | The file's bytes. Must not be empty. |
| `media_type` | `str` | The file's IANA media type, lower-cased for you. Must not be blank. |
| `name` | `str \| None` | An optional label. Anthropic shows it as the document's `title`; the OpenAI-compatible provider sends it as the file's `filename`. |
| `cache` | `bool` | Offers the file to the provider's prompt cache (default `False`). See [Prompt Caching](caching.md). |

`Attachment` is frozen and says nothing about any provider: each adapter turns it into its provider's own content part.

## Supported Media Types

The same five on both providers:

- `application/pdf`
- `image/jpeg`
- `image/png`
- `image/gif`
- `image/webp`

Any other media type raises `LLMAdapterError`, naming the media type and the provider, before any request is sent. Plain text belongs in the template.

## The `attachments` Parameter

`chat()`, `stream()`, `asend()`, `stream_structured()` and `run_task()` take a keyword-only `attachments` parameter, a sequence of `Attachment`:

```python
attachments: Sequence[Attachment] | None = None
```

- It is never passed to the prompt formatter, so it is not a template variable.
- A value that is not a sequence of `Attachment` (a string, a list of bytes, a single `Attachment` not in a list) raises `TypeError` naming the parameter, before anything is rendered.
- The rendered messages do not change: the prompt is still one text message, and the files travel beside it.
- With no attachments (`None` or an empty list), every call is exactly what it was before.
- `asend()` sends them to whichever model it picked, the main one or an alternative.

### A PDF with `asend()`

```python
from pydantic import BaseModel

from py_ai_toolkit import Attachment, PyAIToolkit


class Invoice(BaseModel):
    number: str
    total: float


with open("invoice.pdf", "rb") as f:
    pdf_bytes = f.read()

response = await toolkit.asend(
    Invoice,
    template="Extract the invoice from the attached PDF.",
    attachments=[Attachment(data=pdf_bytes, media_type="application/pdf")],
)
print(response.content.total)
```

### An image with `chat()`

```python
response = await toolkit.chat(
    template="Describe what the chart in the image shows, in {{ language }}.",
    language="English",
    attachments=[Attachment(data=png_bytes, media_type="image/png")],
)
print(response.content)
```

Several attachments are sent in the order given.

## What Each Provider Sends

### Anthropic

| Media type | Content block |
|---|---|
| `application/pdf` | a `document` block with a base64 source, plus `title` when `name` is set |
| an image type | an `image` block with a base64 source |

The blocks go at the start of the first user turn, before the prompt's text, which is the order Anthropic recommends for a document. For `asend()`, the tool instruction stays in `system` as before.

### OpenAI-compatible endpoints

| Media type | Content part |
|---|---|
| `application/pdf` | a `file` part whose `file_data` is a base64 data URL, with `filename` set to `name` or `document.pdf` |
| an image type | an `image_url` part whose `url` is a base64 data URL |

The toolkit renders a prompt as one system message, so the parts go in one user message added after it; the system message is left as it was, and for `asend()` it keeps instructor's JSON instruction. When the messages already hold a user message, the parts go at the start of the first one.

## When an Endpoint Refuses the File

The OpenAI-compatible adapter talks to any compatible endpoint (OpenAI itself, Ollama, others), and nothing tells it beforehand whether a model can read PDFs or images. It sends the request, and when a call **that carried attachments** is answered with a 400 or a 422, it raises:

```
LLMAdapterError: the endpoint refused a request with attachments (application/pdf) for model 'my-model': 400 <the provider's message>
```

The error is chained from the provider's error (`raise ... from exc`), so the original `openai.BadRequestError` or `openai.UnprocessableEntityError` stays reachable through `__cause__`. It means the model or the endpoint cannot take that kind of file: pick a model that reads it, or send the content another way. A call without attachments raises what it always raised, and so does any other status (401, 429, 5xx).

## Size and Page Limits

The toolkit checks no size or page count. The provider's own limits apply, and the provider's error says when a file is over them.

## `run_task()` and Validation

```python
from py_ai_toolkit.core.domain.schemas import SingleShotValidationConfig

result = await toolkit.run_task(
    template="Extract the invoice from the attached PDF.",
    response_model=Invoice,
    kwargs={},
    config=SingleShotValidationConfig(
        issues=["Every amount is one printed in the PDF."]
    ),
    attachments=[Attachment(data=pdf_bytes, media_type="application/pdf")],
)
```

- The task call sends the attachments, and a retry after a failed validation sends them again.
- **Every validation call sends them too.** An issue is judged against the task's input and output, and the file is part of the input; a validator that cannot see it can only judge whether the output looks plausible.
- The file never becomes prompt text: the validator's rendered input leaves `attachments` out.
- `kwargs` cannot hold an `attachments` key: `run_task()` raises `TypeError`. Pass files through the parameter.

**What it costs.** The file is sent, and billed as input, once per task attempt and once per validation call. With `len(issues)` issues and `count` validators per issue, each attempt sends it `1 + len(issues) × count` times, and a retry is another attempt (`KAheadVotingValidationConfig` can add validation rounds within an attempt).

`BaseWorkflow.create_task_tree()`, `BaseWorkflow.build_task_node()` and `BaseWorkflow.task()` take the same `attachments` parameter, so a custom workflow passes files the same way. See [Running Tasks](running-tasks.md).

## Hooks

`BeforeLLMCallContext.attachments` holds the call's attachments as a tuple (empty when there are none), on `chat()`, `stream()`, `asend()` and so on every call a workflow makes. `ctx.messages` still holds only the rendered prompt, never file bytes, so a hook that estimates tokens from the messages does not count the files. See [Hooks](hooks.md#beforellmcallcontext).

```python
async def log_files(ctx: BeforeLLMCallContext) -> None:
    for attachment in ctx.attachments:
        print(attachment.media_type, len(attachment.data), "bytes")
```

## Custom LLM Ports

`LLMPort.chat()`, `stream()` and `asend()` take `attachments: Sequence[Attachment] | None = None` as their last parameter. The toolkit passes it only when a call carries at least one attachment, so a port written before 0.11.0, whose methods do not take the parameter, keeps working for every call without attachments.

## Upgrading: a Template Variable Named `attachments`

Since 0.11.0, `attachments` is a parameter of `chat()`, `stream()`, `asend()` and `BaseWorkflow.task()`, not a template variable. A template that used a variable named `attachments` now gets `TypeError` (unless the value happens to be a list of `Attachment`): rename the variable. A key named `attachments` inside `run_task()`'s `kwargs` raises `TypeError` the same way.
