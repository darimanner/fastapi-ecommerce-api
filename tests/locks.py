import asyncio

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession


async def wait_until_blocked(conn: AsyncConnection | AsyncSession) -> None:
    """Return once some session waits for a lock; callers bound it with a timeout."""
    # pg_locks is read live, unlike pg_stat_activity inside a transaction.
    stmt = text("SELECT count(*) FROM pg_locks WHERE NOT granted")
    while not await conn.scalar(stmt):  # noqa: ASYNC110  polling Postgres, no event
        await asyncio.sleep(0.02)
