from collections.abc import Iterator
from uuid import uuid7

from httpx import AsyncClient
from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY
import pytest

from ecommerce.config.settings import Rate, settings
from ecommerce.core import rate_limit
from ecommerce.main import app

BRANDS = "/api/v1/brands"
BRAND = "/api/v1/brands/{brand_id}"


def requests(path: str, status: str) -> float:
    labels = {"method": "GET", "path": path, "status": status}
    return REGISTRY.get_sample_value("http_requests_total", labels) or 0.0


def timed(path: str) -> float:
    labels = {"method": "GET", "path": path}
    return REGISTRY.get_sample_value("http_request_duration_seconds_count", labels) or 0.0


def all_requests() -> float:
    return sum(
        sample.value
        for metric in REGISTRY.collect()
        for sample in metric.samples
        if sample.name == "http_requests_total"
    )


@pytest.fixture
def boom() -> Iterator[None]:
    async def fail() -> None:
        raise RuntimeError("boom")

    app.add_api_route("/test-boom", fail, include_in_schema=False)
    yield
    app.router.routes.pop()


async def test_request_is_counted_and_timed(client: AsyncClient) -> None:
    count, observed = requests(BRANDS, "200"), timed(BRANDS)

    await client.get(BRANDS)

    assert requests(BRANDS, "200") == count + 1
    assert timed(BRANDS) == observed + 1


async def test_known_routes_are_labeled_by_template_not_by_id(
    client: AsyncClient,
) -> None:
    brand_id = uuid7()
    count = requests(BRAND, "404")

    response = await client.get(f"{BRANDS}/{brand_id}")

    assert response.status_code == 404
    assert requests(BRAND, "404") == count + 1
    assert requests(f"{BRANDS}/{brand_id}", "404") == 0


async def test_unknown_paths_share_one_series(client: AsyncClient) -> None:
    count = requests("unmatched", "404")

    await client.get("/nope-123")
    await client.get("/nope-456")

    assert requests("unmatched", "404") == count + 2
    assert requests("/nope-123", "404") == requests("/nope-456", "404") == 0


async def test_rate_limited_request_is_counted_under_its_route(
    client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings.rate_limit, "enabled", True)
    monkeypatch.setattr(settings.rate_limit, "default", Rate(1, 60))
    monkeypatch.setattr(rate_limit, "_now", lambda: 60 * 1000 + 30)
    count = requests(BRANDS, "429")

    await client.get(BRANDS)
    limited = await client.get(BRANDS)

    assert limited.status_code == 429
    assert requests(BRANDS, "429") == count + 1


@pytest.mark.usefixtures("boom")
async def test_unhandled_error_is_counted_as_500(client: AsyncClient) -> None:
    count = requests("/test-boom", "500")

    response = await client.get("/test-boom")

    assert response.status_code == 500
    assert requests("/test-boom", "500") == count + 1


async def test_health_and_metrics_are_not_counted(client: AsyncClient) -> None:
    before = all_requests()

    for path in ("/health/live", "/health/ready", "/metrics"):
        assert (await client.get(path)).status_code == 200

    assert all_requests() == before


async def test_metrics_endpoint_exposes_prometheus_text(client: AsyncClient) -> None:
    await client.get(BRANDS)

    response = await client.get("/metrics")

    assert response.headers["content-type"] == CONTENT_TYPE_LATEST
    assert "db_pool_checked_out" in response.text
    assert f'http_requests_total{{method="GET",path="{BRANDS}",status="200"}}' in (
        response.text
    )
    assert "/metrics" not in (await client.get("/openapi.json")).json()["paths"]
