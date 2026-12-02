from collections.abc import Mapping
from datetime import datetime
from enum import StrEnum
import uuid

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ecommerce.core.db.mixins.timestamp import TimestampMixin
from ecommerce.core.db.mixins.uuid_pk import UUIDPrimaryKeyMixin
from ecommerce.core.db.model import Base


class OrderStatus(StrEnum):
    PENDING = "pending"
    PAID = "paid"
    SHIPPED = "shipped"
    DELIVERED = "delivered"
    CANCELLED = "cancelled"


TRANSITIONS: Mapping[OrderStatus, frozenset[OrderStatus]] = {
    OrderStatus.PENDING: frozenset({OrderStatus.PAID, OrderStatus.CANCELLED}),
    OrderStatus.PAID: frozenset({OrderStatus.SHIPPED, OrderStatus.CANCELLED}),
    OrderStatus.SHIPPED: frozenset({OrderStatus.DELIVERED}),
    OrderStatus.DELIVERED: frozenset(),
    OrderStatus.CANCELLED: frozenset(),
}


class Order(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "orders"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'paid', 'shipped', 'delivered', 'cancelled')",
            name="status",
        ),
        CheckConstraint("total >= 0", name="total_non_negative"),
        # Serves the per-user keyset list (newest first).
        Index(None, "user_id", "id"),
        # Serves the expiry sweep; partial, so it only holds the few pending orders.
        Index(None, "expires_at", postgresql_where=text("status = 'pending'")),
    )

    # No ondelete: a user with orders cannot be deleted, order history is kept.
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    status: Mapped[OrderStatus] = mapped_column(
        String(20), server_default=OrderStatus.PENDING.value
    )
    # Minor units; BigInteger because a sum of int prices times quantities can pass 2^31.
    total: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str] = mapped_column(String(3))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    # Loaded explicitly (selectinload); a lazy load in async code would fail later.
    items: Mapped[list[OrderItem]] = relationship(
        lazy="raise", passive_deletes=True, order_by="OrderItem.id"
    )


class OrderItem(UUIDPrimaryKeyMixin, TimestampMixin, Base):
    __tablename__ = "order_items"
    __table_args__ = (CheckConstraint("quantity > 0", name="quantity_positive"),)

    order_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("orders.id", ondelete="CASCADE"), index=True
    )
    # Indexed: RESTRICT on variant delete looks items up by variant_id.
    variant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("product_variants.id", ondelete="RESTRICT"), index=True
    )
    # Snapshots, so the order survives later catalog edits.
    sku: Mapped[str] = mapped_column(String(64))
    product_name: Mapped[str] = mapped_column(String(100))
    unit_price: Mapped[int]
    quantity: Mapped[int]
