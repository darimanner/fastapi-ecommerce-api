import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
import os
import subprocess
from unittest.mock import Mock

from httpx import ASGITransport, AsyncClient
import pytest
from redis.asyncio import Redis
from sqlalchemy import func, select, text, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from ecommerce import main
from ecommerce.config.settings import Rate, settings
from ecommerce.core.db.model import Base
from ecommerce.core.redis import get_redis
from ecommerce.demo import __main__ as entry_point, reset
from ecommerce.demo.reset import hourly_reset, last_reset, next_reset, reset_if_due
from ecommerce.modules.auth.models import User
from ecommerce.modules.brands.models import Brand
from ecommerce.modules.products.models import Product
from ecommerce.uow import AppUnitOfWork, get_uow

ACCOUNTS = "/api/v1/demo/accounts"


def at(hour: int, minute: int) -> datetime:
    return datetime(2026, 12, 22, hour, minute, tzinfo=UTC)


@pytest.mark.parametrize(
    ("now", "last"),
    [
        (at(12, 38), at(12, 10)),
        (at(12, 10), at(12, 10)),
        (at(12, 9), at(11, 10)),
        (at(0, 5), at(0, 10) - timedelta(hours=1)),
    ],
)
def test_resets_fall_on_the_same_minute_of_every_hour(
    now: datetime, last: datetime
) -> None:
    assert last_reset(now) == last
    assert next_reset(now) == last + timedelta(hours=1)


