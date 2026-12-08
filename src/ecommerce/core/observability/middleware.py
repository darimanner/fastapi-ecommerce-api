from contextlib import nullcontext
import re
import time
from uuid import uuid4

from fastapi import Request, Response
from opentelemetry import trace
from opentelemetry.instrumentation.utils import suppress_instrumentation
from starlette.middleware.base import RequestResponseEndpoint
import structlog

from ecommerce.core.exceptions.handlers import unexpected_error_handler
from ecommerce.core.observability.logging import log
from ecommerce.core.observability.metrics import skip_telemetry

REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")


async def request_context(
    request: Request, call_next: RequestResponseEndpoint
) -> Response:
    request_id = request.headers.get("X-Request-ID", "")
    if not REQUEST_ID.fullmatch(request_id):
        request_id = uuid4().hex
    # Joins the trace to the X-Request-ID the client sees; a no-op without a span.
    trace.get_current_span().set_attribute("request_id", request_id)
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(
        request_id=request_id, method=request.method, path=request.url.path
    )
    # Probes get no request span, so their queries would become root spans.
    quiet = suppress_instrumentation() if skip_telemetry(request.scope) else nullcontext()
    started = time.perf_counter()
    try:
        with quiet:
            response = await call_next(request)
    except Exception as exc:
        response = await unexpected_error_handler(request, exc)
    response.headers["X-Request-ID"] = request_id
    log.info(
        "request.completed",
        status=response.status_code,
        duration_ms=round((time.perf_counter() - started) * 1000, 1),
    )
    return response
