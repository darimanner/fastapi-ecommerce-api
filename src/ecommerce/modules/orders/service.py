from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID

from ecommerce.config.settings import settings
from ecommerce.core.exceptions.base import ConflictError, NotFoundError
from ecommerce.core.pagination.cursor import CursorParams, decode_id_cursor
from ecommerce.interfaces.repository import Slice
from ecommerce.interfaces.unit_of_work import UnitOfWork
from ecommerce.modules.orders.models import Order
from ecommerce.modules.orders.repository import OrderRepository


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
