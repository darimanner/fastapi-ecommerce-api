# Testing

> Status: partially implemented
>
> Exists today: pytest-asyncio, httpx `AsyncClient`, testcontainers PostgreSQL, schema built by Alembic migrations plus `alembic check`, per-test transaction rollback, `make test` (`pytest --cov`, 85% gate), and CI via `.github/workflows/ci.yml`. Module tests live in `tests/modules/` and go through HTTP; the `client` fixture swaps both `get_db` and `get_uow` for sessions on the test transaction. The category tree rules have SQL in them, so they are tested against Postgres, including a race of two concurrent moves on real commits. Checkout is tested the same way: ten parallel checkouts for the last unit, a double checkout by one user and a checkout racing an add-to-cart. Status changes are tested on real commits too: a cancel racing mark paid has one winner, and two cancels restock once. The expiry sweep is tested the same way: the expire step racing mark paid and a customer cancel on real commits (`tests/modules/test_orders_concurrency.py`), the task itself with a database error on one order (`tests/modules/test_order_tasks.py`). The rate limiter is tested against a real Redis: the counter in `tests/core/test_rate_limit.py`, the limits through HTTP in `tests/test_rate_limit.py`; `tests/conftest.py` turns it off for all other tests. Metrics and telemetry have their own files, see [Metrics and telemetry](#metrics-and-telemetry); the compose layout and the dashboard are guarded by `tests/test_compose.py` and `tests/test_dashboard.py`, see [Compose layout and dashboard](#compose-layout-and-dashboard). Planned: `FakeUnitOfWork` unit tests for services whose rules need no SQL, polyfactory factories.

> Not built: unit tests with `FakeUnitOfWork` and `FakeRepository`, contract and property tests (`schemathesis`, `hypothesis`), load scenarios in `tests/load/`, and per-layer coverage targets (only the 85% total gate is enforced).

## Structure

```
tests/
├── conftest.py              # global fixtures
├── factories/               # polyfactory factories
│   ├── brand.py
│   └── product.py
├── unit/                    # services with FakeUnitOfWork
│   ├── modules/
│   │   ├── brands/
│   │   │   └── test_service.py
│   │   └── orders/
│   └── core/
└── integration/             # real DB, real HTTP
    ├── conftest.py          # testcontainers fixture
    └── modules/
        └── brands/
            └── test_api.py
```

## Strategy

A pyramid:

- **Many** unit tests (fast, pure)
- **Fewer** integration tests (slow, but realistic)
- **Minimal** e2e / contract tests (brittle, valuable for critical paths)

### Unit

Not built (planned for services whose rules need no SQL; no service is tested this way today):

- Services are tested with `FakeUnitOfWork` and `FakeRepository` (in-memory dict)
- No real DB, no FastAPI
- They cover business rules and edge cases
- Uniqueness and references are not unit-tested: the database constraints own them, so they are tested through HTTP against Postgres
- The order status rules are not in this group either: they are a SQL compare-and-set, so they are tested through HTTP and on real commits against Postgres (`tests/modules/test_orders.py`, `tests/modules/test_orders_concurrency.py`)

### Integration

- HTTP level through `httpx.AsyncClient` with the ASGI transport (no server is started)
- Real Postgres through `testcontainers`
- Migrations are applied to an empty DB at the start of the session
- Each test runs in a transaction with rollback in teardown: isolated and fast

```python
@pytest.fixture(scope="session")
def postgres_container() -> Iterator[PostgresContainer]:
    with PostgresContainer("postgres:18-alpine") as pg:
        yield pg


@pytest.fixture(scope="session")
async def engine(postgres_container: PostgresContainer):
    engine = create_async_engine(postgres_container.get_connection_url())
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest.fixture
async def db_session(engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """Each test runs in a transaction with rollback at the end."""
    async with engine.connect() as conn:
        trans = await conn.begin()
        async with AsyncSession(bind=conn) as session:
            yield session
        await trans.rollback()


@pytest.fixture
async def client(app: FastAPI, db_session: AsyncSession) -> AsyncIterator[AsyncClient]:
    app.dependency_overrides[get_db] = lambda: db_session
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
    app.dependency_overrides.clear()
```

### Metrics and telemetry

Both go through HTTP like the rest, with a few rules because the state is global to the process:

- **Metrics** (`tests/test_metrics.py`, the two counter tests in `tests/modules/test_orders.py`): the Prometheus registry cannot be reset, so tests assert deltas of `REGISTRY.get_sample_value` around a request. They cover the template label (never the id), the shared `unmatched` series, the bounded `method` label, the 429 and 500 counts, probes and `/metrics` not counted, and the pool gauge. The 500 test builds its own app with a route that raises.
- **Traces and logs** (`tests/test_telemetry.py`): OpenTelemetry providers can be set once per process, so one session-scoped fixture installs them with in-memory exporters and every test clears the exporters. Tests check the request span (`http.route`, `request_id`, a SQLAlchemy child span, no span for probes), the sweep span, that no password string reaches an exported span or log record, that the `request.completed` log carries the request span's ids, and the worker and lifespan hooks with stubs. The sampling tests build their own provider at a given ratio (the `sample_at` fixture, with the instrumentors mocked) and send requests through the real app: ratio 0 keeps no request span and still serves the request, ratio 1 keeps it, a sampled or unsampled `traceparent` wins over the ratio, a root span outside a request (the worker's sweep) follows the ratio, `OTEL_TRACES_SAMPLER` is ignored, and the logs of an unsampled request are still exported with a trace id. The settings tests are in `tests/test_settings.py`: the ratio defaults to 1.0, `0`, `0.25` and `1` are accepted, `1.5` and `-0.1` stop startup with the variable name.
- **Dead collector:** the global providers cannot be installed twice, so the closed-port and blackhole cases run the real lifespan in a child process with 3000 spans and logs queued and assert that shutdown takes under 6 s. They add a few seconds to the suite.
- **Do not** `from ecommerce.core.observability.logging import log` in `tests/test_telemetry.py`: pytest probes module attributes at collection, which binds structlog's lazy proxy to whichever processor list exists at that moment. The file reads `app_logging.log` through the module instead.

