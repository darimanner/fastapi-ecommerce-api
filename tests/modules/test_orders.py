from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid7

from httpx import AsyncClient, Response
from prometheus_client import REGISTRY
import pytest
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from ecommerce.config.settings import settings
from ecommerce.modules.orders.models import Order, OrderStatus
from ecommerce.modules.orders.service import OrderService
from ecommerce.modules.products.models import ProductVariant
from ecommerce.uow import AppUnitOfWork
from tests.modules.catalog import ADMIN_PRODUCTS, Json, act_as, post, variant

ORDERS = "/api/v1/orders"
ADMIN_ORDERS = "/api/v1/admin/orders"
CART = "/api/v1/cart"
VARIANTS = "/api/v1/admin/variants"
ADMIN = UUID(int=0)


async def fill(client: AsyncClient, variant_id: str, quantity: int = 1) -> None:
    body = {"variant_id": variant_id, "quantity": quantity}
    response = await client.post(f"{CART}/items", json=body)
    assert response.status_code == 200, response.text


async def checkout(client: AsyncClient) -> Any:
    response = await client.post(ORDERS)
    assert response.status_code == 201, response.text
    return response.json()


def counter(name: str) -> float:
    return REGISTRY.get_sample_value(name) or 0.0


async def stock(session: AsyncSession, variant_id: str) -> int | None:
    stmt = select(ProductVariant.stock).where(ProductVariant.id == UUID(variant_id))
    return await session.scalar(stmt)


async def set_status(client: AsyncClient, order_id: str, target: str) -> Response:
    return await client.patch(f"{ADMIN_ORDERS}/{order_id}", json={"status": target})


async def advance(client: AsyncClient, order_id: str, *targets: str) -> None:
    """Admin walks the order through the given statuses, each one must succeed."""
    act_as(client, ADMIN, "admin")
    for target in targets:
        response = await set_status(client, order_id, target)
        assert response.status_code == 200, response.text


@pytest.fixture
async def boot(client: AsyncClient, product: Json, shoe: Json) -> Json:
    # Created after `shoe`, so its id sorts later and `shoe` is reserved first.
    created = await post(
        client,
        f"{ADMIN_PRODUCTS}/{product['id']}/variants",
        [variant("TR-43", price=2500, size="43")],
    )
    first: Json = created[0]
    return first


@pytest.fixture
async def placed(client: AsyncClient, shoe: Json, customer: UUID) -> Json:
    """A pending order of 2 units of `shoe` (stock 5 -> 3), placed by `customer`."""
    await fill(client, shoe["id"], 2)
    order: Json = await checkout(client)
    return order


async def test_checkout_snapshots_the_cart(
    client: AsyncClient,
    db_session: AsyncSession,
    shoe: Json,
    boot: Json,
    customer: UUID,
) -> None:
    await fill(client, shoe["id"], 2)
    await fill(client, boot["id"])

    order = await checkout(client)

    assert order["status"] == "pending"
    assert order["total"] == 4500
    assert order["currency"] == "USD"
    expires_in = datetime.fromisoformat(order["expires_at"]) - datetime.now(UTC)
    assert timedelta(minutes=14) < expires_in <= timedelta(minutes=15)
    items = sorted(order["items"], key=lambda item: item["sku"])
    assert items == [
        {
            "variant_id": shoe["id"],
            "sku": "TR-42",
            "product_name": "Trail Runner",
            "unit_price": 1000,
            "quantity": 2,
            "line_total": 2000,
        },
        {
            "variant_id": boot["id"],
            "sku": "TR-43",
            "product_name": "Trail Runner",
            "unit_price": 2500,
            "quantity": 1,
            "line_total": 2500,
        },
    ]
    assert await stock(db_session, shoe["id"]) == 3
    assert await stock(db_session, boot["id"]) == 4
    assert (await client.get(CART)).json()["items"] == []


async def test_price_change_does_not_touch_the_order(
    client: AsyncClient, shoe: Json, customer: UUID
) -> None:
    await fill(client, shoe["id"])
    order = await checkout(client)
    act_as(client, ADMIN, "admin")
    patched = await client.patch(f"{VARIANTS}/{shoe['id']}", json={"price": 9999})
    assert patched.status_code == 200, patched.text
    act_as(client, customer, "customer")

    fetched = (await client.get(f"{ORDERS}/{order['id']}")).json()

    assert fetched["total"] == 1000
    assert fetched["items"][0]["unit_price"] == 1000


