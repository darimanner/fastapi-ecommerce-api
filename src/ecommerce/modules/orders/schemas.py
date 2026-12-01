from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, ConfigDict, TypeAdapter, computed_field

from ecommerce.modules.orders.models import OrderStatus


class OrderItemRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    variant_id: UUID
    sku: str
    product_name: str
    unit_price: int
    quantity: int

    @computed_field  # type: ignore[prop-decorator]
    @property
    def line_total(self) -> int:
        return self.unit_price * self.quantity


class OrderRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    user_id: UUID
    status: OrderStatus
    total: int
    currency: str
    expires_at: datetime
    created_at: datetime


class OrderDetail(OrderRead):
    items: list[OrderItemRead]


class OrderStatusUpdate(BaseModel):
    status: OrderStatus


order_list = TypeAdapter(list[OrderRead])
