from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config
import pytest

from ecommerce.config.settings import settings

ROOT = Path(__file__).parent.parent
DIRECT = "postgresql+asyncpg://migrator:pw@postgres:5432/app"


class _StopError(Exception):
    pass


def _url_env_py_connects_to(monkeypatch: pytest.MonkeyPatch) -> str:
    seen: list[str] = []

    def fake_engine(url: str, **_: Any) -> None:
        seen.append(url)
        raise _StopError

    # env.py imports the name each time alembic runs it, so the patch is picked up.
    monkeypatch.setattr("sqlalchemy.ext.asyncio.create_async_engine", fake_engine)
    with pytest.raises(_StopError):
        command.upgrade(Config(toml_file=ROOT / "pyproject.toml"), "head")
    return seen[0]


def test_migrations_use_the_migration_url_when_it_is_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings.database, "migration_url", DIRECT)

    assert _url_env_py_connects_to(monkeypatch) == DIRECT


def test_migrations_fall_back_to_the_app_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings.database, "migration_url", None)

    assert _url_env_py_connects_to(monkeypatch) == str(settings.database.url)
