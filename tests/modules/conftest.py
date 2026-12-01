from datetime import timedelta
from uuid import UUID, uuid7

from httpx import AsyncClient
import pytest

from ecommerce.core.security.tokens import issue_token
from tests.modules.catalog import ADMIN_PRODUCTS, Json, post, variant


@pytest.fixture
def admin(client: AsyncClient) -> None:
    token = issue_token(uuid7(), "access", timedelta(minutes=5), role="admin")
    client.headers["Authorization"] = f"Bearer {token.value}"


@pytest.fixture
async def customer(client: AsyncClient) -> UUID:
    body = {"email": f"{uuid7()}@example.com", "password": "correct horse"}
    user_id = UUID((await client.post("/api/v1/auth/register", json=body)).json()["id"])
    token = issue_token(user_id, "access", timedelta(minutes=5), role="customer")
    client.headers["Authorization"] = f"Bearer {token.value}"
    return user_id


@pytest.fixture
async def brand(admin: None, client: AsyncClient) -> Json:
    data: Json = await post(client, "/api/v1/admin/brands", {"name": "Acme"})
    return data


@pytest.fixture
async def category(admin: None, client: AsyncClient) -> Json:
    data: Json = await post(client, "/api/v1/admin/categories", {"name": "Shoes"})
    return data


@pytest.fixture
async def product(client: AsyncClient, brand: Json, category: Json) -> Json:
    body = {"name": "Trail Runner", "category_id": category["id"]}
    created: Json = await post(client, ADMIN_PRODUCTS, body)
    return created


@pytest.fixture
async def shoe(client: AsyncClient, product: Json) -> Json:
    # Stock 5, price 1000.
    created = await post(
        client,
        f"{ADMIN_PRODUCTS}/{product['id']}/variants",
        [variant("TR-42", size="42")],
    )
    return {**created[0], "product": product}
