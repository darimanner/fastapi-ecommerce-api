from collections.abc import Collection, Sequence
from datetime import datetime
from typing import NamedTuple
from uuid import UUID

from sqlalchemy import (
    Boolean,
    DateTime,
    Integer,
    String,
    Uuid,
    column,
    delete,
    func,
    insert,
    literal_column,
    select,
    table,
    update,
)
from sqlalchemy.orm import selectinload

from ecommerce.infrastructure.repository import SQLAlchemyRepository
from ecommerce.interfaces.repository import Slice
from ecommerce.modules.orders.models import Order, OrderItem, OrderStatus

# Bare tables, so this module does not import the cart and products modules.
carts = table("carts", column("id", Uuid), column("user_id", Uuid))
cart_items = table(
    "cart_items",
    column("cart_id", Uuid),
    column("variant_id", Uuid),
    column("quantity", Integer),
)
variants = table(
    "product_variants",
    column("id", Uuid),
    column("product_id", Uuid),
    column("sku", String),
    column("price", Integer),
    column("stock", Integer),
    column("updated_at", DateTime(timezone=True)),
)
products = table(
    "products", column("id", Uuid), column("name", String), column("is_active", Boolean)
)


class CartLine(NamedTuple):
    variant_id: UUID
    quantity: int
    sku: str
    product_name: str
    unit_price: int
    is_active: bool


class OrderRepository(SQLAlchemyRepository[Order]):  # noqa: PLR0904  one method per query
    model = Order

    async def lock_cart(self, user_id: UUID) -> tuple[UUID | None, list[CartLine]]:
        # The carts row goes first, the same order as POST /cart/items (ensure, then the
        # line), so a checkout and an add cannot deadlock on each other.
        cart_id = await self.session.scalar(
            select(carts.c.id).where(carts.c.user_id == user_id).with_for_update()
        )
        if cart_id is None:
            return None, []
        # Locks only cart_items, never variants or products. Sorted by variant id so
        # the reservations that follow take their row locks in one global order.
        stmt = (
            select(
                cart_items.c.variant_id,
                cart_items.c.quantity,
                variants.c.sku,
                products.c.name,
                variants.c.price,
                products.c.is_active,
            )
            .select_from(cart_items)
            .join(variants, variants.c.id == cart_items.c.variant_id)
            .join(products, products.c.id == variants.c.product_id)
            .where(cart_items.c.cart_id == cart_id)
            .order_by(cart_items.c.variant_id)
            .with_for_update(of=cart_items)
        )
        lines = [CartLine(*row) for row in await self.session.execute(stmt)]
        return (cart_id, lines) if lines else (None, [])

    async def reserve(self, variant_id: UUID, quantity: int) -> bool:
        stmt = (
            update(variants)
            .where(variants.c.id == variant_id, variants.c.stock >= quantity)
            .values(stock=variants.c.stock - quantity, updated_at=func.now())
            .returning(variants.c.id)
        )
        return (await self.session.execute(stmt)).first() is not None

    async def place(
        self,
        user_id: UUID,
        lines: Sequence[CartLine],
        currency: str,
        expires_at: datetime,
    ) -> Order:
        order = Order(
            user_id=user_id,
            total=sum(line.unit_price * line.quantity for line in lines),
            currency=currency,
            expires_at=expires_at,
        )
        await self.add(order)
        await self.session.execute(
            insert(OrderItem),
            [
                {
                    "order_id": order.id,
                    "variant_id": line.variant_id,
                    "sku": line.sku,
                    "product_name": line.product_name,
                    "unit_price": line.unit_price,
                    "quantity": line.quantity,
                }
                for line in lines
            ],
        )
        # Reloads the order with its items and the server-set defaults.
        stmt = (
            select(Order)
            .where(Order.id == order.id)
            .options(selectinload(Order.items))
            .execution_options(populate_existing=True)
        )
        return (await self.session.scalars(stmt)).one()

    async def empty_cart(self, cart_id: UUID) -> None:
        await self.session.execute(
            delete(cart_items).where(cart_items.c.cart_id == cart_id)
        )

    async def change_status(
        self,
        order_id: UUID,
        target: OrderStatus,
        sources: Collection[OrderStatus],
        user_id: UUID | None = None,
    ) -> bool:
        stmt = (
            update(Order)
            .where(Order.id == order_id, Order.status.in_(sources))
            .values(status=target, updated_at=func.now())
            .returning(Order.id)
        )
        if user_id is not None:
            stmt = stmt.where(Order.user_id == user_id)
        return (await self.session.execute(stmt)).first() is not None

    async def restock(self, order_id: UUID) -> None:
        # Variant id order, the same as the reservations at checkout, so no deadlock.
        stmt = (
            select(OrderItem.variant_id, OrderItem.quantity)
            .where(OrderItem.order_id == order_id)
            .order_by(OrderItem.variant_id)
        )
        for variant_id, quantity in (await self.session.execute(stmt)).all():
            await self.session.execute(
                update(variants)
                .where(variants.c.id == variant_id)
                .values(stock=variants.c.stock + quantity, updated_at=func.now())
            )

    async def list_overdue(self, now: datetime, limit: int) -> list[UUID]:
        stmt = (
            select(Order.id)
            # A literal, not a bind parameter: a generic prepared plan cannot prove the
            # parameter implies the partial index predicate, so it would skip the index.
            .where(Order.status == literal_column("'pending'"), Order.expires_at < now)
            .order_by(Order.expires_at)
            .limit(limit)
        )
        return list(await self.session.scalars(stmt))

    # Items are loaded, and populate_existing refreshes an order that a Core status
    # update changed behind the identity map.
    async def get_detail(self, order_id: UUID) -> Order | None:
        stmt = (
            select(Order)
            .where(Order.id == order_id)
            .options(selectinload(Order.items))
            .execution_options(populate_existing=True)
        )
        return await self.session.scalar(stmt)

    async def get_own(self, user_id: UUID, order_id: UUID) -> Order | None:
        stmt = (
            select(Order)
            .where(Order.id == order_id, Order.user_id == user_id)
            .options(selectinload(Order.items))
        )
        return await self.session.scalar(stmt)

    async def list_own(
        self, user_id: UUID, before: UUID | None, limit: int
    ) -> Slice[Order]:
        stmt = select(Order).where(Order.user_id == user_id).order_by(Order.id.desc())
        if before is not None:
            stmt = stmt.where(Order.id < before)
        return await self._slice(stmt, limit)

    async def list_all(
        self, status: OrderStatus | None, before: UUID | None, limit: int
    ) -> Slice[Order]:
        stmt = select(Order).order_by(Order.id.desc())
        if status is not None:
            stmt = stmt.where(Order.status == status)
        if before is not None:
            stmt = stmt.where(Order.id < before)
        return await self._slice(stmt, limit)
