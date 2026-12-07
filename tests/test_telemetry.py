from collections.abc import Awaitable, Iterator
from contextlib import contextmanager
import logging
import os
import socket
import subprocess
import sys
from typing import Any, NamedTuple, cast
from unittest.mock import AsyncMock, Mock
from uuid import uuid7

from httpx import AsyncClient
from opentelemetry import trace
from opentelemetry.logs import SeverityNumber
from opentelemetry.sdk.logs.export import (
    InMemoryLogRecordExporter,
    SimpleLogRecordProcessor,
)
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind
from pydantic import HttpUrl
import pytest
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
import structlog
from structlog.typing import EventDict
from taskiq import TaskiqState

from ecommerce import main
from ecommerce.config.settings import settings
from ecommerce.core import tasks as worker
from ecommerce.core.observability import telemetry
from ecommerce.core.observability.logging import (
    add_trace_context,
    emit_otel_log,
    log,
    mask_secrets,
    setup_logging,
)
from ecommerce.core.observability.telemetry import (
    otlp_processors,
    setup_telemetry,
    start_telemetry,
)
from ecommerce.modules.orders import tasks
from ecommerce.uow import AppUnitOfWork

BRANDS = "/api/v1/brands"
REGISTER = "/api/v1/auth/register"
# (TELEMETRY__ENDPOINT, whether logs are exported)
ENDPOINTS = [(None, False), (HttpUrl("http://collector:4318"), True)]

# A real process: the global providers can be set once, and a dead collector must be
# measured through the production wiring (lifespan included).
DEAD_COLLECTOR_SCRIPT = """
import time
from fastapi.testclient import TestClient
from opentelemetry import trace
from ecommerce.core.observability.logging import log
from ecommerce.main import app

tracer = trace.get_tracer("burst")
with TestClient(app) as client:
    assert client.get("/nope").status_code == 404
    # More than the batch queues hold, so shutdown has a full queue to drain.
    for n in range(3000):
        with tracer.start_as_current_span("burst"):
            log.info("burst", n=n)
    started = time.perf_counter()
print(f"SHUTDOWN_SECONDS={time.perf_counter() - started}")
"""


class Exporters(NamedTuple):
    spans: InMemorySpanExporter
    logs: InMemoryLogRecordExporter


def use_logging(*, export_logs: bool) -> None:
    # Bound loggers keep the processor list they first saw, so rewrite it in place.
    chain = structlog.get_config()["processors"]
    setup_logging(
        settings.logger.level, debug=settings.logger.debug, export_logs=export_logs
    )
    chain[:] = structlog.get_config()["processors"]
    structlog.configure(processors=chain)


@pytest.fixture(scope="session")
def exporters(engine: AsyncEngine) -> Iterator[Exporters]:
    # The only place that installs the global providers; the exporters are shared.
    spans, logs = InMemorySpanExporter(), InMemoryLogRecordExporter()
    installed = setup_telemetry(
        "test-api",
        SimpleSpanProcessor(spans),
        SimpleLogRecordProcessor(logs),
        db_engine=engine,
    )
    use_logging(export_logs=True)
    yield Exporters(spans, logs)
    use_logging(export_logs=False)
    installed.shutdown()


@pytest.fixture
def spans(exporters: Exporters) -> InMemorySpanExporter:
    # Request it after `client`: building the client runs traced SQL of its own.
    exporters.spans.clear()
    return exporters.spans


@pytest.fixture
def logs(exporters: Exporters) -> InMemoryLogRecordExporter:
    exporters.logs.clear()
    return exporters.logs


def server_span(spans: InMemorySpanExporter) -> ReadableSpan:
    (span,) = [s for s in spans.get_finished_spans() if s.kind == SpanKind.SERVER]
    return span


async def test_request_span_carries_request_id_route_and_a_database_child(
    client: AsyncClient, spans: InMemorySpanExporter
) -> None:
    response = await client.get(BRANDS, headers={"X-Request-ID": "req-1"})

    assert response.status_code == 200
    server = server_span(spans)
    assert server.attributes is not None
    assert server.attributes["request_id"] == "req-1"
    assert server.attributes["http.route"] == BRANDS
    scopes = {
        s.instrumentation_scope.name
        for s in spans.get_finished_spans()
        if s.instrumentation_scope is not None
        and s.context is not None
        and server.context is not None
        and s.context.trace_id == server.context.trace_id
    }
    assert "opentelemetry.instrumentation.sqlalchemy" in scopes


