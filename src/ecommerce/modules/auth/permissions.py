from collections.abc import Mapping
from enum import StrEnum

from ecommerce.modules.auth.models import Role


class Permission(StrEnum):
    BRANDS_WRITE = "brands:write"
    CART_MANAGE = "cart:manage"
    CATEGORIES_WRITE = "categories:write"
    ORDERS_OWN = "orders:own"
    PRODUCTS_WRITE = "products:write"


ROLE_PERMISSIONS: Mapping[Role, frozenset[Permission]] = {
    Role.CUSTOMER: frozenset({Permission.CART_MANAGE, Permission.ORDERS_OWN}),
    Role.ADMIN: frozenset(Permission),
}