async def test_get_and_list(client: AsyncClient, shoe: Json, customer: UUID) -> None:
    await fill(client, shoe["id"])
    order = await checkout(client)

    fetched = await client.get(f"{ORDERS}/{order['id']}")
    listed = (await client.get(ORDERS)).json()

    assert fetched.status_code == 200
    assert fetched.json() == order
    assert listed["next_cursor"] is None
    (summary,) = listed["items"]
    assert summary == {k: v for k, v in order.items() if k != "items"}


async def test_list_is_keyset_paginated_newest_first(
    client: AsyncClient, shoe: Json, customer: UUID
) -> None:
    await fill(client, shoe["id"])
    first = await checkout(client)
    await fill(client, shoe["id"])
    second = await checkout(client)

    page_one = (await client.get(ORDERS, params={"limit": 1})).json()
    page_two = (
        await client.get(ORDERS, params={"limit": 1, "cursor": page_one["next_cursor"]})
    ).json()

    assert [o["id"] for o in page_one["items"]] == [second["id"]]
    assert page_one["next_cursor"] is not None
    assert [o["id"] for o in page_two["items"]] == [first["id"]]
    assert page_two["next_cursor"] is None


async def test_bad_cursor_is_422(client: AsyncClient, customer: UUID) -> None:
    response = await client.get(ORDERS, params={"cursor": "not-a-cursor"})

    assert response.status_code == 422


async def test_empty_cart_is_409(client: AsyncClient, shoe: Json, customer: UUID) -> None:
    no_cart = await client.post(ORDERS)
    await fill(client, shoe["id"])
    await client.delete(CART)
    emptied = await client.post(ORDERS)

    assert no_cart.status_code == emptied.status_code == 409
    assert no_cart.json()["detail"] == emptied.json()["detail"] == "Cart is empty"


async def test_short_line_is_409_and_rolls_everything_back(
    client: AsyncClient,
    db_session: AsyncSession,
    shoe: Json,
    boot: Json,
    customer: UUID,
) -> None:
    await fill(client, shoe["id"])
    await fill(client, boot["id"])
    act_as(client, ADMIN, "admin")
    patched = await client.patch(f"{VARIANTS}/{boot['id']}", json={"stock": 0})
    assert patched.status_code == 200, patched.text
    act_as(client, customer, "customer")

    response = await client.post(ORDERS)

    assert response.status_code == 409
    assert response.json()["detail"] == "Some items are unavailable"
    assert response.json()["unavailable"] == [boot["id"]]
    assert await stock(db_session, shoe["id"]) == 5
    assert len((await client.get(CART)).json()["items"]) == 2
    assert (await client.get(ORDERS)).json()["items"] == []


async def test_every_short_line_is_listed(
    client: AsyncClient, shoe: Json, boot: Json, customer: UUID
) -> None:
    await fill(client, shoe["id"])
    await fill(client, boot["id"])
    act_as(client, ADMIN, "admin")
    for item in (shoe, boot):
        patched = await client.patch(f"{VARIANTS}/{item['id']}", json={"stock": 0})
        assert patched.status_code == 200, patched.text
    act_as(client, customer, "customer")

    response = await client.post(ORDERS)

    assert response.status_code == 409
    assert response.json()["unavailable"] == [shoe["id"], boot["id"]]


async def test_inactive_product_is_409_and_untouched(
    client: AsyncClient,
    db_session: AsyncSession,
    product: Json,
    shoe: Json,
    customer: UUID,
) -> None:
    await fill(client, shoe["id"])
    act_as(client, ADMIN, "admin")
    patched = await client.patch(
        f"/api/v1/admin/products/{product['id']}", json={"is_active": False}
    )
    assert patched.status_code == 200, patched.text
    act_as(client, customer, "customer")

    response = await client.post(ORDERS)

    assert response.status_code == 409
    assert response.json()["unavailable"] == [shoe["id"]]
    assert await stock(db_session, shoe["id"]) == 5
    assert len((await client.get(CART)).json()["items"]) == 1


async def test_checkout_counts_an_order_and_no_failure(
    client: AsyncClient, shoe: Json, customer: UUID
) -> None:
    orders = counter("orders_created_total")
    failures = counter("stock_reservation_failures_total")
    await fill(client, shoe["id"])

    await checkout(client)

    assert counter("orders_created_total") == orders + 1
    assert counter("stock_reservation_failures_total") == failures