async def test_span_has_the_route_template_not_the_id(
    client: AsyncClient, spans: InMemorySpanExporter
) -> None:
    await client.get(f"{BRANDS}/{uuid7()}")

    server = server_span(spans)
    assert server.attributes is not None
    assert server.attributes["http.route"] == f"{BRANDS}/{{brand_id}}"


async def test_resource_has_only_the_service_name(
    client: AsyncClient, spans: InMemorySpanExporter
) -> None:
    await client.get(BRANDS)

    assert dict(server_span(spans).resource.attributes) == {"service.name": "test-api"}


@pytest.mark.parametrize("path", ["/health/live", "/health/ready", "/metrics"])
async def test_probes_and_scrapes_are_not_traced(
    client: AsyncClient, spans: InMemorySpanExporter, path: str
) -> None:
    assert (await client.get(path)).status_code == 200

    assert spans.get_finished_spans() == ()


@pytest.mark.parametrize(("password", "status"), [("short", 422), ("correct horse", 201)])
async def test_password_never_reaches_a_span_or_a_log(
    client: AsyncClient,
    spans: InMemorySpanExporter,
    logs: InMemoryLogRecordExporter,
    password: str,
    status: int,
) -> None:
    body = {"email": f"{uuid7()}@example.com", "password": password}

    assert (await client.post(REGISTER, json=body)).status_code == status

    assert spans.get_finished_spans()
    assert logs.get_finished_logs()
    exported = [s.to_json() for s in spans.get_finished_spans()]
    exported += [r.to_json() for r in logs.get_finished_logs()]
    assert password not in "".join(exported)


async def test_request_completed_log_joins_the_request_span(
    client: AsyncClient, spans: InMemorySpanExporter, logs: InMemoryLogRecordExporter
) -> None:
    seen: list[EventDict] = []

    def capture(_: object, __: str, event_dict: EventDict) -> EventDict:
        seen.append(dict(event_dict))
        return event_dict

    chain = structlog.get_config()["processors"]
    chain.insert(chain.index(add_trace_context) + 1, capture)
    try:
        response = await client.get(BRANDS)
    finally:
        chain.remove(capture)

    server = server_span(spans)
    assert server.context is not None
    assert server.attributes is not None
    request_id = response.headers["X-Request-ID"]
    assert server.attributes["request_id"] == request_id
    (completed,) = [e for e in seen if e["event"] == "request.completed"]
    assert completed["trace_id"] == format(server.context.trace_id, "032x")
    assert completed["span_id"] == format(server.context.span_id, "016x")
    (exported,) = [
        r.log_record
        for r in logs.get_finished_logs()
        if r.log_record.body == "request.completed"
    ]
    assert exported.trace_id == server.context.trace_id
    assert exported.span_id == server.context.span_id
    assert exported.attributes is not None
    assert exported.attributes["request_id"] == request_id


def test_trace_context_adds_the_current_span_ids_as_hex() -> None:
    tracer = TracerProvider().get_tracer("test")

    with tracer.start_as_current_span("work") as span:
        event = add_trace_context(None, "info", {"event": "x"})

    context = span.get_span_context()
    assert event == {
        "event": "x",
        "trace_id": format(context.trace_id, "032x"),
        "span_id": format(context.span_id, "016x"),
    }


def test_trace_context_adds_nothing_without_a_span() -> None:
    assert add_trace_context(None, "info", {"event": "x"}) == {"event": "x"}


def test_emit_exports_a_masked_record_with_the_level_as_severity(
    logs: InMemoryLogRecordExporter,
) -> None:
    event = mask_secrets(
        None,
        "warning",
        {
            "event": "login.failed",
            "level": "warning",
            "timestamp": "2026-12-08T00:00:00Z",
            "password": "x",
            "user_id": "u",
            "payload": {"a": 1},
            "attempts": 3,
            "_record": object(),
        },
    )

    assert emit_otel_log(None, "warning", event) is event

    (exported,) = logs.get_finished_logs()
    record = exported.log_record
    assert record.body == "login.failed"
    assert record.severity_number == SeverityNumber.WARN
    assert record.severity_text == "WARNING"
    assert record.attributes == {
        "password": "***",
        "user_id": "u",
        "payload": "{'a': 1}",
        "attempts": 3,
    }


