from datetime import UTC, datetime, timedelta
from uuid import UUID

from httpx import AsyncClient
import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from ecommerce.modules.orders import tasks
from ecommerce.modules.orders.models import Order, OrderStatus
from ecommerce.modules.orders.service import OrderService
from ecommerce.modules.products.models import ProductVariant
from ecommerce.uow import AppUnitOfWork
from tests.modules.catalog import Json

CART = "/api/v1/cart"
ORDERS = "/api/v1/orders"


@pytest.fixture(autouse=True)
def task_uow(
    monkeypatch: pytest.MonkeyPatch,
    session_factory: async_sessionmaker[AsyncSession],
) -> None:
    monkeypatch.setattr(tasks, "get_uow", lambda: AppUnitOfWork(session_factory))


async def place(client: AsyncClient, shoe: Json) -> UUID:
    """Places a pending order of one `shoe`."""
    body = {"variant_id": shoe["id"], "quantity": 1}
    assert (await client.post(f"{CART}/items", json=body)).status_code == 200
    response = await client.post(ORDERS)
    assert response.status_code == 201, response.text
    return UUID(response.json()["id"])


async def make_overdue(session: AsyncSession, order_id: UUID, hours: int) -> None:
    expires_at = datetime.now(UTC) - timedelta(hours=hours)
    stmt = update(Order).where(Order.id == order_id).values(expires_at=expires_at)
    await session.execute(stmt)


async def status_of(session: AsyncSession, order_id: UUID) -> OrderStatus | None:
    return await session.scalar(select(Order.status).where(Order.id == order_id))


async def stock_of(session: AsyncSession, shoe: Json) -> int | None:
    stmt = select(ProductVariant.stock).where(ProductVariant.id == UUID(shoe["id"]))
    return await session.scalar(stmt)


def test_expire_orders_is_scheduled_every_minute() -> None:
    assert tasks.expire_orders.labels["schedule"] == [{"cron": "* * * * *"}]


async def test_sweep_cancels_overdue_orders_and_leaves_fresh_ones(
    client: AsyncClient, db_session: AsyncSession, shoe: Json, customer: UUID
) -> None:
    overdue = await place(client, shoe)
    fresh = await place(client, shoe)
    await make_overdue(db_session, overdue, hours=1)
    assert await stock_of(db_session, shoe) == 3

    await tasks.expire_orders()

    assert await status_of(db_session, overdue) == OrderStatus.CANCELLED
    assert await status_of(db_session, fresh) == OrderStatus.PENDING
    assert await stock_of(db_session, shoe) == 4


async def test_sweep_continues_after_a_database_error_on_one_order(
    client: AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    shoe: Json,
    customer: UUID,
) -> None:
    broken = await place(client, shoe)
    healthy = await place(client, shoe)
    await make_overdue(db_session, broken, hours=2)
    await make_overdue(db_session, healthy, hours=1)
    expire = OrderService.expire

    async def flaky(self: OrderService, order_id: UUID) -> bool:
        if order_id == broken:
            raise DBAPIError("UPDATE orders", {}, Exception("deadlock detected"))
        return await expire(self, order_id)

    monkeypatch.setattr(OrderService, "expire", flaky)

    with capture_logs() as logs:
        await tasks.expire_orders()

    assert await status_of(db_session, broken) == OrderStatus.PENDING
    assert await status_of(db_session, healthy) == OrderStatus.CANCELLED
    failed = [entry for entry in logs if entry["event"] == "orders.expire_failed"]
    assert [entry["order_id"] for entry in failed] == [str(broken)]
    assert "deadlock detected" in failed[0]["error"]
    expired = [entry for entry in logs if entry["event"] == "orders.expired"]
    assert [entry["count"] for entry in expired] == [1]
