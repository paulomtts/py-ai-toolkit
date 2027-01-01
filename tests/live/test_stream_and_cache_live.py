"""Live tests of structured streaming and prompt caching.

Each provider is skipped unless its LIVE_*_API_KEY is set. Costs a few US cents.
Asserts shapes and token counts only, never wording.
"""

import asyncio
import os
import uuid

import pytest
from pydantic import BaseModel

from py_ai_toolkit import LLMConfig, PyAIToolkit

PROVIDERS = {
    "anthropic": ("LIVE_ANTHROPIC_API_KEY", "claude-sonnet-5-5", None),
    "openai": ("LIVE_OPENAI_API_KEY", "gpt-5.2", "https://api.openai.com/v1"),
}


class Story(BaseModel):
    title: str
    body: str
    words: int


class Answer(BaseModel):
    answer: str


@pytest.fixture(params=PROVIDERS)
def toolkit(request):
    key_name, model, base_url = PROVIDERS[request.param]
    key = os.getenv(key_name)
    if not key:
        pytest.skip(f"{key_name} not set")
    if request.param == "anthropic":
        pytest.importorskip("anthropic")
    return PyAIToolkit(
        main_model_config=LLMConfig(
            model=model,
            api_key=key,
            base_url=base_url or "https://api.anthropic.com",
            provider=request.param,
            reasoning_effort="low",
            max_tokens=2000,
        )
    )


def _long_text() -> str:
    """Fixed rules of about 3,000 tokens that no earlier run has cached."""
    rules = "\n".join(
        f"Rule {n}: a parcel of class {n} leaves the depot before {n % 24}:00 and is "
        f"signed for by shift {n % 7}."
        for n in range(1, 111)
    )
    return f"Rulebook {uuid.uuid4().hex}\n{rules}"


def test_a_structured_answer_streams_and_ends_validated(toolkit):
    async def run():
        return [
            response
            async for response in toolkit.stream_structured(
                Story,
                "Write a story of about 120 words about {{ topic }}.",
                topic="tides",
            )
        ]

    *partials, last = asyncio.run(run())
    bodies = [r.partial["body"] for r in partials if r.partial.get("body")]
    assert len(bodies) > 5
    assert len(bodies[0]) < len(last.content.body) / 2
    assert isinstance(last.content, Story)
    assert last.completion.usage.completion_tokens > 0


@pytest.mark.parametrize("streamed", [False, True], ids=["asend", "stream_structured"])
def test_the_second_call_reads_the_prefix_from_the_cache(toolkit, streamed):
    prefix = _long_text()

    async def ask(number):
        call = {"template": "When does a parcel of class {{ n }} leave?", "n": number}
        if not streamed:
            return await toolkit.asend(Answer, cached_prefix=prefix, **call)
        async for response in toolkit.stream_structured(
            Answer, cached_prefix=prefix, **call
        ):
            last = response
        return last

    async def run():
        cached = []
        for number in (3, 5, 9):  # OpenAI may need a moment before it reuses a start
            usage = (await ask(number)).completion.usage
            cached.append(usage.prompt_tokens_details.cached_tokens)
            await asyncio.sleep(2)
        return cached

    first, *later = asyncio.run(run())
    assert first == 0
    assert max(later) > 1000
