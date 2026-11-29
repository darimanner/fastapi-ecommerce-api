from datetime import timedelta
from typing import Any
from uuid import UUID

from httpx import AsyncClient

from ecommerce.core.security.tokens import issue_token

PRODUCTS = "/api/v1/products"
ADMIN_PRODUCTS = "/api/v1/admin/products"

type Json = dict[str, Any]


def act_as(client: AsyncClient, user_id: UUID, role: str) -> None:
    token = issue_token(user_id, "access", timedelta(minutes=5), role=role)
    client.headers["Authorization"] = f"Bearer {token.value}"


async def post(client: AsyncClient, url: str, body: Any) -> Any:
    response = await client.post(url, json=body)
    assert response.status_code == 201, response.text
    return response.json()


def variant(sku: str, price: int = 1000, **options: str) -> Json:
    return {"sku": sku, "price": price, "stock": 5, "options": options}
