from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid7

import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from ecommerce.modules.auth.models import User
from ecommerce.modules.brands.models import Brand
from ecommerce.modules.cart.models import Cart, CartItem
from ecommerce.modules.categories.models import Category
from ecommerce.modules.orders.models import OrderStatus
from ecommerce.modules.orders.repository import CartLine, OrderRepository
from ecommerce.modules.products.models import Product, ProductVariant


async def _user(session: AsyncSession) -> UUID:
    user = User(email=f"{uuid7()}@example.com", password_hash="x")  # noqa: S106
    session.add(user)
    await session.flush()
    return user.id


async def _variant(
    session: AsyncSession, *, price: int = 1500, stock: int = 10, active: bool = True
) -> ProductVariant:
    suffix = uuid7().hex
    category = Category(name="c", slug=f"c-{suffix}")
    brand = Brand(name="b", slug=f"b-{suffix}")
    session.add_all([category, brand])
    await session.flush()
    product = Product(
        name=f"Shirt {suffix[-6:]}",
        slug=f"p-{suffix}",
        category_id=category.id,
        brand_id=brand.id,
        is_active=active,
    )
    session.add(product)
    await session.flush()
    variant = ProductVariant(
        product_id=product.id, sku=f"sku-{suffix}", price=price, stock=stock
    )
    session.add(variant)
    await session.flush()
    return variant


async def _stock(session: AsyncSession, variant_id: UUID) -> int | None:
    stmt = select(ProductVariant.stock).where(ProductVariant.id == variant_id)
    return await session.scalar(stmt)


def _line(variant: ProductVariant, quantity: int) -> CartLine:
    return CartLine(
        variant.id,
        quantity,
        variant.sku,
        f"Shirt {variant.sku[-6:]}",
        variant.price,
        True,
    )


def _expires() -> datetime:
    return datetime.now(UTC) + timedelta(minutes=15)


async def test_reserve_decrements_stock(db_session: AsyncSession) -> None:
    repo = OrderRepository(db_session)
    variant = await _variant(db_session, stock=5)

    assert await repo.reserve(variant.id, 3) is True
    assert await _stock(db_session, variant.id) == 2


async def test_reserve_refuses_more_than_stock(db_session: AsyncSession) -> None:
    repo = OrderRepository(db_session)
    variant = await _variant(db_session, stock=2)

    assert await repo.reserve(variant.id, 3) is False
    assert await _stock(db_session, variant.id) == 2


async def test_lock_cart_returns_lines_in_variant_order(db_session: AsyncSession) -> None:
    repo = OrderRepository(db_session)
    user_id = await _user(db_session)
    cart = Cart(user_id=user_id)
    db_session.add(cart)
    await db_session.flush()
    variants = [await _variant(db_session, price=100 * i) for i in range(1, 4)]
    # Insert out of variant order: the lines must come back sorted by variant id.
    for variant, quantity in zip(reversed(variants), (3, 2, 1), strict=True):
        db_session.add(
            CartItem(cart_id=cart.id, variant_id=variant.id, quantity=quantity)
        )
    await db_session.flush()

    cart_id, lines = await repo.lock_cart(user_id)

    ordered = sorted(variants, key=lambda v: v.id)
    assert cart_id == cart.id
    assert [line.variant_id for line in lines] == [v.id for v in ordered]
    by_id = {v.id: v for v in variants}
    first = lines[0]
    assert first.sku == by_id[first.variant_id].sku
    assert first.unit_price == by_id[first.variant_id].price
    assert first.product_name.startswith("Shirt ")
    assert first.is_active is True
    assert {line.variant_id: line.quantity for line in lines} == {
        variants[2].id: 3,
        variants[1].id: 2,
        variants[0].id: 1,
    }


async def test_lock_cart_without_cart_or_lines(db_session: AsyncSession) -> None:
    repo = OrderRepository(db_session)
    user_id = await _user(db_session)
    assert await repo.lock_cart(user_id) == (None, [])

    db_session.add(Cart(user_id=user_id))
    await db_session.flush()
    assert await repo.lock_cart(user_id) == (None, [])


