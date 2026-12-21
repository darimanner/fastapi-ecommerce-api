# Database

> Status: partially implemented

Implemented: `Base` with the naming convention, sessions, `TimestampMixin`, `UUIDPrimaryKeyMixin`, the generic repository, Unit of Work, pagination, database error mapping, the category tree queries, the product listing query, and the cart tables with their upserts (one cart per user, one line per variant), and the order tables with the checkout reservation, the status changes and the expiry sweep, and an optional PgBouncer compose profile. Not built: the soft delete, audit and versioned mixins; their sections describe a design.

## Base & Naming Convention

`Base` (`src/ecommerce/core/db/model.py`) defines `MetaData` with a naming convention for all constraints:

```python
convention = {
    "ix": "ix_%(table_name)s_%(column_0_N_name)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}
```

Without it Alembic generates random names, and the migrations diff diverges between environments.

## Type Mapping

```python
type_annotation_map = {datetime.datetime: DateTime(timezone=True)}
```

All datetimes are timezone-aware UTC. JSONB columns name the type explicitly (`mapped_column(JSONB)`).

Money is an `int` in minor units (cents) of the one store currency, never `float` or `Decimal`: sums and comparisons are exact, and Postgres guards the invariant with `CHECK (price >= 0)`. Orders snapshot the unit price, so a later price change never rewrites history. Order totals are `BIGINT`, because a sum of `int` prices times quantities can pass 2^31.

## Catalog Tables

- `products`: `brand_id` (nullable) and `category_id` are indexed FKs without an ON DELETE action, so deleting a brand or category that still has products is a 409.
- `product_variants`: `sku` unique, `price` and `stock` with `CHECK >= 0`, `options` JSONB (`{"size": "M"}`) with `UNIQUE (product_id, options)` and a GIN index for `@>` filters, see [ADR-0005](../adr/0005-variant-options-jsonb.md). `product_id` is `ON DELETE CASCADE`: variants are part of the product.

The public listing (`ProductRepository.list_public`) joins each product to a `LATERAL` `min(price)` over its variants that match the option filter (served by the `(product_id, options)` index), so the price filters and sorts apply to the lowest matching price, and a `newest` page prices only the rows it reads instead of aggregating the whole variants table. Prices and stock are capped at the `INTEGER` range in the schemas, so an oversized value is a 422, not a database error. The category filter walks the subtree with a recursive CTE over a bare `table("categories", ...)`, so the products module never imports the categories module.

## Cart Tables

- `carts`: one row per user, `user_id` unique and `ON DELETE CASCADE`. `CartRepository.ensure` creates it with a single `INSERT ... ON CONFLICT DO UPDATE ... RETURNING id`, so concurrent first requests share one row.
- `cart_items`: `UNIQUE (cart_id, variant_id)` and `CHECK (quantity > 0)`; `cart_id` and `variant_id` are `ON DELETE CASCADE` (the `variant_id` index serves the cascade), so a deleted variant drops out of carts. Adding is an upsert that increments the quantity, so concurrent adds never lose an update.

A line holds no price: the cart reads the variant's current price and stock on every request. Stock is checked softly (a resulting quantity above stock is a 409) and nothing is reserved; snapshots and reservation belong to checkout (see below).

## Order Tables

