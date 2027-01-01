# Prompt Caching

When many calls start with the same long text, a provider can keep what it already read and charge less for it, and answer sooner. The toolkit has one place for that text, the same on both providers.

## `cached_prefix`

```python
response = await toolkit.asend(
    Answer,
    template="Question: {{ question }}",
    question=question,
    cached_prefix=house_rules,  # the same long text in every call
)
print(response.completion.usage.prompt_tokens_details.cached_tokens)
```

`chat()`, `stream()`, `asend()`, `stream_structured()` and `run_task()` take it, keyword-only, and so do `BaseWorkflow.task()`, `create_task_tree()` and `build_task_node()`.

- It is sent before everything else in the prompt, exactly as written. It is not a template: `{{ }}` in it stays as it is. Put what changes between calls in the template.
- `None` or a blank text sends the request it always sent. Anything but a `str` raises `TypeError`.
- In `run_task()`, the task, each retry and every validation call send it.
- Hooks find it in `BeforeLLMCallContext.cached_prefix`; `ctx.messages` holds only the rendered prompt.

## Attachments

`Attachment(..., cache=True)` offers a file to the cache, together with everything sent before it: the cached prefix and the files listed earlier. For a fixed group of files, mark only the last one.

```python
manual = Attachment(data=pdf_bytes, media_type="application/pdf", cache=True)
```

## What Each Provider Does

| | Anthropic | OpenAI-compatible |
|---|---|---|
| `cached_prefix` | the first `system` block, ending in `cache_control: {"type": "ephemeral"}` | the start of the first system message |
| `Attachment.cache` | `cache_control` on the file's block | ignored: the files come after the rendered prompt, so they are only reused when that is the same too |
| Needs a mark | yes, nothing is cached without one | no, OpenAI caches a repeated start by itself |
| Limit | 4 marks in a request; more raises `LLMAdapterError` | none |

Other OpenAI-compatible endpoints (Ollama and others) decide for themselves whether they cache.

## When a Call Misses the Cache

- **The text is too short.** Providers set a minimum, between 512 and 4,096 tokens depending on the model. Below it the call works and nothing is cached.
- **The text changed.** One different character is a different prefix. Keep dates, names and ids out of it.
- **The response model changed.** Anthropic reads the response model, sent as a tool, before the prefix, so calls with different response models do not share a cache, and neither do `chat()` and `asend()`. `asend()` and `stream_structured()` with the same model do share one. `run_task()`'s validation calls have a model of their own per issue, so they share a cache with each other's repeats, not with the task.
- **Too much time passed.** Anthropic keeps a prefix for about five minutes after its last use.

Writing to Anthropic's cache costs a little more than plain input, so mark only what is sent again soon. `usage.prompt_tokens` counts all input, cached or not.

## Custom LLM Ports

`LLMPort.chat()`, `stream()` and `asend()` take `cached_prefix: str | None = None` as their last parameter. The toolkit passes it only when a call has one, so an older port keeps working for every other call.

## Upgrading: a Template Variable Named `cached_prefix`

`cached_prefix` is a parameter now, never a template variable. A template that used a variable of that name has to rename it: its text would now be sent before the prompt, and `{{ cached_prefix }}` would render empty. A `cached_prefix` key inside `run_task()`'s `kwargs` raises `TypeError`.
