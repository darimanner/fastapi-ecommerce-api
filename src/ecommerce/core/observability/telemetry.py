from dataclasses import dataclass

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.redis import RedisInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from sqlalchemy.ext.asyncio import AsyncEngine

from ecommerce.config.settings import settings
from ecommerce.core.db.sessions import engine

# The exporter default is 10 s: a dead collector would stall shutdown that long.
EXPORT_TIMEOUT = 2


@dataclass(frozen=True)
class Telemetry:
    tracer_provider: TracerProvider

    def shutdown(self) -> None:
        # Stopping the provider flushes what the batch processors still hold.
        self.tracer_provider.shutdown()
        SQLAlchemyInstrumentor().uninstrument()
        RedisInstrumentor().uninstrument()


def otlp_span_processor(endpoint: str) -> SpanProcessor:
    url = f"{endpoint.rstrip('/')}/v1/traces"
    return BatchSpanProcessor(OTLPSpanExporter(endpoint=url, timeout=EXPORT_TIMEOUT))


def setup_telemetry(
    service_name: str,
    span_processor: SpanProcessor,
    *,
    db_engine: AsyncEngine = engine,
) -> Telemetry:
    """Installs the global tracer provider and instruments the database and Redis."""
    provider = TracerProvider(resource=Resource({"service.name": service_name}))
    provider.add_span_processor(span_processor)
    trace.set_tracer_provider(provider)
    SQLAlchemyInstrumentor().instrument(
        engine=db_engine.sync_engine, tracer_provider=provider
    )
    RedisInstrumentor().instrument(tracer_provider=provider)
    return Telemetry(provider)


def start_telemetry(service_name: str) -> Telemetry | None:
    """Exports to TELEMETRY__ENDPOINT; with it unset nothing is installed."""
    endpoint = settings.telemetry.endpoint
    if endpoint is None:
        return None
    return setup_telemetry(service_name, otlp_span_processor(str(endpoint)))