- `orders`: `user_id` references `users` with no cascade, so a user with orders cannot be deleted and the history is kept. `status` is `String(20)` with `CHECK (status IN ('pending', 'paid', 'shipped', 'delivered', 'cancelled'))`; new orders are `pending` and the transitions are described below. `total` is `BIGINT` with `CHECK (total >= 0)`, `currency` comes from `ORDERS__CURRENCY` (default `USD`), `expires_at` is `now + ORDERS__RESERVATION_TTL` (default 15 minutes; a pending order past `expires_at` is cancelled by the expiry sweep, see [Reservation expiry](#reservation-expiry)). The index `(user_id, id)` serves the per-user keyset list, newest first. The partial index on `(expires_at) WHERE status = 'pending'` serves the sweep and holds only the pending orders.
- `order_items`: `order_id` is `ON DELETE CASCADE`, `variant_id` is `ON DELETE RESTRICT` (both indexed; the `variant_id` index serves the restriction check), `CHECK (quantity > 0)`. `sku`, `product_name` and `unit_price` are snapshots taken at checkout, so the order survives later catalog edits. Options are not snapshotted.

A variant that was ever ordered cannot be deleted: the delete is a 409, and deleting its product is a 409 too, because the cascade to its variants hits the restriction. Deactivate the product instead.

`OrderService.checkout` (`POST /api/v1/orders`, no body, 201 with the order and its items) runs in one Unit of Work. It locks the cart row, then the cart lines (`FOR UPDATE OF cart_items`), the same order as add-to-cart. It then reserves each line with `UPDATE product_variants SET stock = stock - :q WHERE id = :id AND stock >= :q`, in variant id order, inserts the order and its items and empties the cart. An empty cart is a 409 "Cart is empty"; a line whose product is inactive or whose stock is short is a 409 "Some items are unavailable" with every failing variant id in `unavailable`. Both are raised before the commit, so nothing stays reserved and the cart is unchanged. Price and `is_active` are read without locking variants or products, so an admin edit in the same millisecond can race with a checkout; this is accepted. The reasoning and the rejected alternatives are in [ADR-0007](../adr/0007-stock-reservation-conditional-update.md).

`GET /api/v1/orders` lists the caller's orders with keyset pages, newest first; `GET /api/v1/orders/{id}` returns one with its items, and another user's order is a 404.

### Order status changes

The allowed changes are the `TRANSITIONS` map in `modules/orders/models.py`: `pending -> paid -> shipped -> delivered`, plus `pending -> cancelled` and `paid -> cancelled`; `delivered` and `cancelled` are final. A customer can only cancel their own pending order (`POST /api/v1/orders/{id}/cancel`); another user's order is a 404. An admin makes any listed change with `PATCH /api/v1/admin/orders/{id}` and `{"status": "<target>"}`, and lists or reads any order with `GET /api/v1/admin/orders?status=` (keyset pages, newest first) and `GET /api/v1/admin/orders/{id}`. Payments do not exist yet: an admin marks an order paid.

An illegal change is a 409 "Cannot change status from <current> to <target>" with `current_status` in the problem body. There is no read-then-check: each change is one compare-and-set `UPDATE orders SET status = :target WHERE id = :id AND status IN (<allowed sources>) RETURNING id`, so racing changes (a cancel against mark paid, two cancels, the expiry sweep) have exactly one winner, and the loser gets the 409. The update also takes the row lock, so the orders row is locked first. A cancel from `pending` or `paid` then gives the stock back in the same transaction, one `UPDATE product_variants SET stock = stock + :q` per item in variant id order, the same order checkout reserves in, so a cancel and a checkout cannot deadlock; two cancels restock once, because only the winner restocks.

### Reservation expiry

A Taskiq task sweeps once a minute ([Caching & Background Tasks](caching-and-tasks.md#reservation-expiry-sweep), [ADR-0008](../adr/0008-reservation-expiry-periodic-sweep.md)):

- Overdue query: `SELECT id FROM orders WHERE status = 'pending' AND expires_at < :now ORDER BY expires_at LIMIT :limit`, with `:now` passed in from Python (`datetime.now(UTC)`) and `:limit` = `EXPIRE_BATCH` (500). The partial index above covers it.
- One transaction per order: the same compare-and-set `pending -> cancelled` as a customer cancel, then the restock only if it won, then commit. The lock order is the same as a customer cancel, so the sweep cannot deadlock against checkout, and a database error on one order does not roll back the others.
- Racing a mark paid or a customer cancel on the same order, exactly one wins. If the sweep wins, the order is `cancelled` and the stock is back (once); if mark paid wins, the order stays `paid` and the stock stays reserved. The timing is not exact: an overdue order stays `pending`, and may be marked paid, until the next run, up to a minute after `expires_at`.

## Mixins

All live in `src/ecommerce/core/db/mixins/` and are applied as needed.

### UUIDPrimaryKeyMixin

```python
id: Mapped[uuid.UUID]  # primary key, default=uuid.uuid7
```

UUIDv7 keys are not enumerable in public URLs and stay time-ordered, so index inserts are local and keyset pagination can order by `id`. See [ADR-0002](../adr/0002-uuid7-primary-keys.md).

### TimestampMixin

```python
created_at: Mapped[datetime]  # server_default=func.now()
updated_at: Mapped[datetime]  # server_default=func.now(), onupdate=func.now()
```

### SoftDeleteMixin

```python
deleted_at: Mapped[datetime | None]
```

In ecommerce this is **mandatory** for `Order`, `Product`, `User`: they must not be physically deleted. The base repository filters `deleted_at IS NULL` by default. The `with_deleted()` method returns a query without the filter, for the admin panel.

### AuditMixin

```python
created_by: Mapped[UUID | None]  # FK to users.id
updated_by: Mapped[UUID | None]
```

Who created / changed the record. It is filled in `SQLAlchemyRepository` through `contextvars` (`current_user_id`), which a middleware sets.

### VersionedMixin (optional)

```python
version: Mapped[int]  # version_id_col=True in the mapper
```

Optimistic locking, for rare high-contention tables (inventory, balance).

## Sessions

`src/ecommerce/core/db/sessions.py`:

```python
engine = create_async_engine(
    str(settings.database.url),
    pool_pre_ping=True,
    pool_size=settings.database.pool_size,
    max_overflow=settings.database.max_overflow,
    pool_timeout=settings.database.pool_timeout,
    hide_parameters=not settings.logger.debug,
)
session_factory = async_sessionmaker(engine, expire_on_commit=False)


async def get_db() -> AsyncIterator[AsyncSession]:
    async with session_factory() as session:
        yield session


DbSession = Annotated[AsyncSession, Depends(get_db)]
```

Important:

- `expire_on_commit=False` is critical for async, otherwise reading attributes after a commit triggers implicit IO
- `pool_pre_ping=True` checks the connection before use (protection against closed connections)
- The pool is per process: `DATABASE__POOL_SIZE`, `DATABASE__MAX_OVERFLOW` and `DATABASE__POOL_TIMEOUT` default to SQLAlchemy's 5, 10 and 30 seconds. Every API process, the worker and the scheduler each hold their own pool, so their `pool_size + max_overflow` summed must stay below the PostgreSQL `max_connections` (100 by default), or below PgBouncer's `max_client_conn` when one sits in front

### Behind PgBouncer (optional)

`make pgbouncer-up` starts PgBouncer next to PostgreSQL (profile `pgbouncer`, [ADR-0013](../adr/0013-pgbouncer-optional-profile.md)). Nothing uses it by default. To use it, point the app at port 6432 and keep migrations on PostgreSQL:

```bash
DATABASE__URL=postgresql+asyncpg://app:app@localhost:6432/app
DATABASE__MIGRATION_URL=postgresql+asyncpg://app:app@localhost:5432/app
```

It pays off with many processes, not with a few: with 4 API workers the direct path held 20 to 23 PostgreSQL connections and PgBouncer 19 to 20, at 7 to 9% less throughput; with 24 workers the direct path reached 59 to 89 and failed with `too many clients`, PgBouncer stayed at 16 to 20. Lowering `DATABASE__POOL_SIZE` is the first thing to try.

How the Python pool behaves behind it:

- The pool stays (`QueuePool`, `pool_pre_ping`). Its connections now go to PgBouncer, which is cheap to hold; PgBouncer's `default_pool_size` (20) is what reaches PostgreSQL. `NullPool`, the usual advice for PgBouncer, lost about 25% of the throughput at 50 clients because every request opens a connection.
- The sizes mean something else: the sum of `pool_size + max_overflow` over all processes must stay below PgBouncer's `max_client_conn` (1000 in the profile, 100 is PgBouncer's own default), and `default_pool_size` below PostgreSQL's `max_connections`.
- asyncpg prepares statements per connection (SQLAlchemy caches 100 per connection). In transaction mode that works only because PgBouncer tracks them: `max_prepared_statements` above 0, 200 in the profile. At 0, 1652 of 3000 requests failed. `tests/test_pgbouncer.py` runs a statement in two transactions on two server connections to keep it so.
- Nothing session-level survives transaction pooling (session advisory locks, `LISTEN`, `SET`). The category guard uses `pg_advisory_xact_lock`, which lives in one transaction.
- When PostgreSQL runs out of connections (SQLSTATE `53300`) the app answers 503, see [Error Handling](error-handling.md#database-errors). PgBouncer's own limits (`max_client_conn`, `query_wait_timeout`) are not mapped and still give 500.

## Repository

`SQLAlchemyRepository[ModelT]` in `infrastructure/repository.py` implements the `Repository[T]` Protocol from `interfaces/repository.py` for any model with `UUIDPrimaryKeyMixin`:

| Method | Notes |
|--------|-------|
| `get(entity_id)` | `None` when missing; the service decides whether that is a 404 |
| `add(entity)`, `update(entity, values)`, `delete(entity)` | flush immediately, so constraint errors surface inside the service call; `update` raises `ValueError` on a key that is not a mapped field |
| `add_many(rows)` | one `INSERT ... RETURNING` for the whole batch, never a loop of `add`; rows come back in input order |
| `delete_many(entity_ids)` | one `DELETE ... WHERE id IN (...)`; returns how many rows existed and were deleted |
| `list_offset(limit, offset)`, `list_after(after, limit)` | return a `Slice`, see [Pagination](#pagination) |

Module repositories subclass it, set `model`, and build filtered queries through the protected `_slice(stmt, limit)` helper.

## Unit of Work

See [Layers & Flow](layers-and-flow.md#unit-of-work). Services receive a Unit of Work, not a session.

`UnitOfWork` in `interfaces/unit_of_work.py` declares `async with`, `commit()` and `rollback()`. `SQLAlchemyUnitOfWork` in `infrastructure/unit_of_work.py` opens a session from the injected factory on enter, calls `_init_repositories()` so subclasses can attach their repositories, and closes the session on exit, which rolls back anything not committed explicitly.

## Migrations

```bash
uv run alembic revision --autogenerate -m "add orders table"
uv run alembic upgrade head
uv run alembic downgrade -1
```

- Alembic is configured in `pyproject.toml` (`[tool.alembic]`), with `post_write_hooks` running `ruff check --fix` and `ruff format`, so migrations are formatted automatically
- `migrations/env.py` calls `import_all_models()`, which walks `src/ecommerce/modules/*/models.py` and calls `importlib.import_module`, so Alembic sees all tables without a manual list
- `TimestampMixin` sets `eager_defaults`: server-set `created_at`/`updated_at` come back through `RETURNING`, so an entity stays readable after the Unit of Work has closed its session
- Migrations run as a **separate CI/CD step**, not at app startup, otherwise several pods would try to migrate in parallel
- `DATABASE__MIGRATION_URL` (optional) is the URL migrations connect to; unset, they use `DATABASE__URL`. Set it when the app goes through a transaction pooler, so DDL reaches PostgreSQL directly

## Category tree

`categories.parent_id` is an adjacency list. Depth is limited by the `catalog.max_category_depth` setting (default 5), not by the schema. When a write sets a new parent, `CategoryService` takes a transaction-scoped advisory lock (`pg_advisory_xact_lock`), walks from the new parent to the root with a recursive CTE, and rejects the move with 409 if the node itself is on that path (a cycle) or if parent depth plus the node's subtree height exceeds the limit. The lock makes two concurrent moves check one after the other. See [ADR-0004](../adr/0004-category-tree-adjacency-list.md).

## Pagination

List endpoints never run `count(*)`: on large tables it is a full scan on every page. Repositories fetch `limit + 1` rows and return a `Slice(items, has_next)`. See [ADR-0003](../adr/0003-pagination-without-count.md).

Two strategies in `core/pagination/`, both with `limit` from 1 to 100 (default 20), used as `Annotated[OffsetParams, Query()]`:

- **Offset** (`OffsetParams`, `Page[T]`): small reference tables and admin lists
- **Cursor** (`CursorParams`, `CursorPage[T]`): large tables (products, orders); keyset on the sort key plus `id`, so deep pages cost the same as the first

```python
class Page[T](BaseModel):
    items: list[T]
    has_next: bool
    total: int | None = None  # only where a cached exact total exists


class CursorPage[T](BaseModel):
    items: list[T]
    next_cursor: str | None
    total: int | None = None  # same rule
```

The cursor is an opaque urlsafe base64 of a JSON list of key values, at most 512 characters. `decode_cursor` rejects anything malformed with a 422; `decode_id_cursor` additionally requires a single UUID, the key `list_after` takes.

The product listing keys its cursor by sort: `newest` is `[id]` (UUIDv7 grows with creation time, so `id DESC` is newest first), the price sorts are `[price, id]` compared as a row value, `(price, id) > (:price, :id)`. A cursor from a page with another sort is a 422. The `total` comes from the count cache, see [Caching](caching-and-tasks.md#count-cache).

`Page.from_slice(slice_, adapter)` and `CursorPage.from_slice(slice_, adapter, key)` convert the whole slice with one module-level `TypeAdapter(list[Schema])` call (`from_attributes=True`), never `model_validate` per row.

## Behavior on DB errors

- `IntegrityError` (unique, foreign key, check, not null) is mapped centrally to 409 or 422, see [Error Handling](error-handling.md#database-errors)
- Transactions are rolled back when the Unit of Work exits without `commit()`, including on any exception
