import asyncio
import uuid

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import Update, delete, insert, select, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import (
    AsyncConnection,
    AsyncEngine,
    AsyncSession,
    create_async_engine,
)

from ecommerce.core.exceptions.base import AppError
from ecommerce.core.exceptions.db import map_integrity_error, map_transient_error
from ecommerce.core.exceptions.handlers import register_exception_handlers
from tests.core.scratch import Widget
from tests.locks import wait_until_blocked


async def flush_error(session: AsyncSession, *widgets: Widget) -> IntegrityError:
    session.add_all(widgets)
    with pytest.raises(IntegrityError) as caught:
        await session.flush()
    return caught.value


def field_of(error: AppError) -> object:
    errors = error.extra["errors"]
    assert isinstance(errors, list)
    return errors[0]["field"]


async def test_unique_violation_is_409_without_value(db_session: AsyncSession) -> None:
    db_session.add(Widget(name="secret-name"))
    await db_session.flush()

    error = map_integrity_error(await flush_error(db_session, Widget(name="secret-name")))

    assert error.status_code == 409
    assert field_of(error) == "name"
    assert "secret-name" not in f"{error.detail} {error.extra}"


async def test_missing_reference_is_422(db_session: AsyncSession) -> None:
    orphan = Widget(name="orphan", parent_id=uuid.uuid7())

    error = map_integrity_error(await flush_error(db_session, orphan))

    assert error.status_code == 422
    assert field_of(error) == "parent_id"


async def test_still_referenced_is_409(db_session: AsyncSession) -> None:
    parent = Widget(name="parent")
    db_session.add(parent)
    await db_session.flush()
    db_session.add(Widget(name="child", parent_id=parent.id))
    await db_session.flush()

    await db_session.delete(parent)
    with pytest.raises(IntegrityError) as caught:
        await db_session.flush()
    error = map_integrity_error(caught.value)

    assert error.status_code == 409
    assert "widgets" in error.detail


async def test_check_violation_is_422(db_session: AsyncSession) -> None:
    error = map_integrity_error(await flush_error(db_session, Widget(name="w", qty=-1)))

    assert error.status_code == 422
    assert field_of(error) == "qty_non_negative"


async def test_not_null_is_422(db_session: AsyncSession) -> None:
    nameless = Widget(name=None)

    error = map_integrity_error(await flush_error(db_session, nameless))

    assert error.status_code == 422
    assert field_of(error) == "name"


def test_unknown_integrity_error_is_generic_500() -> None:
    error = map_integrity_error(IntegrityError("stmt", {}, Exception("raw driver text")))

    assert error.status_code == 500
    assert error.title == "Internal Server Error"
    assert "raw driver text" not in error.detail


async def test_handler_hides_unknown_integrity_error() -> None:
    app = FastAPI()
    register_exception_handlers(app)

    @app.get("/boom")
    async def boom() -> None:
        raise IntegrityError("stmt", {}, Exception("raw driver text"))

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        response = await c.get("/boom")

    assert response.status_code == 500
    assert "raw driver text" not in response.text


async def test_handler_returns_problem_json(db_session: AsyncSession) -> None:
    db_session.add(Widget(name="dup"))
    await db_session.flush()
    captured = await flush_error(db_session, Widget(name="dup"))
    app = FastAPI()
    register_exception_handlers(app)

    @app.get("/boom")
    async def boom() -> None:
        raise captured

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        response = await c.get("/boom")

    assert response.status_code == 409
    assert response.headers["content-type"] == "application/problem+json"
    body = response.json()
    assert body["errors"] == [{"field": "name", "message": "already exists"}]
    assert "request_id" in body


def touch(widget_id: uuid.UUID) -> Update:
    return update(Widget).where(Widget.id == widget_id).values(qty=Widget.qty + 1)


async def cross_lock(conn: AsyncConnection, target: uuid.UUID) -> DBAPIError | None:
    try:
        await conn.execute(touch(target))
    except DBAPIError as exc:
        return exc
    finally:
        # The aborted side must release its locks for the other one to finish.
        await conn.rollback()
    return None


