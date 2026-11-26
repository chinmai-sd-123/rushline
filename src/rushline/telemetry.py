"""OpenTelemetry tracing: one trace from the agent, through the API, down to Postgres.

Off by default. With RUSHLINE_OTEL_ENABLED=true, spans go to the OTLP endpoint named in the
standard OTEL_EXPORTER_OTLP_ENDPOINT variable (an OTel Collector, or AWS X-Ray via ADOT).
The agent passes its trace context to the API in the W3C traceparent header, so a run's
LLM calls, tool calls, API requests and SQL all land in one trace.
"""

from opentelemetry import propagate, trace
from opentelemetry.instrumentation.redis import RedisInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from sqlalchemy.ext.asyncio import AsyncEngine

tracer = trace.get_tracer("rushline")


def configure(settings, engine: AsyncEngine | None = None) -> None:
    """Set up exporting and instrument Redis and the engine. No-op unless enabled."""
    if not settings.otel_enabled:
        return
    if isinstance(trace.get_tracer_provider(), trace.ProxyTracerProvider):  # not set up yet
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        provider = TracerProvider(resource=Resource.create({"service.name": settings.service_name}))
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
        trace.set_tracer_provider(provider)
    if not RedisInstrumentor().is_instrumented_by_opentelemetry:
        RedisInstrumentor().instrument()
    if engine is not None:
        SQLAlchemyInstrumentor().instrument(engine=engine.sync_engine)


def trace_headers() -> dict[str, str]:
    """The current trace context as headers, for calls to another service."""
    carrier: dict[str, str] = {}
    propagate.inject(carrier)
    return carrier


def current_trace_id() -> str | None:
    context = trace.get_current_span().get_span_context()
    return format(context.trace_id, "032x") if context.is_valid else None