async def test_lock_cart_reports_inactive_product(db_session: AsyncSession) -> None:
    repo = OrderRepository(db_session)
    user_id = await _user(db_session)
    cart = Cart(user_id=user_id)
    db_session.add(cart)
    await db_session.flush()
    variant = await _variant(db_session, active=False)
    db_session.add(CartItem(cart_id=cart.id, variant_id=variant.id, quantity=1))
    await db_session.flush()

    _, lines = await repo.lock_cart(user_id)

    assert [(line.variant_id, line.is_active) for line in lines] == [(variant.id, False)]


async def test_place_stores_total_items_and_status(db_session: AsyncSession) -> None:
    repo = OrderRepository(db_session)
    user_id = await _user(db_session)
    first = await _variant(db_session, price=1500)
    second = await _variant(db_session, price=250)
    lines = [_line(first, 2), _line(second, 3)]
    expires_at = _expires()

    order = await repo.place(user_id, lines, "USD", expires_at)

    assert order.status == "pending"
    assert order.total == 2 * 1500 + 3 * 250
    assert order.currency == "USD"
    assert order.user_id == user_id
    assert order.expires_at == expires_at
    assert [
        (i.variant_id, i.sku, i.product_name, i.unit_price, i.quantity)
        for i in order.items
    ] == [
        (line.variant_id, line.sku, line.product_name, line.unit_price, line.quantity)
        for line in lines
    ]
    assert OrderStatus.PENDING == order.status


async def test_place_total_can_exceed_int32(db_session: AsyncSession) -> None:
    repo = OrderRepository(db_session)
    variant = await _variant(db_session, price=2_000_000_000)

    order = await repo.place(
        await _user(db_session), [_line(variant, 3)], "USD", _expires()
    )

    assert order.total == 6_000_000_000


async def test_empty_cart_keeps_the_cart_row(db_session: AsyncSession) -> None:
    repo = OrderRepository(db_session)
    user_id = await _user(db_session)
    cart = Cart(user_id=user_id)
    db_session.add(cart)
    await db_session.flush()
    variant = await _variant(db_session)
    db_session.add(CartItem(cart_id=cart.id, variant_id=variant.id, quantity=1))
    await db_session.flush()

    await repo.empty_cart(cart.id)

    items = await db_session.scalar(
        select(func.count()).select_from(CartItem).where(CartItem.cart_id == cart.id)
    )
    assert items == 0
    assert await db_session.scalar(select(Cart.id).where(Cart.id == cart.id)) == cart.id


async def test_get_own_hides_other_users_orders(db_session: AsyncSession) -> None:
    repo = OrderRepository(db_session)
    user_id = await _user(db_session)
    variant = await _variant(db_session)
    order = await repo.place(user_id, [_line(variant, 1)], "USD", _expires())
    order_id = order.id
    db_session.expire_all()

    found = await repo.get_own(user_id, order_id)

    assert found is not None
    assert len(found.items) == 1
    assert await repo.get_own(await _user(db_session), order_id) is None


async def test_list_own_is_newest_first_with_keyset(db_session: AsyncSession) -> None:
    repo = OrderRepository(db_session)
    user_id = await _user(db_session)
    variant = await _variant(db_session)
    placed = [
        await repo.place(user_id, [_line(variant, 1)], "USD", _expires())
        for _ in range(3)
    ]
    other = await repo.place(
        await _user(db_session), [_line(variant, 1)], "USD", _expires()
    )
    newest_first = [o.id for o in reversed(placed)]

    page = await repo.list_own(user_id, None, 2)
    assert [o.id for o in page.items] == newest_first[:2]
    assert page.has_next is True

    rest = await repo.list_own(user_id, page.items[-1].id, 2)
    assert [o.id for o in rest.items] == newest_first[2:]
    assert rest.has_next is False
    assert other.id not in {o.id for o in (*page.items, *rest.items)}


async def test_ordered_variant_cannot_be_deleted(db_session: AsyncSession) -> None:
    repo = OrderRepository(db_session)
    variant = await _variant(db_session)
    await repo.place(await _user(db_session), [_line(variant, 1)], "USD", _expires())

    await db_session.delete(variant)
    with pytest.raises(IntegrityError):
        await db_session.flush()
