from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI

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
    try:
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
    # Added first, so request_context stays outermost and 429s carry a request id.
    app.add_middleware(RateLimitMiddleware)
    app.middleware("http")(request_context)
    # Added last, so it is outermost and also counts 429s and 500s.
    app.add_middleware(MetricsMiddleware)
    register_exception_handlers(app)
    app.include_router(health.router)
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
