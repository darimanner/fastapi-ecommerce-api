import logging
import sys

from opentelemetry import logs, trace
from opentelemetry.logs import SeverityNumber
from opentelemetry.util.types import AttributeValue
import structlog
from structlog.typing import EventDict, FilteringBoundLogger, Processor, WrappedLogger

# A lazy proxy: it picks up the config from setup_logging on first use.
log: FilteringBoundLogger = structlog.get_logger()

SECRET_PARTS = ("password", "token", "secret", "authorization", "api_key", "cookie")

# A proxy too: it follows the global provider once setup_telemetry installs it.
_otel_logger = logs.get_logger(__name__)
_SEVERITY = {
    "debug": SeverityNumber.DEBUG,
    "info": SeverityNumber.INFO,
    "warning": SeverityNumber.WARN,
    "error": SeverityNumber.ERROR,
    "critical": SeverityNumber.FATAL,
}
# The record carries these itself (body, severity, exception), not as attributes.
_RECORD_KEYS = frozenset({"event", "level", "timestamp", "exc_info"})


def mask_secrets(_: WrappedLogger, __: str, event_dict: EventDict) -> EventDict:
    for key in event_dict:
        if any(part in key.lower() for part in SECRET_PARTS):
            event_dict[key] = "***"
    return event_dict


def _attribute(value: object) -> AttributeValue:
    return value if isinstance(value, str | bool | int | float) else str(value)


def _exception(exc_info: object) -> BaseException | None:
    # An exception, a stdlib (type, value, traceback) tuple, or True from log.exception().
    if exc_info is True:
        exc_info = sys.exc_info()
    if isinstance(exc_info, tuple):
        exc_info = exc_info[1]
    return exc_info if isinstance(exc_info, BaseException) else None


def emit_otel_log(_: WrappedLogger, __: str, event_dict: EventDict) -> EventDict:
    """Exports the event over the OTel Logs API; run it after `mask_secrets`."""
    record = event_dict.get("_record")
    # Re-exporting the SDK's own export failures would loop while the collector is down.
    if isinstance(record, logging.LogRecord) and record.name.startswith("opentelemetry"):
        return event_dict
    level = str(event_dict.get("level", "info"))
    _otel_logger.emit(
        body=str(event_dict["event"]),
        severity_number=_SEVERITY.get(level, SeverityNumber.INFO),
        severity_text=level.upper(),
        attributes={
            key: _attribute(value)
            for key, value in event_dict.items()
            if key not in _RECORD_KEYS and not key.startswith("_")
        },
        exception=_exception(event_dict.get("exc_info")),
    )
    return event_dict


def add_trace_context(_: WrappedLogger, __: str, event_dict: EventDict) -> EventDict:
    context = trace.get_current_span().get_span_context()
    if context.is_valid:
        event_dict["trace_id"] = format(context.trace_id, "032x")
        event_dict["span_id"] = format(context.span_id, "016x")
    return event_dict


def setup_logging(level: str, *, debug: bool, export_logs: bool = False) -> None:
    shared: list[Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True),
        mask_secrets,
    ]
    if export_logs:
        shared.append(emit_otel_log)
    shared.append(add_trace_context)
    renderers: list[Processor] = (
        [structlog.dev.ConsoleRenderer()]
        if debug
        else [structlog.processors.format_exc_info, structlog.processors.JSONRenderer()]
    )
    structlog.configure(
        processors=[*shared, *renderers],
        wrapper_class=structlog.make_filtering_bound_logger(level),
        cache_logger_on_first_use=True,
    )
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        structlog.stdlib.ProcessorFormatter(
            foreign_pre_chain=shared,
            processors=[
                structlog.stdlib.ProcessorFormatter.remove_processors_meta,
                *renderers,
            ],
        )
    )
    # Root stays at WARNING: INFO would make SQLAlchemy log every statement.
    logging.basicConfig(handlers=[handler], level=logging.WARNING, force=True)
    logging.getLogger("uvicorn").handlers.clear()
    logging.getLogger("uvicorn").propagate = True
    logging.getLogger("uvicorn.access").disabled = True
