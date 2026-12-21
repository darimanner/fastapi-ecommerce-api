import asyncio
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from testcontainers.community.postgres import PostgresContainer
from testcontainers.core.container import DockerContainer
from testcontainers.core.network import Network
from testcontainers.core.wait_strategies import LogMessageWaitStrategy
import yaml

COMPOSE = Path(__file__).parent.parent / "compose.yaml"
QUERY = text("select cast(:n as int) + 1 as value, pg_backend_pid() as pid")


@pytest.fixture(scope="module")
def network() -> Iterator[Network]:
    with Network() as network:
        yield network


@pytest.fixture(scope="module")
def postgres_url(network: Network) -> Iterator[str]:
    # The shipped PgBouncer service finds its database by the compose name and login.
    postgres = PostgresContainer(
        "postgres:18-alpine",
        username="app",
        password="app",  # noqa: S106
        dbname="app",
        driver="asyncpg",
    )
    postgres.with_network(network).with_network_aliases("postgres")
    with postgres:
        yield postgres.get_connection_url()


def _pooler(network: Network, **overrides: str) -> Iterator[str]:
    service = yaml.safe_load(COMPOSE.read_text())["services"]["pgbouncer"]
    container = DockerContainer(service["image"]).with_exposed_ports(5432)
    container.with_network(network).waiting_for(LogMessageWaitStrategy("process up"))
    for name, value in (service["environment"] | overrides).items():
        container.with_env(name, str(value))
    with container:
        host, port = container.get_container_host_ip(), container.get_exposed_port(5432)
        yield f"postgresql+asyncpg://app:app@{host}:{port}/app"


@pytest.fixture(scope="module")
def pooler_url(network: Network, postgres_url: str) -> Iterator[str]:
    yield from _pooler(network)


@pytest.fixture(scope="module")
def pooler_without_prepared_statements_url(
    network: Network,
    postgres_url: str,
) -> Iterator[str]:
    yield from _pooler(network, MAX_PREPARED_STATEMENTS="0")


@pytest.fixture
async def direct(postgres_url: str) -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(postgres_url)
    yield engine
    await engine.dispose()


async def _run_twice_on_different_servers(
    pooler: AsyncEngine, direct: AsyncEngine
) -> tuple[Any, Any]:
    async with pooler.begin() as conn:
        first = (await conn.execute(QUERY, {"n": 1})).one()
    # Closing the server connection the statement was prepared on forces the next
    # transaction onto another one.
    async with direct.connect() as conn:
        await conn.execute(text("select pg_terminate_backend(:pid)"), {"pid": first.pid})
    await asyncio.sleep(0.5)  # PgBouncer notices the closed idle server connection
    async with pooler.begin() as conn:
        second = (await conn.execute(QUERY, {"n": 2})).one()
    return first, second


async def test_a_prepared_statement_follows_the_client_to_another_server_connection(
    pooler_url: str, direct: AsyncEngine
) -> None:
    pooler = create_async_engine(pooler_url, pool_pre_ping=True)
    try:
        first, second = await _run_twice_on_different_servers(pooler, direct)
    finally:
        await pooler.dispose()

    assert (first.value, second.value) == (2, 3)
    assert second.pid != first.pid


async def test_without_prepared_statement_support_the_same_round_trip_fails(
    pooler_without_prepared_statements_url: str, direct: AsyncEngine
) -> None:
    pooler = create_async_engine(pooler_without_prepared_statements_url)
    try:
        with pytest.raises(DBAPIError, match="prepared statement"):
            await _run_twice_on_different_servers(pooler, direct)
    finally:
        await pooler.dispose()
