"""Программный запуск миграций Alembic."""

from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy.engine import Connection, Engine


MIGRATIONS_DIRECTORY = Path(__file__).resolve().parent


def _make_config(connection: Connection) -> Config:
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_DIRECTORY))
    config.attributes["connection"] = connection
    return config


def current_revision(engine: Engine) -> str | None:
    """Возвращает текущую ревизию схемы базы данных."""
    with engine.connect() as connection:
        return MigrationContext.configure(connection).get_current_revision()


def upgrade_database(engine: Engine, revision: str = "head") -> str:
    """Обновляет схему и возвращает применённую ревизию."""
    with engine.connect() as connection:
        command.upgrade(_make_config(connection), revision)
        current = MigrationContext.configure(connection).get_current_revision()
    if current is None:
        raise RuntimeError("Alembic не записал текущую ревизию базы данных.")
    return current
