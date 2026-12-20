import logging

from opentelemetry import trace
from prometheus_client import Counter, Gauge, Histogram

from healing.config import settings

REQUESTS = Counter("healing_http_requests", "API responses", ["route", "status"])
JOB_EVENTS = Counter("healing_worker_jobs", "Worker job outcomes", ["kind", "outcome"])
MODEL = Histogram("healing_model_seconds", "Agent call duration", ["mode"])
QUEUE_AGE = Gauge("healing_queue_age_seconds", "Seconds since the oldest due job")
INGEST_LAG = Histogram("healing_alert_ingestion_seconds", "Seconds between alert and intake")
VERIFY_AGE = Gauge("healing_verification_age_seconds", "Oldest active verification age")
_tracing_enabled = False


def configure():
    global _tracing_enabled
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    for logger in ("httpx", "httpcore"):
        logging.getLogger(logger).setLevel(logging.WARNING)
    if settings().otlp_endpoint and not _tracing_enabled:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        from opentelemetry.sdk.trace import TracerProvider
        from opentelemetry.sdk.trace.export import BatchSpanProcessor

        provider = TracerProvider()
        provider.add_span_processor(
            BatchSpanProcessor(OTLPSpanExporter(endpoint=settings().otlp_endpoint))
        )
        trace.set_tracer_provider(provider)
        _tracing_enabled = True


def span(name, **attributes):
    return trace.get_tracer("self-healing-infrastructure").start_as_current_span(
        name, attributes=attributes
    )
