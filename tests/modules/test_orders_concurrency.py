import asyncio
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid7

import pytest
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from ecommerce.core.exceptions.base import ConflictError
from ecommerce.core.exceptions.db import map_transient_error
from ecommerce.modules.auth.models import User
from ecommerce.modules.cart.models import Cart, CartItem
from ecommerce.modules.cart.schemas import CartItemAdd
from ecommerce.modules.cart.service import CartService
from ecommerce.modules.categories.models import Category
from ecommerce.modules.orders.models import Order, OrderItem, OrderStatus
from ecommerce.modules.orders.repository import OrderRepository
from ecommerce.modules.orders.service import OrderService
from ecommerce.modules.products.models import Product, ProductVariant
from ecommerce.uow import AppUnitOfWork
from tests.locks import wait_until_blocked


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

    async def order_status(self, order_id: UUID) -> OrderStatus | None:
        async with self.factory() as session:
            stmt = select(Order.status).where(Order.id == order_id)
            return await session.scalar(stmt)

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


async def pending_order(shop: Shop) -> tuple[UUID, UUID, UUID]:
    """A committed pending order of 2 units from stock 5: (variant, user, order)."""
    variant_id = await shop.add_variant(stock=5)
    user = await shop.add_user(variant_id, 2)
    order = await shop.service().checkout(user)
    assert await shop.stock(variant_id) == 3
    return variant_id, user, order.id


async def test_cancel_racing_mark_paid_has_one_winner(shop: Shop) -> None:
    variant_id, user, order_id = await pending_order(shop)

    async with asyncio.timeout(30):
        results = await asyncio.gather(
            shop.service().cancel(user, order_id),
            shop.service().change_status(order_id, OrderStatus.PAID),
            return_exceptions=True,
        )

    cancel, paid = results
    assert isinstance(cancel, BaseException) != isinstance(paid, BaseException)
    if isinstance(cancel, BaseException):
        assert isinstance(cancel, ConflictError)
        assert cancel.extra["current_status"] == OrderStatus.PAID
        assert await shop.order_status(order_id) == OrderStatus.PAID
        assert await shop.stock(variant_id) == 3
    else:
        assert isinstance(paid, ConflictError)
        assert paid.extra["current_status"] == OrderStatus.CANCELLED
        assert await shop.order_status(order_id) == OrderStatus.CANCELLED
        assert await shop.stock(variant_id) == 5


async def overdue_order(shop: Shop) -> tuple[UUID, UUID, UUID]:
    """A `pending_order` whose reservation expired an hour ago."""
    variant_id, user, order_id = await pending_order(shop)
    async with shop.factory.begin() as session:
        await session.execute(
            update(Order)
            .where(Order.id == order_id)
            .values(expires_at=datetime.now(UTC) - timedelta(hours=1))
        )
    return variant_id, user, order_id


async def test_expire_racing_mark_paid_has_one_winner(shop: Shop) -> None:
    variant_id, _, order_id = await overdue_order(shop)

    async with asyncio.timeout(30):
        expired, paid = await asyncio.gather(
            shop.service().expire(order_id),
            shop.service().change_status(order_id, OrderStatus.PAID),
            return_exceptions=True,
        )

    assert isinstance(expired, bool)
    if expired:
        assert isinstance(paid, ConflictError)
        assert paid.extra["current_status"] == OrderStatus.CANCELLED
        assert await shop.order_status(order_id) == OrderStatus.CANCELLED
        assert await shop.stock(variant_id) == 5
    else:
        assert not isinstance(paid, BaseException)
        assert await shop.order_status(order_id) == OrderStatus.PAID
        assert await shop.stock(variant_id) == 3


async def test_expire_racing_a_customer_cancel_restocks_once(shop: Shop) -> None:
    variant_id, user, order_id = await overdue_order(shop)

    async with asyncio.timeout(30):
        expired, cancel = await asyncio.gather(
            shop.service().expire(order_id),
            shop.service().cancel(user, order_id),
            return_exceptions=True,
        )

    assert isinstance(expired, bool)
    # Exactly one of the two cancelled it.
    assert expired == isinstance(cancel, ConflictError)
    assert await shop.order_status(order_id) == OrderStatus.CANCELLED
    assert await shop.stock(variant_id) == 5


async def test_two_cancels_restock_exactly_once(shop: Shop) -> None:
    variant_id, user, order_id = await pending_order(shop)

    async with asyncio.timeout(30):
        results = await asyncio.gather(
            shop.service().cancel(user, order_id),
            shop.service().change_status(order_id, OrderStatus.CANCELLED),
            return_exceptions=True,
        )

    errors = [r for r in results if isinstance(r, BaseException)]
    assert len(errors) == 1
    assert isinstance(errors[0], ConflictError)
    assert errors[0].extra["current_status"] == OrderStatus.CANCELLED
    assert await shop.order_status(order_id) == OrderStatus.CANCELLED
    assert await shop.stock(variant_id) == 5
