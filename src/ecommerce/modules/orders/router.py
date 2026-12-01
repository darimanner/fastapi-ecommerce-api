from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, status

from ecommerce.core.pagination.cursor import CursorPage, CursorParams
from ecommerce.modules.auth.deps import CurrentUser, requires
from ecommerce.modules.auth.permissions import Permission
from ecommerce.modules.orders.models import Order
from ecommerce.modules.orders.schemas import OrderDetail, OrderRead, order_list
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
