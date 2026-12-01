from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, status

from ecommerce.core.pagination.cursor import CursorPage, CursorParams
from ecommerce.modules.auth.deps import CurrentUser, requires
from ecommerce.modules.auth.permissions import Permission
from ecommerce.modules.orders.models import Order, OrderStatus
from ecommerce.modules.orders.schemas import (
    OrderDetail,
    OrderRead,
    OrderStatusUpdate,
    order_list,
)
from ecommerce.modules.orders.service import OrderService
from ecommerce.uow import UoW


def get_orders(uow: UoW) -> OrderService:
    return OrderService(uow)


Orders = Annotated[OrderService, Depends(get_orders)]

router = APIRouter(
    prefix="/orders",
    tags=["orders"],
    dependencies=[Depends(requires(Permission.ORDERS_OWN))],
)
admin_router = APIRouter(
    prefix="/admin",
    tags=["orders"],
    dependencies=[Depends(requires(Permission.ORDERS_WRITE))],
)


@router.post("", response_model=OrderDetail, status_code=status.HTTP_201_CREATED)
async def checkout(service: Orders, user: CurrentUser) -> Order:
    return await service.checkout(user.id)


@router.get("")
async def list_orders(
    service: Orders, user: CurrentUser, params: Annotated[CursorParams, Query()]
) -> CursorPage[OrderRead]:
    page = await service.list(user.id, params)
    return CursorPage.from_slice(page, order_list, lambda order: [str(order.id)])


@router.get("/{order_id}", response_model=OrderDetail)
async def get_order(service: Orders, user: CurrentUser, order_id: UUID) -> Order:
    return await service.get(user.id, order_id)


@router.post("/{order_id}/cancel", response_model=OrderDetail)
async def cancel_order(service: Orders, user: CurrentUser, order_id: UUID) -> Order:
    return await service.cancel(user.id, order_id)


@admin_router.get("/orders")
async def list_all_orders(
    service: Orders,
    params: Annotated[CursorParams, Query()],
    status_filter: Annotated[OrderStatus | None, Query(alias="status")] = None,
) -> CursorPage[OrderRead]:
    page = await service.list_all(status_filter, params)
    return CursorPage.from_slice(page, order_list, lambda order: [str(order.id)])


@admin_router.get("/orders/{order_id}", response_model=OrderDetail)
async def get_any_order(service: Orders, order_id: UUID) -> Order:
    return await service.get_any(order_id)


@admin_router.patch("/orders/{order_id}", response_model=OrderDetail)
async def change_order_status(
    service: Orders, order_id: UUID, payload: OrderStatusUpdate
) -> Order:
    return await service.change_status(order_id, payload.status)