@pytest.fixture
async def committed(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[AsyncEngine]:
    """The engine itself: the reset needs its own transaction and really commits."""
    # Pinned, or a run that crosses the reset minute would fail.
    slot = datetime.now(UTC) - timedelta(minutes=30)
    monkeypatch.setattr(reset, "last_reset", lambda _: slot)
    yield engine
    tables = ", ".join(table.name for table in Base.metadata.sorted_tables)
    async with engine.begin() as conn:
        await conn.execute(text(f"TRUNCATE {tables}"))


async def count(engine: AsyncEngine, model: type[Base]) -> int:
    async with engine.connect() as conn:
        return await conn.scalar(select(func.count()).select_from(model)) or 0


async def age_catalog(engine: AsyncEngine) -> None:
    """Move the catalog into the previous slot, with a visitor's account next to it."""
    async with engine.begin() as conn:
        await conn.execute(
            update(Brand).values(created_at=Brand.created_at - timedelta(hours=1))
        )
    async with async_sessionmaker(engine).begin() as session:
        session.add(User(email="visitor@example.com", password_hash="x"))  # noqa: S106


async def test_reset_seeds_an_empty_database_once_per_slot(
    committed: AsyncEngine, redis: Redis
) -> None:
    assert await reset_if_due(committed, redis) is True
    assert await count(committed, Product) == 24
    assert await reset_if_due(committed, redis) is False


async def test_overdue_reset_drops_what_visitors_left(
    committed: AsyncEngine, redis: Redis
) -> None:
    await reset_if_due(committed, redis)
    await age_catalog(committed)

    assert await reset_if_due(committed, redis) is True
    assert await count(committed, User) == 0
    assert await count(committed, Product) == 24
    async with committed.connect() as conn:
        assert await conn.scalar(text("SELECT count(*) FROM alembic_version")) == 1


async def test_concurrent_resets_run_once(committed: AsyncEngine, redis: Redis) -> None:
    results = await asyncio.gather(*(reset_if_due(committed, redis) for _ in range(3)))
    assert sorted(results) == [False, False, True]


async def test_failed_reset_keeps_the_old_data(
    committed: AsyncEngine, redis: Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    await reset_if_due(committed, redis)
    await age_catalog(committed)

    async def broken(*_: object) -> int:
        raise RuntimeError("seed failed")

    monkeypatch.setattr(reset, "seed_catalog", broken)
    with pytest.raises(RuntimeError):
        await reset_if_due(committed, redis)
    assert await count(committed, User) == 1
    assert await count(committed, Product) == 24


async def test_background_reset_survives_a_failure(
    engine: AsyncEngine, redis: Redis, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0
    recovered = asyncio.Event()

    async def flaky(*_: object) -> bool:
        nonlocal calls
        calls += 1
        if calls == 2:  # the first call is the one at startup
            raise OperationalError("TRUNCATE", {}, Exception("connection lost"))
        if calls == 3:
            recovered.set()
        return True

    monkeypatch.setattr(reset, "reset_if_due", flaky)
    monkeypatch.setattr(reset, "next_reset", lambda now: now)
    monkeypatch.setattr(reset, "RETRY_SECONDS", 0)
    async with hourly_reset(engine, redis):
        await asyncio.wait_for(recovered.wait(), timeout=5)


@pytest.fixture
async def demo_client(
    session_factory: async_sessionmaker[AsyncSession],
    redis: Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncIterator[AsyncClient]:
    monkeypatch.setattr(settings.demo, "enabled", True)
    monkeypatch.setattr(main, "setup_logging", Mock())
    app = main.create_app()
    app.dependency_overrides[get_uow] = lambda: AppUnitOfWork(session_factory)
    app.dependency_overrides[get_redis] = lambda: redis
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://test"
    ) as c:
        yield c


@pytest.mark.parametrize(("role", "status"), [("admin", 201), ("customer", 403)])
async def test_demo_account_logs_in_with_its_role(
    demo_client: AsyncClient, role: str, status: int
) -> None:
    created = await demo_client.post(ACCOUNTS, json={"role": role})
    assert created.status_code == 201
    assert created.headers["Cache-Control"] == "no-store"
    account = created.json()
    assert account["role"] == role
    assert datetime.fromisoformat(account["expires_at"]) > datetime.now(UTC)

    login = await demo_client.post(
        "/api/v1/auth/login",
        json={"email": account["email"], "password": account["password"]},
    )
    token = login.json()["access_token"]
    brand = await demo_client.post(
        "/api/v1/admin/brands",
        json={"name": "Visitor"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert brand.status_code == status


async def test_demo_accounts_differ(demo_client: AsyncClient) -> None:
    first, second = [
        (await demo_client.post(ACCOUNTS, json={"role": "admin"})).json()
        for _ in range(2)
    ]
    assert first["email"] != second["email"]
    assert first["password"] != second["password"]


async def test_demo_accounts_have_their_own_rate_limit(
    demo_client: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings.rate_limit, "enabled", True)
    monkeypatch.setattr(settings.rate_limit, "demo_accounts", Rate(1, 3600))
    statuses = [
        (await demo_client.post(ACCOUNTS, json={"role": "customer"})).status_code
        for _ in range(2)
    ]
    assert statuses == [201, 429]


async def test_demo_hides_metrics(demo_client: AsyncClient) -> None:
    assert (await demo_client.get("/metrics")).status_code == 404


async def test_no_demo_endpoint_by_default(client: AsyncClient) -> None:
    assert (await client.post(ACCOUNTS, json={"role": "admin"})).status_code == 404
    assert ACCOUNTS not in (await client.get("/openapi.json")).json()["paths"]


@pytest.mark.parametrize("enabled", [True, False])
async def test_lifespan_resets_only_in_demo_mode(
    monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    calls = 0

    async def recorded(*_: object) -> bool:
        nonlocal calls
        calls += 1
        return True

    monkeypatch.setattr(reset, "reset_if_due", recorded)
    monkeypatch.setattr(settings.demo, "enabled", enabled)
    monkeypatch.setattr(main, "setup_logging", Mock())
    app = main.create_app()
    async with app.router.lifespan_context(app):
        pass
    assert calls == int(enabled)


def test_entry_point_migrates_before_serving(monkeypatch: pytest.MonkeyPatch) -> None:
    steps = Mock()
    monkeypatch.setattr(subprocess, "run", steps.run)
    monkeypatch.setattr(os, "execvp", steps.execvp)
    monkeypatch.setenv("PORT", "10000")
    entry_point.main()

    migrate, serve = steps.mock_calls
    assert migrate.args == (["alembic", "upgrade", "head"],)
    assert migrate.kwargs == {"check": True}
    assert "10000" in serve.args[1]
