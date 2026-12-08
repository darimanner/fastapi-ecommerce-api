from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID

from ecommerce.config.settings import settings
from ecommerce.core.exceptions.base import ConflictError, NotFoundError
from ecommerce.core.observability.metrics import (
    ORDERS_CREATED,
    STOCK_RESERVATION_FAILURES,
)
from ecommerce.core.pagination.cursor import CursorParams, decode_id_cursor
from ecommerce.interfaces.repository import Slice
from ecommerce.interfaces.unit_of_work import UnitOfWork
from ecommerce.modules.orders.models import TRANSITIONS, Order, OrderStatus
from ecommerce.modules.orders.repository import OrderRepository

EXPIRE_BATCH = 500


class OrderUnitOfWork(UnitOfWork, Protocol):
    # Read-only, so the app UoW may declare the concrete repository type.
    @property
    def orders(self) -> OrderRepository: ...


class OrderService:
    def __init__(self, uow: OrderUnitOfWork) -> None:
        self._uow = uow

    async def checkout(self, user_id: UUID) -> Order:
        async with self._uow as uow:
            cart_id, lines = await uow.orders.lock_cart(user_id)
            if cart_id is None:
                raise ConflictError("Cart is empty")
            unavailable = [line.variant_id for line in lines if not line.is_active]
            # Reserves every active line, even after a failure, so the 409 lists all.
            for line in lines:
                if line.is_active and not await uow.orders.reserve(
                    line.variant_id, line.quantity
                ):
                    unavailable.append(line.variant_id)
            if unavailable:
                STOCK_RESERVATION_FAILURES.inc()
                # Raised before commit: the UoW rolls the reservations back.
                raise ConflictError(
                    "Some items are unavailable",
                    unavailable=[str(v) for v in sorted(unavailable)],
                )
            expires_at = datetime.now(UTC) + settings.orders.reservation_ttl
            order = await uow.orders.place(
                user_id, lines, settings.orders.currency, expires_at
            )
            await uow.orders.empty_cart(cart_id)
            await uow.commit()
            ORDERS_CREATED.inc()
            return order

    async def get(self, user_id: UUID, order_id: UUID) -> Order:
        async with self._uow as uow:
            order = await uow.orders.get_own(user_id, order_id)
        if order is None:
            raise NotFoundError("Order not found")
        return order

    async def list(self, user_id: UUID, params: CursorParams) -> Slice[Order]:
        before = None if params.cursor is None else decode_id_cursor(params.cursor)
        async with self._uow as uow:
            return await uow.orders.list_own(user_id, before, params.limit)

    async def get_any(self, order_id: UUID) -> Order:
        async with self._uow as uow:
            order = await uow.orders.get_detail(order_id)
        if order is None:
            raise NotFoundError("Order not found")
        return order

    async def list_all(
        self, status: OrderStatus | None, params: CursorParams
    ) -> Slice[Order]:
        before = None if params.cursor is None else decode_id_cursor(params.cursor)
        async with self._uow as uow:
            return await uow.orders.list_all(status, before, params.limit)

    async def cancel(self, user_id: UUID, order_id: UUID) -> Order:
        return await self._change_status(order_id, OrderStatus.CANCELLED, user_id)

    async def change_status(self, order_id: UUID, target: OrderStatus) -> Order:
        return await self._change_status(order_id, target)

    async def overdue(self, now: datetime, limit: int = EXPIRE_BATCH) -> Sequence[UUID]:
        async with self._uow as uow:
            return await uow.orders.list_overdue(now, limit)

    async def expire(self, order_id: UUID) -> bool:
        """Cancels a still-pending order and restocks it; False when it lost the race."""
        async with self._uow as uow:
            cancelled = await uow.orders.change_status(
                order_id, OrderStatus.CANCELLED, {OrderStatus.PENDING}
            )
            if cancelled:
                await uow.orders.restock(order_id)
                await uow.commit()
            return cancelled

    async def _change_status(
        self, order_id: UUID, target: OrderStatus, user_id: UUID | None = None
    ) -> Order:
        # A customer may only cancel their own pending order; an admin any listed edge.
        sources = (
            {OrderStatus.PENDING}
            if user_id is not None
            else {s for s, targets in TRANSITIONS.items() if target in targets}
        )
        async with self._uow as uow:
            changed = await uow.orders.change_status(order_id, target, sources, user_id)
            if changed and target is OrderStatus.CANCELLED:
                await uow.orders.restock(order_id)
            # After a win the read refreshes the order the update changed behind the
            # identity map; after a loss it tells 404 from 409.
            # Read after the miss, so a concurrent change can show in `current_status`.
            if user_id is not None and not changed:
                order = await uow.orders.get_own(user_id, order_id)
            else:
                order = await uow.orders.get_detail(order_id)
            if order is None:
                raise NotFoundError("Order not found")
            if not changed:
                raise ConflictError(
                    f"Cannot change status from {order.status} to {target}",
                    # Not `status`: that key is the HTTP status of the problem body.
                    current_status=order.status,
                )
            await uow.commit()
            return order