### Compose layout and dashboard

Two file tests, no database and no running container: they read the files in the repository. One test in `test_compose.py` also runs `docker compose config`, which needs the Compose CLI but no Docker daemon (it passed with `DOCKER_HOST` pointing at a socket that does not exist).

- **`tests/test_compose.py`** reads `compose.yaml`, the `Makefile` and `observability/prometheus.yml` with PyYAML. It fails when a service outside `postgres` and `redis` has no profile (the default start would pull in the stack), when the services of each profile are not exactly the expected ones (the five stack services under `observability`, `node-exporter` and `cadvisor` under `host-metrics`, `pgbouncer` under `pgbouncer`), when an exporter publishes a port or mounts something that is not read-only, when the `node-exporter` or `cadvisor` job in `prometheus.yml` stops discovering its service by DNS name on its port (or gets `static_configs`, which would show red rows without the profile), when `docker compose --profile "*" config` does not list exactly the expected services, when `make host-metrics-up` stops starting both profiles, when `pgbouncer` leaves transaction mode, gets `MAX_PREPARED_STATEMENTS` of 0 or stops waiting for a healthy `postgres`, when `make pgbouncer-up` stops naming the service, when a published port is not of the form `127.0.0.1:${VARIABLE:-default}:port` with the default equal to the container port (loopback only, one variable per published port, and a plain `up` unchanged; `PGBOUNCER_PORT`, 6432 for 5432, is the one listed exception), when Grafana's root URL does not follow `GRAFANA_PORT` or its healthcheck stops using `127.0.0.1:3000` inside the container, when the Prometheus target in the compose `configs` does not follow `APP_PORT` (or `prometheus.yml` has `8000` again, its `file_sd_configs` path differs from the mount target, or the service loses the `app-port` label that makes `up` recreate it), when `make run` does not listen on `APP_PORT`, when an image has no tag or the tag is `latest` (a digest is accepted), and when a stack, exporter or PgBouncer service is missing from the `Makefile` (so `make obs-down`, `make host-metrics-down` or `make pgbouncer-down` would leave it running; a name that appears only in a comment would pass). It does not start the stack.
- **`tests/test_dashboard.py`** reads the dashboards in `observability/grafana/dashboards/` (`ecommerce-api.json`, `host.json`). It checks that each dashboard uid equals its file name, that every datasource uid of a panel, a target or the variable is `prometheus`, `tempo` or `loki` (the test holds these names, it does not read `datasources.yaml`), that every metric name in a Prometheus query of the API dashboard exists in the app's registry with the suffix its type allows (`_total` for a counter, `_bucket`, `_sum` and `_count` for a histogram, none for a gauge), and that every label in a matcher or a `by (...)` is one the metrics have. The Host dashboard queries the exporters, which the test cannot import, so it is checked against a list of series (and labels) written in the test, each queried once on a running node-exporter 1.13.1 and cAdvisor 0.61.1: a typo fails it, but a series renamed by an exporter upgrade does not. That catches a renamed metric or a typo before it shows up as "No data". It does not run Grafana or the queries: the panels were checked live against the running stack.