async def test_rejected_checkout_counts_one_failure_and_no_order(
    client: AsyncClient, shoe: Json, boot: Json, customer: UUID
) -> None:
    await fill(client, shoe["id"])
    await fill(client, boot["id"])
    act_as(client, ADMIN, "admin")
    for item in (shoe, boot):
        patched = await client.patch(f"{VARIANTS}/{item['id']}", json={"stock": 0})
        assert patched.status_code == 200, patched.text
    act_as(client, customer, "customer")
    orders = counter("orders_created_total")
    failures = counter("stock_reservation_failures_total")

    response = await client.post(ORDERS)

    assert response.status_code == 409
    assert len(response.json()["unavailable"]) == 2
    assert counter("orders_created_total") == orders
    assert counter("stock_reservation_failures_total") == failures + 1


async def test_other_customers_order_is_404(
    client: AsyncClient, shoe: Json, customer: UUID
) -> None:
    await fill(client, shoe["id"])
    order = await checkout(client)
    body = {"email": f"{uuid7()}@example.com", "password": "correct horse"}
    other = UUID((await client.post("/api/v1/auth/register", json=body)).json()["id"])
    act_as(client, other, "customer")

    response = await client.get(f"{ORDERS}/{order['id']}")

    assert response.status_code == 404
    assert (await client.get(ORDERS)).json()["items"] == []


async def test_unknown_order_is_404(client: AsyncClient, customer: UUID) -> None:
    response = await client.get(f"{ORDERS}/{uuid7()}")

    assert response.status_code == 404
    assert response.json()["detail"] == "Order not found"


async def test_ordered_variant_and_product_cannot_be_deleted(
    client: AsyncClient,
    db_session: AsyncSession,
    product: Json,
    shoe: Json,
    customer: UUID,
) -> None:
    await fill(client, shoe["id"])
    order = await checkout(client)
    act_as(client, ADMIN, "admin")

    variant_response = await client.delete(f"{VARIANTS}/{shoe['id']}")
    product_response = await client.delete(f"{ADMIN_PRODUCTS}/{product['id']}")

    assert variant_response.status_code == 409, variant_response.text
    assert variant_response.headers["content-type"].startswith("application/problem+json")
    assert product_response.status_code == 409, product_response.text
    assert product_response.headers["content-type"].startswith("application/problem+json")
    assert await stock(db_session, shoe["id"]) == 4
    act_as(client, customer, "customer")
    assert (await client.get(f"{ORDERS}/{order['id']}")).status_code == 200


async def test_reservation_ttl_is_configurable(
    client: AsyncClient, shoe: Json, customer: UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings.orders, "reservation_ttl", timedelta(hours=2))
    await fill(client, shoe["id"])

    order = await checkout(client)

    expires_in = datetime.fromisoformat(order["expires_at"]) - datetime.now(UTC)
    assert timedelta(hours=1, minutes=59) < expires_in <= timedelta(hours=2)


async def test_no_token_is_401(client: AsyncClient) -> None:
    assert (await client.post(ORDERS)).status_code == 401
    assert (await client.get(ORDERS)).status_code == 401
    assert (await client.get(f"{ORDERS}/{uuid7()}")).status_code == 401


async def test_customer_cancels_a_pending_order_and_stock_returns(
    client: AsyncClient, db_session: AsyncSession, shoe: Json, placed: Json
) -> None:
    response = await client.post(f"{ORDERS}/{placed['id']}/cancel")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "cancelled"
    assert body["items"] == placed["items"]
    assert await stock(db_session, shoe["id"]) == 5

    again = await client.post(f"{ORDERS}/{placed['id']}/cancel")

    assert again.status_code == 409
    assert again.json()["detail"] == "Cannot change status from cancelled to cancelled"
    assert again.json()["current_status"] == "cancelled"
    assert again.json()["status"] == 409
    assert await stock(db_session, shoe["id"]) == 5


async def test_admin_moves_an_order_through_fulfilment(
    client: AsyncClient,
    db_session: AsyncSession,
    shoe: Json,
    placed: Json,
    customer: UUID,
) -> None:
    act_as(client, ADMIN, "admin")

    for target in ("paid", "shipped", "delivered"):
        response = await set_status(client, placed["id"], target)

        assert response.status_code == 200, response.text
        body = response.json()
        assert body["status"] == target
        assert body["user_id"] == str(customer)
        assert body["items"] == placed["items"]
        assert await stock(db_session, shoe["id"]) == 3
    act_as(client, customer, "customer")
    assert (await client.get(f"{ORDERS}/{placed['id']}")).json()["status"] == "delivered"


