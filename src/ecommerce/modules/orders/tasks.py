from datetime import UTC, datetime

from opentelemetry import trace
from sqlalchemy.exc import DBAPIError

from ecommerce.core.observability.logging import log
from ecommerce.core.tasks import broker
from ecommerce.modules.orders.service import OrderService
from ecommerce.uow import get_uow

tracer = trace.get_tracer(__name__)


@broker.task(schedule=[{"cron": "* * * * *"}])
async def expire_orders() -> None:
    """Cancels pending orders past `expires_at` and returns their stock."""
    # The worker has no request span, so one span groups the sweep's queries.
    with tracer.start_as_current_span("orders.expire_sweep"):
        service = OrderService(get_uow())
        expired = 0
        for order_id in await service.overdue(datetime.now(UTC)):
            # One transaction per order: a failure here must not roll back the others.
            try:
                expired += await service.expire(order_id)
            except DBAPIError as exc:
                log.warning(
                    "orders.expire_failed", order_id=str(order_id), error=str(exc)
                )
        if expired:
            log.info("orders.expired", count=expired)