Two more tests belong to the optional PgBouncer profile ([ADR-0013](../adr/0013-pgbouncer-optional-profile.md)):

- **`tests/test_pgbouncer.py`** starts PostgreSQL and the `pgbouncer` service on one Docker network from the image and settings in `compose.yaml` (so it tests what ships; Docker required). It runs one statement through a SQLAlchemy engine, then holds that statement's server connection with another client's open transaction (the test asserts it got the same backend pid), so the next transaction has to run on a new server connection, and expects the right result from a different backend pid. Nothing is killed and nothing sleeps: the second connection is forced by the held first one. A second PgBouncer with `MAX_PREPARED_STATEMENTS=0` must fail the same round trip, which shows the first test can fail. It also runs the service's healthcheck command inside a container: it must pass with the right login and fail when PgBouncer is given a wrong `DB_PASSWORD` (`pg_isready` passes in that case, which is why the healthcheck logs in). It does not run the app's own engine or a load: the numbers in the ADR came from scratch runs that are not in the repository.
- **`tests/test_migration_url.py`** runs `alembic upgrade` with the engine factory replaced by one that records its URL and stops, and checks that `migrations/env.py` connects to `DATABASE__MIGRATION_URL` when set and to `DATABASE__URL` when not. No database is needed.

### Contract / E2E

Not built, optional:

- `schemathesis`: fuzz testing based on the OpenAPI schema; catches mismatches between the documentation and actual behavior
- `hypothesis`: property-based tests for critical services (for example, invariants of the order `TRANSITIONS` graph)

## Test Data

`polyfactory` is a modern alternative to `factory_boy`, with Pydantic + SQLAlchemy support:

```python
from polyfactory.factories.sqlalchemy_factory import SQLAlchemyFactory


class BrandFactory(SQLAlchemyFactory[Brand]):
    __model__ = Brand
    __set_relationships__ = True
```

Usage:

```python
async def test_list_products_filters_by_brand(client, db_session):
    nike = await BrandFactory.create_async(name="nike", session=db_session)
    adidas = await BrandFactory.create_async(name="adidas", session=db_session)
    await ProductFactory.create_batch_async(3, brand_id=nike.id, session=db_session)
    await ProductFactory.create_batch_async(2, brand_id=adidas.id, session=db_session)
    await db_session.commit()

    response = await client.get(f"/api/v1/products?brand_id={nike.id}")
    assert response.status_code == 200
    assert len(response.json()["items"]) == 3
```

## Coverage

`pytest-cov` with a threshold in CI:

```bash
uv run pytest --cov   # fail_under = 85 is set in pyproject.toml
```

Targets by layer (not enforced, the gate is the 85% total):

| Layer | Coverage |
|-------|----------|
| Service | 95%+ (all business logic) |
| Repository | 80%+ (via integration) |
| Router | 70-80% (almost no logic there) |
| Core / Infrastructure | 90%+ |

## Anti-patterns

- **Do not mock SQLAlchemy**: a mock is detached from reality ("the test passes, prod fails")
- **Do not use sqlite-in-memory** for tests of Postgres-specific code: dialects diverge (JSONB, ARRAY, UUID)
- **Do not share state between tests**: flaky Fridays; every test must work in any order
- **Do not run integration tests without cleanup**: use a fixture with rollback or truncate

## CI

```yaml
- uv sync --locked
- make audit   # pip-audit over the locked runtime dependencies
- make check   # pre-commit: ruff check and format, mypy --strict, uv lock check
- make test    # pytest --cov, fails below 85%
- docker compose --profile observability config --quiet
- docker build .
```

Tests with testcontainers require Docker on the CI runner, which is standard for GitHub Actions Ubuntu.

## Performance & Load

*Not built.* There is no `tests/load/`; the load runs behind the numbers in [Observability](observability.md) were ad hoc. The plan, not part of unit/integration, optional:

- `locust` or `k6` scenarios
- Run manually or once a week in CI
- Check the SLO (p95 < 200ms, error rate < 0.1%)
