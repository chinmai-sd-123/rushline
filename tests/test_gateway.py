import pytest
from redis.asyncio import Redis

from rushline.agent.gateway import (
    BudgetExceeded,
    FakeProvider,
    Gateway,
    LLMReply,
    LLMUnavailable,
    cost_usd,
)
from rushline.config import Settings

MSGS = [{"role": "user", "content": "hi"}]


class Flaky:
    """Fails for some models, records which models were tried."""

    def __init__(self, failing: set[str]):
        self.failing, self.tried = failing, []

    async def chat(self, model, messages, tools, on_text=None):
        self.tried.append(model)
        if model in self.failing:
            if on_text:
                await on_text("half an ans")  # fails mid-answer
            raise TimeoutError(model)
        if on_text:
            await on_text("ok")
        return LLMReply("ok", model=model, tokens_in=1000, tokens_out=100)


@pytest.fixture
async def redis(anyio_backend):
    r = Redis.from_url(Settings().redis_url)
    await r.flushdb()
    yield r
    await r.aclose()


def gateway(provider, redis, budget=10_000, models=("gpt-5-mini", "gpt-4.1-mini")):
    return Gateway(provider, list(models), redis, budget, timeout_seconds=1)


@pytest.mark.anyio
async def test_falls_back_to_the_next_model_on_failure(redis):
    provider = Flaky({"gpt-5-mini"})

    reply = await gateway(provider, redis).chat(1, MSGS, [])

    assert provider.tried == ["gpt-5-mini", "gpt-4.1-mini"]
    assert reply.model == "gpt-4.1-mini"
    assert reply.cost_usd == pytest.approx(cost_usd("gpt-4.1-mini", 1000, 100))


@pytest.mark.anyio
async def test_all_models_failing_raises_unavailable(redis):
    with pytest.raises(LLMUnavailable):
        await gateway(Flaky({"gpt-5-mini", "gpt-4.1-mini"}), redis).chat(1, MSGS, [])


@pytest.mark.anyio
async def test_slow_model_times_out_and_falls_back(redis):
    import asyncio

    class Slow(Flaky):
        async def chat(self, model, messages, tools, on_text=None):
            if model == "gpt-5-mini":
                await asyncio.sleep(5)
            return await super().chat(model, messages, tools, on_text)

    reply = await gateway(Slow(set()), redis).chat(1, MSGS, [])

    assert reply.model == "gpt-4.1-mini"


@pytest.mark.anyio
async def test_daily_token_budget_is_enforced_per_user(redis):
    gw = gateway(Flaky(set()), redis, budget=2000)
    await gw.chat(1, MSGS, [])  # 1100 tokens
    await gw.chat(1, MSGS, [])  # 2200: over the budget now

    with pytest.raises(BudgetExceeded):
        await gw.chat(1, MSGS, [])
    assert (await gw.chat(2, MSGS, [])).content == "ok"  # other users are unaffected


@pytest.mark.anyio
async def test_budget_fails_open_without_redis():
    dead = Redis.from_url("redis://localhost:1/0", socket_connect_timeout=0.2)
    reply = await gateway(Flaky(set()), dead).chat(1, MSGS, [])
    await dead.aclose()

    assert reply.content == "ok"


def test_long_conversations_route_to_the_strongest_model_first():
    gw = gateway(FakeProvider([]), None)
    long = [{"role": "user", "content": "x" * 30_000}]

    assert gw.route(MSGS) == ["gpt-5-mini", "gpt-4.1-mini"]
    assert gw.route(long) == ["gpt-4.1-mini", "gpt-5-mini"]


def test_cost_uses_the_price_table():
    assert cost_usd("gpt-5-mini", 1_000_000, 1_000_000) == pytest.approx(2.25)
    assert cost_usd("unknown-model", 10, 10) == 0.0


class Sink:
    def __init__(self):
        self.events = []

    async def text(self, chunk):
        self.events.append(chunk)

    async def discard(self):
        self.events.append("<discard>")


@pytest.mark.anyio
async def test_streamed_text_from_a_failed_model_is_discarded(redis):
    sink = Sink()

    reply = await gateway(Flaky({"gpt-5-mini"}), redis).chat(1, MSGS, [], sink)

    assert reply.content == "ok"
    assert sink.events == ["half an ans", "<discard>", "ok"]  # the client drops the half


@pytest.mark.anyio
async def test_openai_stream_is_assembled_into_text_and_tool_calls(anyio_backend):
    """Tool calls arrive in fragments (id and name first, arguments in pieces), and
    usage only in the last chunk."""
    from types import SimpleNamespace as NS

    from rushline.agent.gateway import OpenAIProvider

    def chunk(content=None, calls=None, usage=None):
        choices = [] if usage else [NS(delta=NS(content=content, tool_calls=calls))]
        return NS(choices=choices, usage=usage)

    def frag(index, id=None, name=None, arguments=None):
        return NS(index=index, id=id, function=NS(name=name, arguments=arguments))

    chunks = [
        chunk("Let me "),
        chunk("check."),
        chunk(calls=[frag(0, "call_a", "seat_map", '{"show')]),
        chunk(calls=[frag(0, arguments='_id": 1}'), frag(1, "call_b", "my_bookings", "{}")]),
        chunk(usage=NS(prompt_tokens=120, completion_tokens=30)),
    ]

    class Stream:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def __aiter__(self):
            for c in chunks:
                yield c

    async def create(**kwargs):
        assert kwargs["stream"] is True
        return Stream()

    provider = OpenAIProvider("sk-test", 5)
    provider.client = NS(chat=NS(completions=NS(create=create)))
    streamed = []

    async def on_text(text):
        streamed.append(text)

    reply = await provider.chat("gpt-5-mini", MSGS, [], on_text)

    assert streamed == ["Let me ", "check."]
    assert reply.content == "Let me check."
    assert [(c.id, c.name, c.arguments) for c in reply.tool_calls] == [
        ("call_a", "seat_map", {"show_id": 1}),
        ("call_b", "my_bookings", {}),
    ]
    assert (reply.tokens_in, reply.tokens_out) == (120, 30)
