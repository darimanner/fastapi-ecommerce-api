from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, nullcontext

from fastapi import FastAPI
from starlette.middleware.body_limit import RequestBodyLimitMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette_compress import CompressMiddleware

from ecommerce.api import health
from ecommerce.config.settings import settings
from ecommerce.core.db.sessions import engine
from ecommerce.core.exceptions.handlers import register_exception_handlers
from ecommerce.core.observability.logging import setup_logging
from ecommerce.core.observability.metrics import (
    MetricsMiddleware,
    metrics_router,
    skip_telemetry,
)
from ecommerce.core.observability.middleware import request_context
from ecommerce.core.observability.telemetry import start_telemetry
from ecommerce.core.rate_limit import RateLimitMiddleware
from ecommerce.core.redis import redis_client
from ecommerce.core.security.headers import SecurityHeadersMiddleware
from ecommerce.demo import router as demo
from ecommerce.demo.reset import hourly_reset
from ecommerce.modules.auth import router as auth
from ecommerce.modules.brands import router as brands
from ecommerce.modules.cart import router as cart
from ecommerce.modules.categories import router as categories
from ecommerce.modules.orders import router as orders
from ecommerce.modules.products import router as products


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
    # Started here, not in create_app: the global providers are one per process.
    telemetry = start_telemetry(settings.app.name)
    demo_reset = (
        hourly_reset(engine, redis_client) if settings.demo.enabled else nullcontext()
    )
    try:
        async with demo_reset:
            yield
        await engine.dispose()
        await redis_client.aclose()
    finally:
        # Last, and even when cleanup fails: those are the logs worth exporting.
        if telemetry:
            telemetry.shutdown()


def create_app() -> FastAPI:
    setup_logging(
        settings.logger.level,
        debug=settings.logger.debug,
        export_logs=settings.telemetry.enabled,
    )
    app = FastAPI(
        title=settings.app.name,
        lifespan=lifespan,
        # Request spans only: metrics are Prometheus, and the native log records carry
        # exception messages and stack traces that would bypass mask_secrets. No
        # auto_configure: FASTAPI_OTEL_AUTO_CONFIGURE would add exporters of its own.
        telemetry={
            "metrics": False,
            "logs": False,
            "auto_configure": False,
            "exclude": skip_telemetry,
        },
    )
    # Innermost: the rate limiter still counts a request that sends too much.
    app.add_middleware(
        RequestBodyLimitMiddleware, max_body_size=settings.http.max_body_size
    )
    # Added before request_context, so 429s carry a request id.
    app.add_middleware(RateLimitMiddleware)
    # Outside the rate limiter, so 429s are compressed too. Inside request_context:
    # an "http" middleware re-streams bodies in chunks, and a chunked response
    # skips minimum_size.
    app.add_middleware(CompressMiddleware, minimum_size=1000)
    app.middleware("http")(request_context)
    # Added last, so it is outermost and also counts 429s and 500s.
    app.add_middleware(MetricsMiddleware)
    # Rejected hosts skip the limiter and the metrics; the headers wrap even that 400.
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.http.allowed_hosts)
    app.add_middleware(SecurityHeadersMiddleware)
    register_exception_handlers(app)
    app.include_router(health.router)
    if settings.demo.enabled:
        # The demo host has no proxy to block /metrics, so it is not served there.
        app.include_router(demo.router, prefix="/api/v1")
    else:
        app.include_router(metrics_router)
    routers = (
        auth.router,
        auth.users_router,
        brands.router,
        brands.admin_router,
        cart.router,
        categories.router,
        categories.admin_router,
        orders.router,
        orders.admin_router,
        products.router,
        products.admin_router,
    )
    for router in routers:
        app.include_router(router, prefix="/api/v1")
    return app


app = create_app()
