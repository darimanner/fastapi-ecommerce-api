from collections.abc import Awaitable, Iterator
import os
import subprocess
import sys
from typing import Any, cast
from unittest.mock import Mock
from uuid import uuid7

from httpx import AsyncClient
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind
from pydantic import HttpUrl
import pytest
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from taskiq import TaskiqState

from ecommerce.config.settings import settings
from ecommerce.core import tasks as worker
from ecommerce.core.observability import telemetry
from ecommerce.core.observability.telemetry import (
    otlp_span_processor,
    setup_telemetry,
    start_telemetry,
)
from ecommerce.modules.orders import tasks
from ecommerce.uow import AppUnitOfWork

BRANDS = "/api/v1/brands"
REGISTER = "/api/v1/auth/register"

# A real process: the global providers can be set once, and a dead collector must be
# measured through the production wiring (lifespan included).
DEAD_COLLECTOR_SCRIPT = """
import time
from fastapi.testclient import TestClient
from ecommerce.main import app

with TestClient(app) as client:
    assert client.get("/nope").status_code == 404
    started = time.perf_counter()
print(time.perf_counter() - started)
"""


@pytest.fixture(scope="session")
def span_exporter(engine: AsyncEngine) -> Iterator[InMemorySpanExporter]:
    # The only place that installs the global providers; the exporter is shared.
    exporter = InMemorySpanExporter()
    installed = setup_telemetry(
        "test-api", SimpleSpanProcessor(exporter), db_engine=engine
    )
    yield exporter
    installed.shutdown()


@pytest.fixture
def spans(span_exporter: InMemorySpanExporter) -> InMemorySpanExporter:
    # Request it after `client`: building the client runs traced SQL of its own.
    span_exporter.clear()
    return span_exporter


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
async def test_password_never_reaches_a_span(
    client: AsyncClient, spans: InMemorySpanExporter, password: str, status: int
) -> None:
    body = {"email": f"{uuid7()}@example.com", "password": password}

    assert (await client.post(REGISTER, json=body)).status_code == status

    finished = spans.get_finished_spans()
    assert finished
    assert password not in "".join(span.to_json() for span in finished)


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
    span_exporter: InMemorySpanExporter, monkeypatch: pytest.MonkeyPatch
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
    monkeypatch.setattr(telemetry, "otlp_span_processor", lambda url: f"processor {url}")
    monkeypatch.setattr(telemetry, "setup_telemetry", lambda *args: calls.append(args))

    start_telemetry("svc")

    assert calls == [("svc", "processor http://collector:4318/")]


def test_exporter_posts_to_the_signal_path_with_a_short_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    class Recorder(InMemorySpanExporter):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__()
            seen.update(kwargs)

    monkeypatch.setattr(telemetry, "OTLPSpanExporter", Recorder)

    otlp_span_processor("http://collector:4318/").shutdown()

    assert seen == {"endpoint": "http://collector:4318/v1/traces", "timeout": 2}


async def test_worker_names_its_service_and_shuts_telemetry_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = Mock()
    start = Mock(return_value=started)
    monkeypatch.setattr(worker, "start_telemetry", start)
    # Reconfiguring logging would leak into the rest of the suite.
    monkeypatch.setattr(worker, "setup_logging", Mock())
    state = TaskiqState()

    # taskiq types event handlers as returning an optional awaitable; these are async.
    await cast(Awaitable[None], worker.on_startup(state))
    await cast(Awaitable[None], worker.on_shutdown(state))

    start.assert_called_once_with(f"{settings.app.name}-worker")
    started.shutdown.assert_called_once_with()


def test_dead_collector_neither_fails_requests_nor_hangs_shutdown() -> None:
    env = {**os.environ, "TELEMETRY__ENDPOINT": "http://127.0.0.1:1"}

    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", DEAD_COLLECTOR_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    # The last line is the timing; the lines before it are JSON logs.
    assert float(result.stdout.splitlines()[-1]) < 10