@pytest.mark.parametrize(
    ("path", "target"),
    [
        ((), "shipped"),
        ((), "delivered"),
        ((), "pending"),
        (("paid",), "paid"),
        (("paid", "shipped"), "cancelled"),
        (("paid", "shipped", "delivered"), "cancelled"),
        (("cancelled",), "paid"),
    ],
)
async def test_illegal_transition_is_409_and_changes_nothing(
    client: AsyncClient,
    db_session: AsyncSession,
    placed: Json,
    path: tuple[str, ...],
    target: str,
) -> None:
    await advance(client, placed["id"], *path)
    current = path[-1] if path else "pending"
    variant_id = placed["items"][0]["variant_id"]
    stock_before = await stock(db_session, variant_id)

    response = await set_status(client, placed["id"], target)

    assert response.status_code == 409
    assert response.json()["detail"] == f"Cannot change status from {current} to {target}"
    assert response.json()["current_status"] == current
    assert (await client.get(f"{ADMIN_ORDERS}/{placed['id']}")).json()[
        "status"
    ] == current
    assert await stock(db_session, variant_id) == stock_before


async def test_admin_cancel_of_a_paid_order_restocks(
    client: AsyncClient, db_session: AsyncSession, shoe: Json, placed: Json
) -> None:
    await advance(client, placed["id"], "paid")

    response = await set_status(client, placed["id"], "cancelled")

    assert response.status_code == 200, response.text
    assert response.json()["status"] == "cancelled"
    assert await stock(db_session, shoe["id"]) == 5


async def test_cancel_of_a_shipped_order_is_409_and_restocks_nothing(
    client: AsyncClient, db_session: AsyncSession, shoe: Json, placed: Json
) -> None:
    await advance(client, placed["id"], "paid", "shipped")

    response = await set_status(client, placed["id"], "cancelled")

    assert response.status_code == 409
    assert response.json()["current_status"] == "shipped"
    assert await stock(db_session, shoe["id"]) == 3


async def test_customer_cancel_of_a_paid_order_is_409(
    client: AsyncClient,
    db_session: AsyncSession,
    shoe: Json,
    placed: Json,
    customer: UUID,
) -> None:
    await advance(client, placed["id"], "paid")
    act_as(client, customer, "customer")

    response = await client.post(f"{ORDERS}/{placed['id']}/cancel")

    assert response.status_code == 409
    assert response.json()["detail"] == "Cannot change status from paid to cancelled"
    assert response.json()["current_status"] == "paid"
    assert await stock(db_session, shoe["id"]) == 3


async def test_other_customers_cancel_is_404_and_changes_nothing(
    client: AsyncClient,
    db_session: AsyncSession,
    shoe: Json,
    placed: Json,
    customer: UUID,
) -> None:
    body = {"email": f"{uuid7()}@example.com", "password": "correct horse"}
    other = UUID((await client.post("/api/v1/auth/register", json=body)).json()["id"])
    act_as(client, other, "customer")

    response = await client.post(f"{ORDERS}/{placed['id']}/cancel")
    unknown = await client.post(f"{ORDERS}/{uuid7()}/cancel")

    assert response.status_code == unknown.status_code == 404
    assert response.json()["detail"] == "Order not found"
    assert await stock(db_session, shoe["id"]) == 3
    act_as(client, customer, "customer")
    assert (await client.get(f"{ORDERS}/{placed['id']}")).json()["status"] == "pending"


async def test_customer_token_is_403_on_every_admin_order_route(
    client: AsyncClient, placed: Json, customer: UUID
) -> None:
    url = f"{ADMIN_ORDERS}/{placed['id']}"

    responses = [
        await client.get(ADMIN_ORDERS),
        await client.get(url),
        await client.patch(url, json={"status": "paid"}),
    ]

    assert [r.status_code for r in responses] == [403, 403, 403]
    assert all(r.json()["missing"] == ["orders:write"] for r in responses)
    assert (await client.get(f"{ORDERS}/{placed['id']}")).json()["status"] == "pending"


