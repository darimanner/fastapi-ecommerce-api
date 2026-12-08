from types import SimpleNamespace
from typing import Any
from uuid import uuid7

from httpx import ASGITransport, AsyncClient
from prometheus_client import CONTENT_TYPE_LATEST, REGISTRY
import pytest
from starlette.types import Message, Receive, Scope, Send

from ecommerce.config.settings import Rate, settings
from ecommerce.core import rate_limit
from ecommerce.core.db.sessions import engine
from ecommerce.core.observability.metrics import MetricsMiddleware
from ecommerce.main import create_app

BRANDS = "/api/v1/brands"
BRAND = "/api/v1/brands/{brand_id}"

# A throwaway app, so the ad-hoc route never touches the shared production app.
app = create_app()


@app.get("/test-boom", include_in_schema=False)
async def boom() -> None:
    raise RuntimeError("boom")


def requests(path: str, status: str, method: str = "GET") -> float:
    labels = {"method": method, "path": path, "status": status}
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


async def receive() -> Message:
    return {"type": "http.disconnect"}


async def send(message: Message) -> None:
    return None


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


async def test_unknown_methods_share_one_series(client: AsyncClient) -> None:
    count = requests("unmatched", "404", method="other")

    await client.request("FOOBAR", "/nope")

    assert requests("unmatched", "404", method="other") == count + 1
    assert requests("unmatched", "404", method="FOOBAR") == 0
    assert (
        REGISTRY.get_sample_value(
            "http_request_duration_seconds_count",
            {"method": "FOOBAR", "path": "unmatched"},
        )
        is None
    )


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


async def test_unhandled_error_is_counted_as_500() -> None:
    count = requests("/test-boom", "500")

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as scratch:
        response = await scratch.get("/test-boom")

    assert response.status_code == 500
    assert requests("/test-boom", "500") == count + 1


async def test_error_before_a_response_is_counted_as_500_and_reraised() -> None:
    async def failing(scope: Scope, receive: Receive, send: Send) -> None:
        raise RuntimeError("boom")

    scope: dict[str, Any] = {"type": "http", "method": "GET", "path": BRANDS, "app": app}
    count = requests(BRANDS, "500")

    with pytest.raises(RuntimeError, match="boom"):
        await MetricsMiddleware(failing)(scope, receive, send)

    assert requests(BRANDS, "500") == count + 1


async def test_non_http_scopes_pass_through_untouched() -> None:
    calls: list[tuple[Scope, Receive, Send]] = []

    async def inner(scope: Scope, receive: Receive, send: Send) -> None:
        calls.append((scope, receive, send))

    scope: dict[str, Any] = {"type": "lifespan"}
    before = all_requests()

    await MetricsMiddleware(inner)(scope, receive, send)

    assert calls == [(scope, receive, send)]
    assert all_requests() == before


async def test_health_and_metrics_are_not_counted(client: AsyncClient) -> None:
    before = all_requests()

    for path in ("/health/live", "/health/ready", "/metrics"):
        assert (await client.get(path)).status_code == 200

    assert all_requests() == before


async def test_misses_under_health_and_metrics_are_not_counted(
    client: AsyncClient,
) -> None:
    before = all_requests()

    assert (await client.get("/health/nope")).status_code == 404
    assert (await client.post("/metrics")).status_code == 405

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


def test_pool_gauge_reads_the_current_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    # engine.dispose() swaps in a new pool object; the gauge must not keep the old one.
    pool = SimpleNamespace(checkedout=lambda: 7)
    monkeypatch.setattr(engine.sync_engine, "pool", pool)

    assert REGISTRY.get_sample_value("db_pool_checked_out") == 7
