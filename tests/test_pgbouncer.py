from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine
from testcontainers.community.postgres import PostgresContainer
from testcontainers.core.container import DockerContainer
from testcontainers.core.network import Network
from testcontainers.core.wait_strategies import LogMessageWaitStrategy
import yaml

COMPOSE = Path(__file__).parent.parent / "compose.yaml"
SERVICE = yaml.safe_load(COMPOSE.read_text())["services"]["pgbouncer"]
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


def _pooler(network: Network, **overrides: str) -> Iterator[DockerContainer]:
    container = DockerContainer(SERVICE["image"]).with_exposed_ports(5432)
    container.with_network(network).waiting_for(LogMessageWaitStrategy("process up"))
    for name, value in (SERVICE["environment"] | overrides).items():
        container.with_env(name, str(value))
    with container:
        yield container


def _url(container: DockerContainer) -> str:
    host, port = container.get_container_host_ip(), container.get_exposed_port(5432)
    return f"postgresql+asyncpg://app:app@{host}:{port}/app"


def _healthcheck_exit_code(container: DockerContainer) -> int:
    # Compose writes $$ for a literal $, the shell in the container expands the rest.
    command = SERVICE["healthcheck"]["test"][1].replace("$$", "$")
    exit_code = container.exec(["sh", "-c", command]).exit_code
    assert exit_code is not None
    return exit_code


@pytest.fixture(scope="module")
def pooler(network: Network, postgres_url: str) -> Iterator[DockerContainer]:
    yield from _pooler(network)


@pytest.fixture(scope="module")
def pooler_url(pooler: DockerContainer) -> str:
    return _url(pooler)


@pytest.fixture(scope="module")
def pooler_without_prepared_statements_url(
    network: Network,
    postgres_url: str,
) -> Iterator[str]:
    for container in _pooler(network, MAX_PREPARED_STATEMENTS="0"):
        yield _url(container)


def test_healthcheck_passes_when_pgbouncer_can_log_in_to_postgres(
    pooler: DockerContainer,
) -> None:
    assert _healthcheck_exit_code(pooler) == 0


def test_healthcheck_fails_when_pgbouncer_cannot_log_in_to_postgres(
    network: Network, postgres_url: str
) -> None:
    # pg_isready alone would pass here: PgBouncer accepts connections with any password
    # it has in its own list, and only meets PostgreSQL on the first query.
    for container in _pooler(network, DB_PASSWORD="wrong"):  # noqa: S106
        assert _healthcheck_exit_code(container) != 0


async def _run_twice_on_different_servers(
    pooler_url: str, **engine_options: Any
) -> tuple[Any, Any]:
    pooler = create_async_engine(pooler_url, **engine_options)
    other_client = create_async_engine(pooler_url)
    try:
        async with pooler.begin() as conn:
            first = (await conn.execute(QUERY, {"n": 1})).one()
        # The statement is now prepared on that server connection, the only one in the
        # pool. Another client's open transaction takes it, so the next transaction has
        # to go to a new one.
        async with other_client.begin() as holder:
            taken = (await holder.execute(QUERY, {"n": 0})).one()
            assert taken.pid == first.pid
            async with pooler.begin() as conn:
                second = (await conn.execute(QUERY, {"n": 2})).one()
    finally:
        await other_client.dispose()
        await pooler.dispose()
    return first, second


async def test_a_prepared_statement_follows_the_client_to_another_server_connection(
    pooler_url: str,
) -> None:
    first, second = await _run_twice_on_different_servers(pooler_url, pool_pre_ping=True)

    assert (first.value, second.value) == (2, 3)
    assert second.pid != first.pid


async def test_without_prepared_statement_support_the_same_round_trip_fails(
    pooler_without_prepared_statements_url: str,
) -> None:
    with pytest.raises(DBAPIError, match=r"prepared statement .* does not exist"):
        await _run_twice_on_different_servers(pooler_without_prepared_statements_url)