def test_password_field_is_masked_in_the_real_chain(
    logs: InMemoryLogRecordExporter,
) -> None:
    log.warning("login.failed", password="hunter2")  # noqa: S106

    (exported,) = logs.get_finished_logs()
    assert exported.log_record.attributes is not None
    assert exported.log_record.attributes["password"] == "***"  # noqa: S105


def test_emit_inside_a_span_carries_its_trace_id(logs: InMemoryLogRecordExporter) -> None:
    with trace.get_tracer("test").start_as_current_span("work") as span:
        emit_otel_log(None, "info", {"event": "x", "level": "info"})

    (exported,) = logs.get_finished_logs()
    context = span.get_span_context()
    assert exported.log_record.trace_id == context.trace_id
    assert exported.log_record.span_id == context.span_id


@pytest.mark.parametrize("as_tuple", [False, True], ids=["instance", "exc_info tuple"])
def test_emit_passes_the_exception(
    logs: InMemoryLogRecordExporter, as_tuple: bool
) -> None:
    try:
        raise ValueError("boom")
    except ValueError as exc:
        exc_info = sys.exc_info() if as_tuple else exc
        emit_otel_log(
            None, "error", {"event": "x", "level": "error", "exc_info": exc_info}
        )

    (exported,) = logs.get_finished_logs()
    attributes = exported.log_record.attributes
    assert attributes is not None
    assert attributes["exception.type"] == "ValueError"
    assert attributes["exception.message"] == "boom"
    assert "exc_info" not in attributes


def test_stdlib_records_are_exported_too(logs: InMemoryLogRecordExporter) -> None:
    logging.getLogger("uvicorn.error").warning("worker %s stuck", 7)

    (exported,) = logs.get_finished_logs()
    assert exported.log_record.body == "worker 7 stuck"
    assert exported.log_record.severity_number == SeverityNumber.WARN


def test_export_failures_of_the_sdk_are_not_exported_again(
    logs: InMemoryLogRecordExporter,
) -> None:
    logging.getLogger("opentelemetry.sdk._shared_internal").warning("Transient error")

    assert logs.get_finished_logs() == ()


def test_secrets_are_masked_before_the_export_and_ids_added_after_it(
    logs: InMemoryLogRecordExporter,
) -> None:
    chain = structlog.get_config()["processors"]

    assert chain.index(mask_secrets) < chain.index(emit_otel_log)
    assert chain.index(emit_otel_log) < chain.index(add_trace_context)


def test_logs_are_exported_only_on_request(logs: InMemoryLogRecordExporter) -> None:
    try:
        use_logging(export_logs=False)
        chain = structlog.get_config()["processors"]
        assert emit_otel_log not in chain
        assert add_trace_context in chain
    finally:
        use_logging(export_logs=True)


async def test_redis_commands_are_traced(
    redis: Redis, spans: InMemorySpanExporter
) -> None:
    await redis.set("telemetry", "1")

    assert "SET" in {span.name for span in spans.get_finished_spans()}


async def test_sweep_runs_in_a_span(
    spans: InMemorySpanExporter,
    session_factory: async_sessionmaker[AsyncSession],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tasks, "get_uow", lambda: AppUnitOfWork(session_factory))

    await tasks.expire_orders()

    assert "orders.expire_sweep" in {s.name for s in spans.get_finished_spans()}


def test_start_telemetry_without_an_endpoint_installs_nothing(
    exporters: Exporters, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings.telemetry, "endpoint", None)
    provider = trace.get_tracer_provider()

    assert start_telemetry("svc") is None
    assert trace.get_tracer_provider() is provider


def test_start_telemetry_exports_to_the_configured_endpoint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[object, ...]] = []
    monkeypatch.setattr(settings.telemetry, "endpoint", HttpUrl("http://collector:4318"))
    monkeypatch.setattr(
        telemetry, "otlp_processors", lambda url: (f"spans {url}", f"logs {url}")
    )
    monkeypatch.setattr(telemetry, "setup_telemetry", lambda *args: calls.append(args))

    start_telemetry("svc")

    assert calls == [
        ("svc", "spans http://collector:4318/", "logs http://collector:4318/")
    ]


