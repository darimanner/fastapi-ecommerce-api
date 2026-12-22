import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta

from redis.asyncio import Redis
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from ecommerce.cache import get_catalog_counts
from ecommerce.config.settings import settings
from ecommerce.core.db.model import Base
from ecommerce.core.observability.logging import log
from ecommerce.modules.brands.models import Brand
from ecommerce.seed import seed_catalog
from ecommerce.uow import AppUnitOfWork

RETRY_SECONDS = 60
_HOUR = timedelta(hours=1)


def last_reset(now: datetime) -> datetime:
    """The latest scheduled reset at or before `now`."""
    slot = now.replace(minute=settings.demo.reset_minute, second=0, microsecond=0)
    return slot if slot <= now else slot - _HOUR


def next_reset(now: datetime) -> datetime:
    return last_reset(now) + _HOUR


async def reset_if_due(engine: AsyncEngine, redis: Redis) -> bool:
    """Wipe every application table and seed the catalog, once per hourly slot.

    One transaction: a request waits for it and never sees an empty catalog, and a
    failure keeps the old data.
    """
    async with engine.begin() as conn:
        # During a deploy the old and the new instance overlap.
        await conn.execute(
            text("SELECT pg_advisory_xact_lock('brands'::regclass::oid::bigint)")
        )
        # The catalog's own age is the marker, so there is no second state to lose.
        seeded_at = await conn.scalar(select(func.min(Brand.created_at)))
        if seeded_at is not None and seeded_at >= last_reset(datetime.now(UTC)):
            return False
        # No CASCADE: a table the metadata does not know must stop the reset.
        tables = ", ".join(table.name for table in Base.metadata.sorted_tables)
        await conn.execute(text(f"TRUNCATE {tables}"))
        # The seed commits many times; here each commit is a savepoint.
        sessions = async_sessionmaker(
            conn, join_transaction_mode="create_savepoint", expire_on_commit=False
        )
        await seed_catalog(
            AppUnitOfWork(sessions),
            get_catalog_counts(redis),
            settings.catalog.max_category_depth,
        )
    log.info("demo.reset")
    return True


async def _reset_every_hour(engine: AsyncEngine, redis: Redis) -> None:
    while True:
        now = datetime.now(UTC)
        await asyncio.sleep((next_reset(now) - now).total_seconds())
        while True:
            try:
                await reset_if_due(engine, redis)
                break
            except Exception:
                # Any escape would end the task, and the resets with it, silently.
                log.exception("demo.reset_failed")
                await asyncio.sleep(RETRY_SECONDS)


@asynccontextmanager
async def hourly_reset(engine: AsyncEngine, redis: Redis) -> AsyncGenerator[None]:
    """Reset before serving if one was missed while asleep, then on schedule."""
    await reset_if_due(engine, redis)
    task = asyncio.create_task(_reset_every_hour(engine, redis))
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
