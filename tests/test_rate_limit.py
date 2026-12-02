from httpx import ASGITransport, AsyncClient
import pytest
from redis.asyncio import Redis
import structlog

from ecommerce.config.settings import Rate, settings
from ecommerce.core import rate_limit
from ecommerce.core.redis import get_redis
from ecommerce.main import app

BRANDS = "/api/v1/brands"
REGISTER = "/api/v1/auth/register"
LOGIN = "/api/v1/auth/login"


@pytest.fixture
def limits(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    monkeypatch.setattr(settings.rate_limit, "enabled", True)
    # Mid-window, so a few requests never straddle a window boundary.
    monkeypatch.setattr(rate_limit, "_now", lambda: 60 * 1000 + 30)
    return monkeypatch


async def test_global_limit_counts_per_ip_and_rejects_with_problem(
    client: AsyncClient, limits: pytest.MonkeyPatch
) -> None:
    limits.setattr(settings.rate_limit, "default", Rate(2, 60))

    first = await client.get(BRANDS)
    second = await client.get(BRANDS)
    third = await client.get(BRANDS)

    assert [first.status_code, second.status_code] == [200, 200]
    assert first.headers["X-RateLimit-Limit"] == "2"
    assert first.headers["X-RateLimit-Remaining"] == "1"
    assert second.headers["X-RateLimit-Remaining"] == "0"
    assert "Retry-After" not in first.headers
    assert third.status_code == 429
    assert third.headers["content-type"] == "application/problem+json"
    assert int(third.headers["Retry-After"]) >= 1
    assert third.headers["X-RateLimit-Remaining"] == "0"
    body = third.json()
    assert body["status"] == 429
    assert body["title"] == "Too Many Requests"
    assert body["detail"] == "Rate limit exceeded: 2 per 60 seconds"
    assert body["request_id"] == third.headers["X-Request-ID"]


async def test_health_endpoints_are_not_limited(
    client: AsyncClient, limits: pytest.MonkeyPatch
) -> None:
    limits.setattr(settings.rate_limit, "default", Rate(1, 60))

    responses = [await client.get("/health/live") for _ in range(5)]

    assert all(r.status_code == 200 for r in responses)
    assert all("X-RateLimit-Limit" not in r.headers for r in responses)


async def test_clients_are_limited_independently(
    client: AsyncClient, limits: pytest.MonkeyPatch
) -> None:
    limits.setattr(settings.rate_limit, "default", Rate(1, 60))
    await client.get(BRANDS)
    assert (await client.get(BRANDS)).status_code == 429

    transport = ASGITransport(app=app, client=("10.0.0.2", 123))
    async with AsyncClient(transport=transport, base_url="https://test") as other:
        assert (await other.get(BRANDS)).status_code == 200


async def test_api_prefix_is_matched_under_a_root_path(
    client: AsyncClient, limits: pytest.MonkeyPatch
) -> None:
    limits.setattr(settings.rate_limit, "default", Rate(1, 60))
    transport = ASGITransport(app=app, root_path="/shop")
    async with AsyncClient(transport=transport, base_url="https://test") as prefixed:
        first = await prefixed.get(f"/shop{BRANDS}")
        second = await prefixed.get(f"/shop{BRANDS}")

    assert first.headers["X-RateLimit-Limit"] == "1"
    assert second.status_code == 429


async def test_ipv6_clients_share_a_budget_per_64_network(
    client: AsyncClient, limits: pytest.MonkeyPatch
) -> None:
    limits.setattr(settings.rate_limit, "default", Rate(1, 60))

    async def status_from(ip: str) -> int:
        transport = ASGITransport(app=app, client=(ip, 123))
        async with AsyncClient(transport=transport, base_url="https://test") as other:
            return (await other.get(BRANDS)).status_code

    assert await status_from("2001:db8:0:1::1") == 200
    assert await status_from("2001:db8:0:1:ffff::2") == 429
    assert await status_from("2001:db8:0:2::1") == 200
    # Dual-stack sockets report IPv4 clients as mapped addresses: not one shared /64.
    assert await status_from("::ffff:10.0.0.7") == 200
    assert await status_from("::ffff:10.0.0.8") == 200
    assert await status_from("::ffff:10.0.0.7") == 429


async def test_login_has_its_own_limit(
    client: AsyncClient, limits: pytest.MonkeyPatch
) -> None:
    limits.setattr(settings.rate_limit, "default", Rate(100, 60))
    limits.setattr(settings.rate_limit, "login", Rate(2, 60))
    credentials = {"email": "ann@example.com", "password": "wrong password"}

    responses = [await client.post(LOGIN, json=credentials) for _ in range(3)]

    # Failed attempts count, which is the point of the limit.
    assert [r.status_code for r in responses] == [401, 401, 429]
    assert responses[0].headers["X-RateLimit-Limit"] == "2"
    assert responses[1].headers["X-RateLimit-Remaining"] == "0"
    assert int(responses[2].headers["Retry-After"]) >= 1
    assert responses[2].json()["detail"] == "Rate limit exceeded: 2 per 60 seconds"


async def test_registration_has_its_own_limit(
    client: AsyncClient, limits: pytest.MonkeyPatch
) -> None:
    limits.setattr(settings.rate_limit, "registration", Rate(1, 3600))
    payload = {"email": "ann@example.com", "password": "correct horse"}

    first = await client.post(REGISTER, json=payload)
    second = await client.post(REGISTER, json=payload)

    assert first.status_code == 201
    assert second.status_code == 429
    assert second.json()["detail"] == "Rate limit exceeded: 1 per 3600 seconds"


async def test_redis_down_lets_public_reads_through_and_fails_registration(
    client: AsyncClient, limits: pytest.MonkeyPatch
) -> None:
    broken = Redis.from_url("redis://127.0.0.1:1/0", socket_connect_timeout=0.2)
    app.dependency_overrides[get_redis] = lambda: broken

    with structlog.testing.capture_logs() as logs:
        read = await client.get(BRANDS)
    register = await client.post(
        REGISTER, json={"email": "ann@example.com", "password": "correct horse"}
    )
    await broken.aclose()

    assert read.status_code == 200
    assert "X-RateLimit-Limit" not in read.headers
    assert any(entry["event"] == "rate_limit.unavailable" for entry in logs)
    assert register.status_code == 503


async def test_disabled_limiter_adds_no_headers(client: AsyncClient) -> None:
    response = await client.get(BRANDS)

    assert response.status_code == 200
    assert "X-RateLimit-Limit" not in response.headers
