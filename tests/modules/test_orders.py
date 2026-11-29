import asyncio
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid7

from httpx import AsyncClient
import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from ecommerce.config.settings import settings
from ecommerce.core.exceptions.base import ConflictError
from ecommerce.core.exceptions.db import map_transient_error
from ecommerce.modules.auth.models import User
from ecommerce.modules.cart.models import Cart, CartItem
from ecommerce.modules.cart.schemas import CartItemAdd
from ecommerce.modules.cart.service import CartService
from ecommerce.modules.categories.models import Category
from ecommerce.modules.orders.models import Order, OrderItem
from ecommerce.modules.orders.repository import OrderRepository
from ecommerce.modules.orders.service import OrderService
from ecommerce.modules.products.models import Product, ProductVariant
from ecommerce.uow import AppUnitOfWork
from tests.locks import wait_until_blocked
from tests.modules.catalog import ADMIN_PRODUCTS, Json, act_as, post, variant

ORDERS = "/api/v1/orders"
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


async def stock(session: AsyncSession, variant_id: str) -> int | None:
    stmt = select(ProductVariant.stock).where(ProductVariant.id == UUID(variant_id))
    return await session.scalar(stmt)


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


class Shop:
    """Rows committed for real; `cleanup` deletes them in FK order."""

    def __init__(self, factory: async_sessionmaker[AsyncSession]) -> None:
        self.factory = factory
        self.category_id = uuid7()
        self.product_id = uuid7()
        self.user_ids: list[UUID] = []

    def service(self) -> OrderService:
        return OrderService(AppUnitOfWork(self.factory))

    async def create_catalog(self) -> None:
        async with self.factory.begin() as session:
            session.add(Category(id=self.category_id, name="c", slug=f"c-{uuid7()}"))
            await session.flush()
            session.add(
                Product(
                    id=self.product_id,
                    name="p",
                    slug=f"p-{self.product_id}",
                    category_id=self.category_id,
                )
            )

    async def add_variant(self, stock: int) -> UUID:
        variant_id = uuid7()
        async with self.factory.begin() as session:
            session.add(
                ProductVariant(
                    id=variant_id,
                    product_id=self.product_id,
                    sku=f"sku-{variant_id}",
                    price=100,
                    stock=stock,
                    options={"id": str(variant_id)},
                )
            )
        return variant_id

    async def add_user(self, variant_id: UUID, quantity: int) -> UUID:
        """A user whose cart holds `quantity` of the variant."""
        user_id, cart_id = uuid7(), uuid7()
        self.user_ids.append(user_id)
        async with self.factory.begin() as session:
            session.add(
                User(
                    id=user_id,
                    email=f"{user_id}@example.com",
                    password_hash="x",  # noqa: S106  test fixture value
                )
            )
            await session.flush()
            session.add(Cart(id=cart_id, user_id=user_id))
            await session.flush()
            session.add(
                CartItem(cart_id=cart_id, variant_id=variant_id, quantity=quantity)
            )
        return user_id

    async def stock(self, variant_id: UUID) -> int | None:
        async with self.factory() as session:
            stmt = select(ProductVariant.stock).where(ProductVariant.id == variant_id)
            return await session.scalar(stmt)

    async def order_count(self, user_ids: Sequence[UUID]) -> int:
        async with self.factory() as session:
            stmt = (
                select(func.count()).select_from(Order).where(Order.user_id.in_(user_ids))
            )
            return await session.scalar(stmt) or 0

    async def quantity(self, model: type[CartItem | OrderItem], user_id: UUID) -> int:
        """Total quantity in the user's cart items or order items."""
        async with self.factory() as session:
            if model is CartItem:
                stmt = (
                    select(func.coalesce(func.sum(CartItem.quantity), 0))
                    .join(Cart, Cart.id == CartItem.cart_id)
                    .where(Cart.user_id == user_id)
                )
            else:
                stmt = (
                    select(func.coalesce(func.sum(OrderItem.quantity), 0))
                    .join(Order, Order.id == OrderItem.order_id)
                    .where(Order.user_id == user_id)
                )
            return await session.scalar(stmt) or 0

    async def cleanup(self) -> None:
        async with self.factory.begin() as session:
            await session.execute(delete(Order).where(Order.user_id.in_(self.user_ids)))
            await session.execute(delete(User).where(User.id.in_(self.user_ids)))
            await session.execute(delete(Product).where(Product.id == self.product_id))
            await session.execute(delete(Category).where(Category.id == self.category_id))


@pytest.fixture
async def shop(engine: AsyncEngine) -> AsyncIterator[Shop]:
    # Real commits on separate connections: the savepoint fixtures share one.
    data = Shop(async_sessionmaker(engine, expire_on_commit=False))
    try:
        await data.create_catalog()
        yield data
    finally:
        await data.cleanup()


