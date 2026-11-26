"""Tracing: one trace from the agent, through the API, down to Postgres."""

import json
import logging

import httpx2
import pytest
from agent_helpers import booking_model, last_outbox_job, start_run
from langgraph.checkpoint.memory import InMemorySaver
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from rushline.agent import worker
from rushline.agent.gateway import FakeProvider, Gateway
from rushline.main import app
from rushline.observability import JsonFormatter
from rushline.telemetry import tracer

SPANS = InMemorySpanExporter()
if isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider):  # set once per process
    _provider = TracerProvider()
    _provider.add_span_processor(SimpleSpanProcessor(SPANS))
    trace.set_tracer_provider(_provider)


@pytest.fixture(autouse=True)
def clear_spans():
    SPANS.clear()


@pytest.mark.anyio
async def test_request_and_its_sql_share_one_trace(db, anyio_backend, monkeypatch):
    monkeypatch.setenv("RUSHLINE_OTEL_ENABLED", "true")
    async with app.router.lifespan_context(app):
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:
            assert (await client.get("/shows")).status_code == 200

    spans = SPANS.get_finished_spans()
    server = next(s for s in spans if s.kind == trace.SpanKind.SERVER)
    sql = [s for s in spans if s.attributes.get("db.system") == "postgresql"]
    assert server.name == "GET /shows"
    assert sql and {s.context.trace_id for s in sql} == {server.context.trace_id}


@pytest.mark.anyio
async def test_agent_run_and_its_api_calls_are_one_trace(env):
    settings, redis, client = env
    gateway = Gateway(FakeProvider(booking_model), ["fake"], redis, 100_000, 5)
    await start_run(client, settings)
    SPANS.clear()

    await worker.handle(await last_outbox_job(), settings, gateway, redis, InMemorySaver())

    spans = SPANS.get_finished_spans()
    [run] = [s for s in spans if s.name == "agent run"]
    names = {s.name for s in spans if s.context.trace_id == run.context.trace_id}
    assert {"llm chat", "tool seat_map", "tool hold_seats", "POST /holds"} <= names


@pytest.mark.anyio
async def test_api_calls_carry_the_trace_in_a_traceparent_header(anyio_backend):
    """Across a real network the API joins the trace only through this header."""
    from rushline.agent.tools import ApiClient

    seen = {}

    def capture(request):
        seen.update(request.headers)
        return httpx2.Response(200, json={})

    api = ApiClient("http://api", "token", "run1", transport=httpx2.MockTransport(capture))
    with tracer.start_as_current_span("agent run") as span:
        await api.call("GET", "/shows")
    await api.aclose()

    trace_id = format(span.get_span_context().trace_id, "032x")
    assert seen["traceparent"].split("-")[1] == trace_id


def test_log_lines_carry_the_trace_id():
    with tracer.start_as_current_span("work") as span:
        record = logging.getLogRecordFactory()("x", logging.INFO, __file__, 1, "hello", (), None)
    line = json.loads(JsonFormatter().format(record))

    assert line["trace_id"] == format(span.get_span_context().trace_id, "032x")