async def test_admin_lists_every_users_orders_with_a_status_filter(
    client: AsyncClient, shoe: Json, customer: UUID
) -> None:
    await fill(client, shoe["id"])
    first = await checkout(client)
    await fill(client, shoe["id"])
    second = await checkout(client)
    body = {"email": f"{uuid7()}@example.com", "password": "correct horse"}
    other = UUID((await client.post("/api/v1/auth/register", json=body)).json()["id"])
    act_as(client, other, "customer")
    await fill(client, shoe["id"])
    third = await checkout(client)
    await advance(client, second["id"], "paid")

    everything = (await client.get(ADMIN_ORDERS)).json()
    paid = (await client.get(ADMIN_ORDERS, params={"status": "paid"})).json()
    page_one = (await client.get(ADMIN_ORDERS, params={"limit": 2})).json()
    page_two = (
        await client.get(
            ADMIN_ORDERS, params={"limit": 2, "cursor": page_one["next_cursor"]}
        )
    ).json()

    assert [o["id"] for o in everything["items"]] == [
        third["id"],
        second["id"],
        first["id"],
    ]
    assert [o["user_id"] for o in everything["items"]] == [str(other)] + [
        str(customer)
    ] * 2
    assert "items" not in everything["items"][0]
    assert [o["id"] for o in paid["items"]] == [second["id"]]
    assert paid["next_cursor"] is None
    assert [o["id"] for o in page_one["items"]] == [third["id"], second["id"]]
    assert page_one["next_cursor"] is not None
    assert [o["id"] for o in page_two["items"]] == [first["id"]]
    assert page_two["next_cursor"] is None


async def test_admin_list_rejects_an_unknown_status(client: AsyncClient) -> None:
    act_as(client, ADMIN, "admin")

    assert (await client.get(ADMIN_ORDERS, params={"status": "lost"})).status_code == 422
    assert (await client.get(ADMIN_ORDERS, params={"cursor": "nope"})).status_code == 422


async def test_admin_reads_any_order_and_unknown_is_404(
    client: AsyncClient, placed: Json
) -> None:
    act_as(client, ADMIN, "admin")

    found = await client.get(f"{ADMIN_ORDERS}/{placed['id']}")
    missing = await client.get(f"{ADMIN_ORDERS}/{uuid7()}")
    patched = await set_status(client, str(uuid7()), "paid")
    bogus = await set_status(client, placed["id"], "lost")

    assert found.status_code == 200
    assert found.json() == placed
    assert missing.status_code == patched.status_code == 404
    assert missing.json()["detail"] == "Order not found"
    assert bogus.status_code == 422


async def make_overdue(session: AsyncSession, order_id: str, hours: int = 1) -> None:
    stmt = (
        update(Order)
        .where(Order.id == UUID(order_id))
        .values(expires_at=datetime.now(UTC) - timedelta(hours=hours))
    )
    await session.execute(stmt)


async def order_status(session: AsyncSession, order_id: str) -> OrderStatus | None:
    return await session.scalar(select(Order.status).where(Order.id == UUID(order_id)))


def order_service(
    session_factory: async_sessionmaker[AsyncSession],
) -> OrderService:
    return OrderService(AppUnitOfWork(session_factory))


async def test_expire_cancels_an_overdue_order_once_and_restocks(
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    shoe: Json,
    placed: Json,
) -> None:
    await make_overdue(db_session, placed["id"])
    service = order_service(session_factory)

    assert await service.expire(UUID(placed["id"])) is True
    assert await order_status(db_session, placed["id"]) == OrderStatus.CANCELLED
    assert await stock(db_session, shoe["id"]) == 5
    assert await service.expire(UUID(placed["id"])) is False
    assert await stock(db_session, shoe["id"]) == 5


async def test_expire_leaves_a_paid_order_alone(
    client: AsyncClient,
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    shoe: Json,
    placed: Json,
) -> None:
    await advance(client, placed["id"], "paid")
    await make_overdue(db_session, placed["id"])

    assert await order_service(session_factory).expire(UUID(placed["id"])) is False
    assert await order_status(db_session, placed["id"]) == OrderStatus.PAID
    assert await stock(db_session, shoe["id"]) == 3


async def test_overdue_lists_the_oldest_pending_up_to_the_limit(
    client: AsyncClient,
    db_session: AsyncSession,
    session_factory: async_sessionmaker[AsyncSession],
    shoe: Json,
    placed: Json,
) -> None:
    await fill(client, shoe["id"])
    second = await checkout(client)
    await fill(client, shoe["id"])
    fresh = await checkout(client)
    await make_overdue(db_session, placed["id"], hours=2)
    await make_overdue(db_session, second["id"], hours=1)
    service = order_service(session_factory)
    now = datetime.now(UTC)

    assert await service.overdue(now) == [UUID(placed["id"]), UUID(second["id"])]
    assert await service.overdue(now, 1) == [UUID(placed["id"])]
    assert UUID(fresh["id"]) not in await service.overdue(now)