async def test_last_unit_goes_to_exactly_one_checkout(shop: Shop) -> None:
    variant_id = await shop.add_variant(stock=1)
    users = [await shop.add_user(variant_id, 1) for _ in range(10)]

    results = await asyncio.gather(
        *(shop.service().checkout(user) for user in users), return_exceptions=True
    )

    errors = [r for r in results if isinstance(r, BaseException)]
    assert len(results) - len(errors) == 1
    assert len(errors) == 9
    for error in errors:
        assert isinstance(error, ConflictError)
        assert error.extra["unavailable"] == [str(variant_id)]
    assert await shop.stock(variant_id) == 0
    assert await shop.order_count(users) == 1


async def test_double_checkout_of_one_cart_makes_one_order(shop: Shop) -> None:
    variant_id = await shop.add_variant(stock=10)
    user = await shop.add_user(variant_id, 2)

    results = await asyncio.gather(
        shop.service().checkout(user),
        shop.service().checkout(user),
        return_exceptions=True,
    )

    errors = [r for r in results if isinstance(r, BaseException)]
    assert len(errors) == 1
    assert isinstance(errors[0], ConflictError)
    assert errors[0].detail == "Cart is empty"
    assert await shop.stock(variant_id) == 8
    assert await shop.order_count([user]) == 1


async def test_checkout_racing_an_add_does_not_deadlock(shop: Shop) -> None:
    # Both take the carts row first, then the line; the wrong order would deadlock.
    for _ in range(5):
        variant_id = await shop.add_variant(stock=10)
        user = await shop.add_user(variant_id, 1)
        payload = CartItemAdd(variant_id=variant_id, quantity=1)

        results = await asyncio.gather(
            shop.service().checkout(user),
            CartService(AppUnitOfWork(shop.factory)).add(user, payload),
            return_exceptions=True,
        )

        errors = [r for r in results if isinstance(r, BaseException)]
        assert all(isinstance(error, ConflictError) for error in errors)
        ordered = await shop.quantity(OrderItem, user)
        in_cart = await shop.quantity(CartItem, user)
        added = not isinstance(results[1], BaseException)
        # Every unit is either ordered or still in the cart, never lost or doubled.
        assert ordered + in_cart == (2 if added else 1)
        assert await shop.stock(variant_id) == 10 - ordered


async def checkout_against_variant_delete(
    shop: Shop, monkeypatch: pytest.MonkeyPatch, variant_id: UUID, user: UUID
) -> Sequence[Any]:
    """Checkout result, then the delete's, with the delete blocked on the cart lines."""
    original = OrderRepository.reserve
    cart_locked, delete_blocked = asyncio.Event(), asyncio.Event()

    async def reserve_once_delete_waits(
        self: OrderRepository, vid: UUID, quantity: int
    ) -> bool:
        # The checkout holds the cart lines here; the delete then locks the variant and
        # waits on the cascade, so this reserve closes the cycle.
        cart_locked.set()
        await delete_blocked.wait()
        return await original(self, vid, quantity)

    async def delete_variant() -> None:
        await cart_locked.wait()
        async with shop.factory.begin() as session:
            await session.execute(
                delete(ProductVariant).where(ProductVariant.id == variant_id)
            )

    monkeypatch.setattr(OrderRepository, "reserve", reserve_once_delete_waits)
    async with asyncio.timeout(30):
        checkout = asyncio.create_task(shop.service().checkout(user))
        deleter = asyncio.create_task(delete_variant())
        await cart_locked.wait()
        async with shop.factory() as probe:
            await wait_until_blocked(probe)
        delete_blocked.set()
        return await asyncio.gather(checkout, deleter, return_exceptions=True)


async def test_variant_delete_racing_a_checkout_is_a_retryable_409(
    shop: Shop, monkeypatch: pytest.MonkeyPatch
) -> None:
    variant_id = await shop.add_variant(stock=5)
    user = await shop.add_user(variant_id, 1)

    results = await checkout_against_variant_delete(shop, monkeypatch, variant_id, user)

    errors = [r for r in results if isinstance(r, BaseException)]
    assert len(errors) == 1
    assert isinstance(errors[0], DBAPIError)
    mapped = map_transient_error(errors[0])
    assert mapped is not None
    assert mapped.status_code == 409
    ordered = await shop.quantity(OrderItem, user)
    assert await shop.quantity(CartItem, user) == 0
    if isinstance(results[0], BaseException):
        # The checkout was the victim: the delete went through and nothing was ordered.
        assert await shop.stock(variant_id) is None
        assert ordered == 0
    else:
        # The delete was the victim: the order stands and the stock was taken once.
        assert await shop.stock(variant_id) == 4
        assert ordered == 1
