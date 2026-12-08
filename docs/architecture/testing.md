# Testing

> Status: partially implemented
>
> Exists today: pytest-asyncio, httpx `AsyncClient`, testcontainers PostgreSQL, schema built by Alembic migrations plus `alembic check`, per-test transaction rollback, `make test` (`pytest --cov`, 85% gate), and CI via `.github/workflows/ci.yml`. Module tests live in `tests/modules/` and go through HTTP; the `client` fixture swaps both `get_db` and `get_uow` for sessions on the test transaction. The category tree rules have SQL in them, so they are tested against Postgres, including a race of two concurrent moves on real commits. Checkout is tested the same way: ten parallel checkouts for the last unit, a double checkout by one user and a checkout racing an add-to-cart. Status changes are tested on real commits too: a cancel racing mark paid has one winner, and two cancels restock once. The expiry sweep is tested the same way: the expire step racing mark paid and a customer cancel on real commits (`tests/modules/test_orders_concurrency.py`), the task itself with a database error on one order (`tests/modules/test_order_tasks.py`). The rate limiter is tested against a real Redis: the counter in `tests/core/test_rate_limit.py`, the limits through HTTP in `tests/test_rate_limit.py`; `tests/conftest.py` turns it off for all other tests. Metrics and telemetry have their own files, see [Metrics and telemetry](#metrics-and-telemetry). Planned: `FakeUnitOfWork` unit tests for services whose rules need no SQL, polyfactory factories.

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

Planned, for services whose rules need no SQL:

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
- **Traces and logs** (`tests/test_telemetry.py`): OpenTelemetry providers can be set once per process, so one session-scoped fixture installs them with in-memory exporters and every test clears the exporters. Tests check the request span (`http.route`, `request_id`, a SQLAlchemy child span, no span for probes), the sweep span, that no password string reaches an exported span or log record, that the `request.completed` log carries the request span's ids, and the worker and lifespan hooks with stubs. The settings tests are in `tests/test_settings.py`.
- **Dead collector:** the global providers cannot be installed twice, so the closed-port and blackhole cases run the real lifespan in a child process with 3000 spans and logs queued and assert that shutdown takes under 6 s. They add a few seconds to the suite.
- **Do not** `from ecommerce.core.observability.logging import log` in `tests/test_telemetry.py`: pytest probes module attributes at collection, which binds structlog's lazy proxy to whichever processor list exists at that moment. The file reads `app_logging.log` through the module instead.

### Contract / E2E

Optional:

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
uv run pytest --cov=ecommerce --cov-fail-under=85 --cov-report=term-missing
```

Targets by layer:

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
- ruff check .
- ruff format --check .
- mypy src/ecommerce
- pytest --cov=ecommerce --cov-fail-under=85
- pip-audit
```

Tests with testcontainers require Docker on the CI runner, which is standard for GitHub Actions Ubuntu.

## Performance & Load

Not part of unit/integration, but lives in `tests/load/` (optional):

- `locust` or `k6` scenarios
- Run manually or once a week in CI
- Check the SLO (p95 < 200ms, error rate < 0.1%)
