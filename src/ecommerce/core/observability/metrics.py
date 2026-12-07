from functools import cache
import re
import time
from typing import cast

from fastapi import APIRouter, Response
from fastapi.routing import iter_route_contexts
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)
from sqlalchemy.pool import QueuePool
from starlette.routing import compile_path
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ecommerce.core.db.sessions import engine

HTTP_REQUESTS = Counter(
    "http_requests_total", "HTTP requests handled.", ["method", "path", "status"]
)
HTTP_DURATION = Histogram(
    "http_request_duration_seconds", "HTTP request duration.", ["method", "path"]
)
ORDERS_CREATED = Counter("orders_created_total", "Orders placed by checkout.")
STOCK_RESERVATION_FAILURES = Counter(
    "stock_reservation_failures_total",
    "Checkouts rejected because some items were unavailable.",
)
# Read lazily: engine.dispose() replaces the pool object. The async engine's pool is a
# QueuePool subclass, but the Pool base type has no checkedout().
Gauge(
    "db_pool_checked_out", "Database connections currently checked out of the pool."
).set_function(lambda: cast(QueuePool, engine.sync_engine.pool).checkedout())
# The method comes from the client, and h11 accepts any token: bound the label.
_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"})

metrics_router = APIRouter(include_in_schema=False)


@metrics_router.get("/metrics")
async def metrics() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@cache
def _pattern(path: str) -> re.Pattern[str]:
    return compile_path(path)[0]


def _request_path(scope: Scope) -> str:
    # Under a root_path (proxy prefix) scope["path"] still carries the prefix.
    path: str = scope["path"].removeprefix(scope.get("root_path", ""))
    return path


def skip_telemetry(scope: Scope) -> bool:
    """Probes and the scrape itself are neither counted nor traced."""
    path = _request_path(scope)
    return path == "/metrics" or path.startswith("/health/")


def _route_template(scope: Scope) -> str:
    # Matched by hand: a request answered before routing (a 429) has no scope["route"],
    # and since FastAPI 0.159 app.routes holds lazy router objects, so the full
    # templates only come from iter_route_contexts.
    path = _request_path(scope)
    for route in iter_route_contexts(scope["app"].routes):
        template = route.path
        if template is None or not _pattern(template).match(path):
            continue
        if route.methods is None or scope["method"] in route.methods:
            return template
    # One label for every unknown path, so a scanner cannot create series.
    return "unmatched"


class MetricsMiddleware:
    """Counts and times every request except /metrics and /health/*."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or skip_telemetry(scope):
            await self.app(scope, receive, send)
            return
        # Stays 500 when the app raises before it starts a response.
        status = 500

        async def send_and_record(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        started = time.perf_counter()
        try:
            await self.app(scope, receive, send_and_record)
        finally:
            duration = time.perf_counter() - started
            path = _route_template(scope)
            method = scope["method"] if scope["method"] in _METHODS else "other"
            HTTP_REQUESTS.labels(method, path, str(status)).inc()
            HTTP_DURATION.labels(method, path).observe(duration)