def test_exporters_post_to_the_signal_path_with_a_short_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, dict[str, Any]] = {}

    class SpanRecorder(InMemorySpanExporter):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__()
            seen["spans"] = kwargs

    class LogRecorder(InMemoryLogRecordExporter):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__()
            seen["logs"] = kwargs

    monkeypatch.setattr(telemetry, "OTLPSpanExporter", SpanRecorder)
    monkeypatch.setattr(telemetry, "OTLPLogExporter", LogRecorder)

    for processor in otlp_processors("http://collector:4318/"):
        processor.shutdown()

    assert seen == {
        "spans": {"endpoint": "http://collector:4318/v1/traces", "timeout": 2},
        "logs": {"endpoint": "http://collector:4318/v1/logs", "timeout": 2},
    }


@pytest.mark.parametrize(("endpoint", "exported"), ENDPOINTS)
async def test_worker_names_its_service_and_shuts_telemetry_down(
    monkeypatch: pytest.MonkeyPatch, endpoint: HttpUrl | None, exported: bool
) -> None:
    started = Mock()
    start = Mock(return_value=started)
    setup = Mock()
    monkeypatch.setattr(settings.telemetry, "endpoint", endpoint)
    monkeypatch.setattr(worker, "start_telemetry", start)
    # Reconfiguring logging would leak into the rest of the suite.
    monkeypatch.setattr(worker, "setup_logging", setup)
    state = TaskiqState()

    # taskiq types event handlers as returning an optional awaitable; these are async.
    await cast(Awaitable[None], worker.on_startup(state))
    await cast(Awaitable[None], worker.on_shutdown(state))

    start.assert_called_once_with(f"{settings.app.name}-worker")
    started.shutdown.assert_called_once_with()
    assert setup.call_args.kwargs["export_logs"] is exported


class LifespanStubs(NamedTuple):
    engine: Mock
    start: Mock
    telemetry: Mock


@pytest.fixture
def lifespan_stubs(monkeypatch: pytest.MonkeyPatch) -> LifespanStubs:
    # Keeps the lifespan off the real engine and Redis client.
    engine = Mock(dispose=AsyncMock())
    telemetry = Mock()
    start = Mock(return_value=telemetry)
    monkeypatch.setattr(main, "engine", engine)
    monkeypatch.setattr(main, "redis_client", Mock(aclose=AsyncMock()))
    monkeypatch.setattr(main, "start_telemetry", start)
    return LifespanStubs(engine, start, telemetry)


async def test_lifespan_starts_telemetry_and_shuts_it_down(
    lifespan_stubs: LifespanStubs,
) -> None:
    async with main.lifespan(main.app):
        lifespan_stubs.start.assert_called_once_with(settings.app.name)
        lifespan_stubs.telemetry.shutdown.assert_not_called()

    lifespan_stubs.telemetry.shutdown.assert_called_once_with()


@contextmanager
def restoring_logging() -> Iterator[None]:
    chain = structlog.get_config()["processors"]
    try:
        yield
    finally:
        structlog.configure(processors=chain)
        use_logging(export_logs=True)


@pytest.mark.usefixtures("exporters")
@pytest.mark.parametrize(("endpoint", "exported"), ENDPOINTS)
def test_create_app_exports_logs_only_with_an_endpoint(
    monkeypatch: pytest.MonkeyPatch, endpoint: HttpUrl | None, exported: bool
) -> None:
    monkeypatch.setattr(settings.telemetry, "endpoint", endpoint)

    with restoring_logging():
        main.create_app()

        assert (emit_otel_log in structlog.get_config()["processors"]) is exported


@pytest.fixture(params=["closed port", "blackhole"])
def dead_collector(request: pytest.FixtureRequest) -> Iterator[str]:
    if request.param == "closed port":
        yield "http://127.0.0.1:1"
        return
    # Accepts connections and never answers, like a firewall that drops packets.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(128)
        yield f"http://127.0.0.1:{sock.getsockname()[1]}"


def test_dead_collector_neither_fails_requests_nor_hangs_shutdown(
    dead_collector: str,
) -> None:
    env = {**os.environ, "TELEMETRY__ENDPOINT": dead_collector}

    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", DEAD_COLLECTOR_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    # An export was attempted, so the exporters really are wired to the endpoint.
    assert "Failed to export spans batch" in result.stdout
    assert "Failed to export logs batch" in result.stdout
    (timing,) = [
        line
        for line in result.stdout.splitlines()
        if line.startswith("SHUTDOWN_SECONDS=")
    ]
    # One 2 s batch per signal; a 10 s timeout or an unbounded queue is above this.
    assert float(timing.removeprefix("SHUTDOWN_SECONDS=")) < 6
