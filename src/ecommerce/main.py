from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from ecommerce.api import health
from ecommerce.config.settings import settings
from ecommerce.core.db.sessions import engine
from ecommerce.core.exceptions.handlers import register_exception_handlers
from ecommerce.core.observability.logging import setup_logging
from ecommerce.core.observability.middleware import request_context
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
    yield
    await engine.dispose()
    await redis_client.aclose()


def create_app() -> FastAPI:
    setup_logging(settings.logger.level, debug=settings.logger.debug)
    app = FastAPI(title=settings.app.name, lifespan=lifespan)
    # Added first, so request_context stays outermost and 429s carry a request id.
    app.add_middleware(RateLimitMiddleware)
    app.middleware("http")(request_context)
    register_exception_handlers(app)
    app.include_router(health.router)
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
