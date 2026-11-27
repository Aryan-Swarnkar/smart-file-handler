"""OpenTelemetry wiring (Phase 11).

Design notes:

- Everything is OPT-IN (`OTEL_ENABLED=0` is the default, including tests and
  the normal dev stack). With no provider installed, OpenTelemetry's global
  tracer is a no-op: instrumentors stay uninstalled, `inject()` writes nothing,
  and no `traceparent` ever reaches an outbox payload. That keeps the hot path
  identical unless an operator asks for traces.
- The OTLP/HTTP exporter is used instead of gRPC: one pure-Python wheel, no
  native extension in the image, and Jaeger's all-in-one accepts OTLP/HTTP on
  4318.
- One trace spans API -> outbox -> relay -> worker because the W3C
  `traceparent` header is stored IN the outbox payload (the same row that
  carries the work) and extracted by the relay before it publishes. No
  in-memory context survives a process boundary, so the row is the carrier.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.celery import CeleryInstrumentor
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.propagate import extract, inject
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.sampling import TraceIdRatioBased

from app.core.config import Settings
from app.core.logging import get_logger

logger = get_logger(__name__)


_configured = False
_celery_instrumented = False
_sqlalchemy_instrumented = False


def configure_tracing(settings: Settings, service_name: str) -> TracerProvider | None:
    """Install the global tracer provider once. Returns None when disabled.

    Idempotent: tests create several apps and the worker imports this module
    from several processes; calling twice must not stack exporters.
    """
    global _configured
    if not settings.OTEL_ENABLED:
        return None
    if _configured:
        return trace.get_tracer_provider()  # type: ignore[return-value]
    if not settings.OTEL_EXPORTER_OTLP_ENDPOINT:
        logger.warning("otel_enabled_without_endpoint")
        return None

    endpoint = settings.OTEL_EXPORTER_OTLP_ENDPOINT.rstrip("/")
    if not endpoint.endswith("/v1/traces"):
        endpoint = f"{endpoint}/v1/traces"

    provider = TracerProvider(
        resource=Resource.create(
            {
                "service.name": service_name,
                "deployment.environment": settings.ENV,
            }
        ),
        sampler=TraceIdRatioBased(settings.OTEL_SAMPLE_RATIO),
    )
    provider.add_span_processor(
        BatchSpanProcessor(
            OTLPSpanExporter(endpoint=endpoint, timeout=settings.OTEL_EXPORT_TIMEOUT)
        )
    )
    trace.set_tracer_provider(provider)
    _configured = True
    logger.info(
        "tracing_configured",
        service=service_name,
        endpoint=endpoint,
        sample_ratio=settings.OTEL_SAMPLE_RATIO,
    )
    return provider


def instrument_fastapi(app: Any, provider: TracerProvider | None) -> None:
    if provider is None:
        return
    # Without this, Starlette's ServerErrorMiddleware is wrapped in a span that
    # swallows the exception, so the 500 span never records the error.
    FastAPIInstrumentor.instrument_app(
        app,
        tracer_provider=provider,
        excluded_urls="/metrics",
        exclude_spans=["receive", "send"],
    )


def instrument_sqlalchemy(engine: Any, provider: TracerProvider | None) -> None:
    """Instrument the API engine once; worker/relay engines are per-task and
    would otherwise mint one instrumented engine per invocation."""
    global _sqlalchemy_instrumented
    if provider is None or _sqlalchemy_instrumented:
        return
    SQLAlchemyInstrumentor().instrument(
        engine=engine.sync_engine, tracer_provider=provider
    )
    _sqlalchemy_instrumented = True


def instrument_celery(provider: TracerProvider | None) -> None:
    """Patch Celery's client and worker task machinery (relay + worker)."""
    global _celery_instrumented
    if provider is None or _celery_instrumented:
        return
    CeleryInstrumentor().instrument(tracer_provider=provider)
    _celery_instrumented = True


def extract_trace_context(payload: Mapping[str, Any]) -> Context | None:
    """Outbox payload -> remote parent context (None when not traceable)."""
    traceparent = payload.get("traceparent")
    if not isinstance(traceparent, str) or not traceparent:
        return None
    return extract({"traceparent": traceparent})


def outbox_traceparent() -> str | None:
    """Carrier the API writes into an outbox payload (None = no active span)."""
    carrier: dict[str, str] = {}
    inject(carrier)
    return carrier.get("traceparent") or None