async def real_deadlock(engine: AsyncEngine) -> DBAPIError:
    """Two transactions lock two rows in opposite order; returns the aborted side."""
    first, second = uuid.uuid7(), uuid.uuid7()
    async with engine.begin() as conn:
        await conn.execute(
            insert(Widget),
            [{"id": i, "name": f"deadlock-{i}"} for i in (first, second)],
        )
    try:
        async with (
            asyncio.timeout(30),
            engine.connect() as a,
            engine.connect() as b,
            engine.connect() as probe,
        ):
            await a.execute(touch(first))
            await b.execute(touch(second))
            task_a = asyncio.create_task(cross_lock(a, second))
            await wait_until_blocked(probe)
            task_b = asyncio.create_task(cross_lock(b, first))
            errors = [e for e in await asyncio.gather(task_a, task_b) if e]
    finally:
        async with engine.begin() as conn:
            await conn.execute(delete(Widget).where(Widget.id.in_([first, second])))
    assert len(errors) == 1
    return errors[0]


async def test_deadlock_is_a_retryable_409(engine: AsyncEngine) -> None:
    captured = await real_deadlock(engine)
    app = FastAPI()
    register_exception_handlers(app)

    @app.get("/boom")
    async def boom() -> None:
        raise captured

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        response = await c.get("/boom")

    assert response.status_code == 409
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["detail"] == "Concurrent update, please retry"


async def test_serialization_failure_is_a_retryable_409(engine: AsyncEngine) -> None:
    widget_id = uuid.uuid7()
    async with engine.begin() as conn:
        await conn.execute(insert(Widget).values(id=widget_id, name=f"ser-{widget_id}"))
    try:
        async with engine.connect() as a, engine.connect() as b:
            await a.execution_options(isolation_level="REPEATABLE READ")
            await a.execute(select(Widget.qty).where(Widget.id == widget_id))
            async with b.begin():
                await b.execute(touch(widget_id))
            with pytest.raises(DBAPIError) as caught:
                await a.execute(touch(widget_id))
            await a.rollback()
    finally:
        async with engine.begin() as conn:
            await conn.execute(delete(Widget).where(Widget.id == widget_id))

    error = map_transient_error(caught.value)

    assert error is not None
    assert error.status_code == 409
    assert error.detail == "Concurrent update, please retry"


async def refused_for_connection_limit(
    engine: AsyncEngine, postgres_url: str
) -> DBAPIError:
    """A role limited to one connection is refused a second one, like max_connections."""
    async with engine.begin() as conn:
        await conn.execute(
            text("create role limited_role login password 'pw' connection limit 1")
        )
    limited = create_async_engine(
        make_url(postgres_url).set(username="limited_role", password="pw")  # noqa: S106
    )
    try:
        async with limited.connect():
            with pytest.raises(DBAPIError) as caught:
                await limited.connect().start()
    finally:
        await limited.dispose()
        async with engine.begin() as conn:
            await conn.execute(text("drop role limited_role"))
    return caught.value


async def test_no_free_connection_is_a_503(
    engine: AsyncEngine, postgres_url: str
) -> None:
    captured = await refused_for_connection_limit(engine, postgres_url)
    app = FastAPI()
    register_exception_handlers(app)

    @app.get("/boom")
    async def boom() -> None:
        raise captured

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        response = await c.get("/boom")

    error = map_transient_error(captured)
    assert error is not None
    assert error.status_code == 503
    assert response.status_code == 503
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["detail"] == "Database is busy, please retry"


async def test_other_database_errors_stay_500() -> None:
    exc = DBAPIError("stmt", {}, Exception("raw driver text"))
    app = FastAPI()
    register_exception_handlers(app)

    @app.get("/boom")
    async def boom() -> None:
        raise exc

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        response = await c.get("/boom")

    assert map_transient_error(exc) is None
    assert response.status_code == 500
    assert "raw driver text" not in response.text
