"""The grounding check: a final answer that used no tool, or cites something never
retrieved, goes back to the model once (found by live evals with a real model)."""

import json

import pytest
from agent_helpers import call, last_outbox_job, result_of, run_status, start_run, tool_calls_so_far
from langgraph.checkpoint.memory import InMemorySaver

from rushline.agent import worker
from rushline.agent.gateway import FakeProvider, Gateway, LLMReply
from rushline.agent.graph import grounding_problem

SEARCH_RESULT = {
    "role": "tool",
    "tool_call_id": "c1",
    "content": json.dumps(
        {"status": 200, "body": {"excerpts": [{"citation": "Entry and security § Bags"}]}}
    ),
}


def turn(*messages, asked="Can I bring a backpack?"):
    return [{"role": "user", "content": asked}, *messages]


@pytest.mark.parametrize(
    ("messages", "problem"),
    [
        (turn({"role": "assistant", "content": "No backpacks."}), "without searching"),
        (
            turn(SEARCH_RESULT, {"role": "assistant", "content": "No [Entry and security § Bags]"}),
            None,
        ),
        (
            turn(SEARCH_RESULT, {"role": "assistant", "content": "Yes [Refunds § Anytime]"}),
            "cites ['Refunds § Anytime']",
        ),
        (  # a booking: tools used, nothing cited: fine
            turn(
                {"role": "tool", "tool_call_id": "c2", "content": '{"status": 201, "body": {}}'},
                {"role": "assistant", "content": "Booked."},
            ),
            None,
        ),
    ],
)
def test_grounding_problem(messages, problem):
    found = grounding_problem(messages)
    assert (found is None) if problem is None else (problem in found)


async def run_with(env, model):
    settings, redis, client = env
    provider = FakeProvider(model)
    gateway = Gateway(provider, ["fake"], redis, 1_000_000, 5)
    run_id, _ = await start_run(client, settings, "Can I bring my backpack?")
    await worker.handle(await last_outbox_job(), settings, gateway, redis, InMemorySaver())
    entries = await redis.xrange(worker.run_events_key(run_id))
    events = [(f[b"type"].decode(), json.loads(f[b"data"])) for _, f in entries]
    return await run_status(client, settings, run_id), provider, events


def from_memory_then_grounded(messages):
    if messages[-1]["role"] == "user":
        return LLMReply("Backpacks are probably fine.")  # the live failure: no search
    if "search_policies" not in tool_calls_so_far(messages):
        return call(messages, "search_policies", question="backpack", venue_id=1)
    best = result_of(messages, "search_policies")["excerpts"][0]
    return LLMReply(f"{best['text']} [{best['citation']}]")


@pytest.mark.anyio
async def test_answer_from_memory_is_sent_back_and_grounded(env, policies):
    run, provider, events = await run_with(env, from_memory_then_grounded)

    assert run["output"].endswith("[Entry and security § Bags]")
    assert len(provider.calls) == 3  # draft, search, grounded answer
    assert ("check", {"note": "answer sent back for grounding"}) in events
    shown = [d["content"] for t, d in events if t == "message"]
    assert "Backpacks are probably fine." not in shown  # the draft never reaches the user


def invents_a_citation(messages):
    done = tool_calls_so_far(messages)
    if not done:
        return call(messages, "search_policies", question="refunds", venue_id=1)
    if messages[-1]["role"] == "tool":
        return LLMReply("Refunds any time [Ticketing and refunds § Instant refunds]")
    real = result_of(messages, "search_policies")["excerpts"][0]["citation"]
    return LLMReply(f"Refunds need support [{real}]")


@pytest.mark.anyio
async def test_invented_citation_is_sent_back(env, policies):
    run, provider, _ = await run_with(env, invents_a_citation)

    assert "Instant refunds" not in run["output"]
    assert len(provider.calls) == 3


@pytest.mark.anyio
async def test_the_check_sends_an_answer_back_only_once(env, policies):
    run, provider, _ = await run_with(env, lambda messages: LLMReply("Hello!"))

    assert run["status"] == "completed" and run["output"] == "Hello!"
    assert len(provider.calls) == 2  # one retry, then the answer stands


def test_earlier_tool_results_are_shortened_for_the_model():
    from rushline.agent.graph import OLD_TOOL_RESULT_CHARS, for_model

    big = json.dumps({"status": 200, "body": {"seats": ["A1"] * 400}})
    messages = [
        {"role": "user", "content": "seats?"},
        {"role": "tool", "tool_call_id": "a", "content": big},  # an earlier turn
        {"role": "assistant", "content": "Here they are."},
        {"role": "user", "content": "book A1"},
        {"role": "tool", "tool_call_id": "b", "content": big},  # this turn
    ]

    sent = for_model(messages)

    assert len(sent[1]["content"]) < OLD_TOOL_RESULT_CHARS + 40
    assert sent[4]["content"] == big  # the current request is never cut
    assert messages[1]["content"] == big  # stored state is untouched


def test_show_times_are_given_in_indian_time():
    from rushline.agent.tools import _local_time

    assert _local_time("2026-12-01T14:30:00Z") == "Tue 1 Dec, 8:00 pm IST"


@pytest.mark.anyio
async def test_answers_stream_as_deltas_and_a_sent_back_draft_is_dropped(env, policies):
    run, _, events = await run_with(env, from_memory_then_grounded)
    types = [t for t, _ in events]

    # The draft streamed, then the check told the client to drop it (`check` comes after).
    first_check = types.index("check")
    draft = "".join(d["text"] for t, d in events[:first_check] if t == "delta")
    assert draft == "Backpacks are probably fine."
    # The answer that stands streamed in full before run.completed repeats it.
    last = "".join(d["text"] for t, d in events[first_check:] if t == "delta")
    assert last == run["output"]
    assert types.index("delta", first_check) < types.index("run.completed")


@pytest.mark.parametrize("asked", ["hi", "who is our pm", "can u run?", "book 2 seats in row A"])
def test_small_talk_and_booking_steps_are_not_sent_back(asked):
    """Found in a manual chat: "hi" was checked, cost a second model call, and flickered."""
    answer = {"role": "assistant", "content": "Hello! How can I help?"}

    assert grounding_problem(turn(answer, asked=asked)) is None


def test_a_check_note_does_not_outlive_its_turn():
    """Found in a manual chat: an old note said "give the same answer again", and the
    model repeated its greeting to every later message."""
    from rushline.agent.graph import for_model

    old_note = "You answered without using any tool. ... give the same answer again."
    messages = [
        {"role": "user", "content": "hi"},
        {"role": "assistant", "content": "Hi, welcome back."},
        {"role": "system", "content": old_note},
        {"role": "assistant", "content": "Hi, welcome back."},
        {"role": "user", "content": "who is the prime minister?"},
    ]

    sent = for_model(messages)

    assert old_note not in [m["content"] for m in sent]
    assert sent[-1]["content"] == "who is the prime minister?"
