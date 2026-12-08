# Caching & Background Tasks

> Status: partially implemented

Implemented: Redis (`core/redis.py`), the count cache (`core/counts.py`) and background tasks (`core/tasks.py`, the reservation expiry sweep in `modules/orders/tasks.py`). Planned: the `CacheBackend` abstraction, entity caching, HTTP caching and tasks that send email or webhooks.

## Count cache

The storefront product listing returns an exact `total` without `count(*)` per page ([ADR-0003](../adr/0003-pagination-without-count.md)). `VersionedCounts(redis, namespace)` caches one total per filter set:

- Key: `counts:<namespace>:<version>:<sha256 of the filters>`, TTL one hour. Sort, limit and cursor are not part of the filters, so every page of one listing shares a total.
- Invalidation: `bump()` runs `INCR counts:<namespace>:version` after every commit that can change a total. Old keys are never read again and expire by TTL; there is no `SCAN`/`DEL` over patterns.
- Order: the version is read before the count query. If a write commits after that read, its bump retires the key, so a total that misses the write is never served once the bump has run. Between a commit and its bump (one Redis round trip) the old total may still be served.
- Connections: the cache is read and written outside the Unit of Work; only a cache miss opens a session, for the count query itself. A slow Redis never pins a pooled database connection.
- Key space: every distinct filter set is a key, so a client walking many price ranges creates many short-lived keys and count queries. The TTL bounds the memory; [rate limiting](rate-limiting.md) bounds the queries.
- Writers: `CRUDService._after_write()` bumps for products, variants and categories (a category move changes which products a category filter covers). The services get the `catalog` instance through `CatalogCounts` (`src/ecommerce/cache.py`), so modules share a namespace without importing each other.
- Redis down: reads return `total: null` (the page itself still works), a failed bump logs `counts.bump_failed` and totals may be stale for up to the TTL. The client has 1 s socket timeouts, so a hung Redis slows a request instead of hanging it.

## Cache

### Abstraction

```python
# interfaces/cache.py
class CacheBackend(Protocol):
    async def get(self, key: str) -> bytes | None: ...
    async def set(self, key: str, value: bytes, ttl: int | None = None) -> None: ...
    async def delete(self, key: str) -> None: ...
    async def delete_pattern(self, pattern: str) -> int: ...
    async def ping(self) -> bool: ...
```

Implementations:

- `core/cache/redis.py`: `RedisCache(redis.asyncio.Redis)`
- `core/cache/memory.py`: `InMemoryCache` for unit tests

Services depend on `CacheBackend`, not on Redis. This makes it possible to:

- Swap in the in-memory cache in tests
- Move to another backend (Memcached, Hazelcast) without touching services

### Usage

```python
class ProductService:
    def __init__(self, uow: UnitOfWork, cache: CacheBackend) -> None:
        self._uow = uow
        self._cache = cache

    async def get(self, id: int) -> Product | None:
        if cached := await self._cache.get(f"product:{id}"):
            return ProductRead.model_validate_json(cached)
        async with self._uow:
            product = await self._uow.products.get(id)
        if product:
            await self._cache.set(
                f"product:{id}",
                ProductRead.model_validate(product).model_dump_json().encode(),
                ttl=300,
            )
        return product
```

### Invalidation via events

Event subscribers clear the cache:

```python
async def invalidate_product_cache(event: ProductUpdated) -> None:
    await cache.delete(f"product:{event.product_id}")
    await cache.delete_pattern("product:list:*")
```

This keeps cache invalidation separate from ProductService: it knows nothing about the cache except for reading.

### What NOT to cache

- User-specific data with PII (or with an explicit `user_id` in the key and a short TTL)
- Data sensitive to staleness (inventory counts, balance)
- Results with a wide spread of keys (cache miss > cache hit)

### HTTP caching

For GET endpoints: ETag + `Cache-Control`. A middleware computes a hash of the response body, sets `ETag`, and returns `304` on the next request with `If-None-Match`. This reduces load on the DB, not on the CDN.

## Background Tasks

### Broker, worker and scheduler

`Celery` is synchronous at its roots, with async bolted on. **Taskiq** is async-native, with no legacy. `core/tasks.py` holds the generic parts:

- `broker`: a `RedisStreamBroker` on `settings.redis.url` (acknowledged delivery). There is no result backend: no task returns a value anyone reads.
- `scheduler`: a `TaskiqScheduler` with a `LabelScheduleSource`, so a task carries its own schedule in its `schedule` label.
- `WORKER_STARTUP` sets up logging the way `main.py` does and starts telemetry as `{app name}-worker` (a no-op without `TELEMETRY__ENDPOINT`; SQLAlchemy is traced, Redis is not, see [Observability](observability.md#the-worker)); `WORKER_SHUTDOWN` disposes the database engine and flushes telemetry.

The tasks themselves live in the modules (`modules/orders/tasks.py`) and are entrypoints like routers: they build the service from `get_uow()` and call it. The API process never imports `core/tasks.py`, so it never starts a broker.

### Reservation expiry sweep

`expire_orders` (`modules/orders/tasks.py`) has the schedule label `{"cron": "* * * * *"}`: the scheduler sends it once a minute (the period counts from the scheduler's start, not from the top of the minute). It cancels pending orders whose `expires_at` has passed and returns their stock, using the status compare-and-set of [Order status changes](database.md#order-status-changes):

1. `OrderService.overdue(now)` lists the ids of orders with `status = 'pending' AND expires_at < :now`, oldest `expires_at` first, at most `EXPIRE_BATCH` (500) per run. `now` is `datetime.now(UTC)`, the clock that set `expires_at` at checkout. The rest wait for the next run. A partial index serves the query (see [Order Tables](database.md#order-tables)).
2. For each id, `OrderService.expire(id)` runs in its own Unit of Work: the CAS `pending -> cancelled`, then the restock only if this call won, then commit. An order that was paid or cancelled in the meantime loses the CAS and is skipped without an error.
3. One transaction per order means the same lock order as a customer cancel (the orders row, then that order's items in variant id order), so the sweep cannot deadlock against checkout, and one failing order does not roll back the others. A `DBAPIError` (for example a deadlock) is logged as the `orders.expire_failed` warning with `order_id` and `error`, and the run goes on. The catch is in the task, not in the service.
4. After the loop the task logs `orders.expired` with `count` when at least one order was cancelled.

What this means for behavior:

- Expiry takes effect when the sweep runs, up to a minute after `expires_at`. Until then the order is still `pending` and its stock is still reserved, so it can still be marked paid; the status CAS picks one winner. If the sweep wins, the admin gets a 409 with `current_status=cancelled`.
- A lost scheduler message is made up by the next run, which picks up whatever is still overdue. A duplicate message is harmless: the second expiry of an order loses the CAS. See [ADR-0008](../adr/0008-reservation-expiry-periodic-sweep.md).
- The stream is capped at about 1000 messages. Trimmed or old unacknowledged messages are dropped, and the sweep does not care: the next run picks up whatever is still overdue.
- If the worker is down while the scheduler runs, the missed minutes queue up and replay as a short burst of no-op runs when it comes back; the CAS makes them harmless.
- The task logs nothing when there is no work, so an idle worker and a dead one look the same: the worker has no metrics endpoint. With `TELEMETRY__ENDPOINT` set, every run still produces an `orders.expire_sweep` span.

### FastAPI BackgroundTasks vs Taskiq

| | `BackgroundTasks` | Taskiq |
|--|------------------|--------|
| Where it runs | in the same process after the response | separate worker |
| Persistent | no: lost on restart | yes, as durable as the broker |
| Retry | no | yes (middleware, not used here) |
| Good for | best-effort logs, lightweight operations | scheduled sweeps, email, webhooks, reports |

**Rule**: if the task matters, use Taskiq. If "it's fine without it", use `BackgroundTasks`. Nothing uses `BackgroundTasks` today.

### Alternatives

- **ARQ**: a simple Redis-only async queue. If the broker is already Redis and complex routing is not needed, a fine choice with less boilerplate
- **Celery**: only if there is legacy code or you need features Taskiq lacks
- **Dramatiq**: sync-only, not suitable for an async stack

### Running it

Redis must be up (`make up`).

```bash
make worker      # taskiq worker ecommerce.core.tasks:broker ecommerce.modules.orders.tasks
make scheduler   # taskiq scheduler ecommerce.core.tasks:scheduler ecommerce.modules.orders.tasks
```

Run exactly one scheduler: every instance publishes every task, so two schedulers send each sweep twice (harmless for the sweep, wasteful for a task that is not idempotent). Workers scale freely. Both commands take the tasks module as an argument because tasks register on import: a new tasks module must be added to both `make` targets. In production: [Deployment](deployment.md#background-worker-and-scheduler).

### Idempotency

Tasks **must be idempotent**: the broker may deliver a message twice. The sweep gets that from the database (the CAS), with no key or flag of its own, and needs no retry setting: the next run is the retry. A task with a side effect outside the database, such as sending an email, needs its own guard, for example an idempotency key in Redis with a TTL. Such tasks are planned; none exist yet.
