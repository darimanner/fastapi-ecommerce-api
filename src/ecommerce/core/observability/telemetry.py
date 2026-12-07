from dataclasses import dataclass

from opentelemetry import logs, trace
from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.redis import RedisInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.sdk.logs import LoggerProvider, LogRecordProcessor
from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from sqlalchemy.ext.asyncio import AsyncEngine

from ecommerce.config.settings import settings
from ecommerce.core.db.sessions import engine

# The exporter default is 10 s: a dead collector would stall shutdown that long.
EXPORT_TIMEOUT = 2
# Shutdown drains the queue at one export try per 512-record batch, so keep it to one.
MAX_QUEUE_SIZE = 512


@dataclass(frozen=True)
class Telemetry:
    tracer_provider: TracerProvider
    logger_provider: LoggerProvider

    def shutdown(self) -> None:
        # Stopping a provider flushes what its batch processor still holds.
        self.tracer_provider.shutdown()
        self.logger_provider.shutdown()
        SQLAlchemyInstrumentor().uninstrument()
        RedisInstrumentor().uninstrument()


def otlp_processors(endpoint: str) -> tuple[SpanProcessor, LogRecordProcessor]:
    base = endpoint.rstrip("/")
    spans = OTLPSpanExporter(endpoint=f"{base}/v1/traces", timeout=EXPORT_TIMEOUT)
    records = OTLPLogExporter(endpoint=f"{base}/v1/logs", timeout=EXPORT_TIMEOUT)
    return (
        BatchSpanProcessor(spans, max_queue_size=MAX_QUEUE_SIZE),
        BatchLogRecordProcessor(records, max_queue_size=MAX_QUEUE_SIZE),
    )


def setup_telemetry(
    service_name: str,
    span_processor: SpanProcessor,
    log_processor: LogRecordProcessor,
    *,
    db_engine: AsyncEngine = engine,
) -> Telemetry:
    """Installs the global providers and instruments the database and Redis."""
    resource = Resource({"service.name": service_name})
    tracer_provider = TracerProvider(resource=resource)
    tracer_provider.add_span_processor(span_processor)
    logger_provider = LoggerProvider(resource=resource)
    logger_provider.add_log_record_processor(log_processor)
    trace.set_tracer_provider(tracer_provider)
    logs.set_logger_provider(logger_provider)
    SQLAlchemyInstrumentor().instrument(
        engine=db_engine.sync_engine, tracer_provider=tracer_provider
    )
    RedisInstrumentor().instrument(tracer_provider=tracer_provider)
    return Telemetry(tracer_provider, logger_provider)


def start_telemetry(service_name: str) -> Telemetry | None:
    """Exports to TELEMETRY__ENDPOINT; with it unset nothing is installed."""
    endpoint = settings.telemetry.endpoint
    if endpoint is None:
        return None
    return setup_telemetry(service_name, *otlp_processors(str(endpoint)))
