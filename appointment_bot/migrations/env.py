"""Окружение Alembic, использующее соединение, переданное приложением."""

from alembic import context
from sqlalchemy import event

from appointment_bot.database_models import Base


target_metadata = Base.metadata


def run_migrations_offline() -> None:
    url = context.config.get_main_option("sqlalchemy.url")
    if not url:
        raise RuntimeError("Для offline-миграции не задан sqlalchemy.url.")
    context.configure(
        url=url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connection = context.config.attributes.get("connection")
    if connection is None:
        raise RuntimeError("Приложение не передало соединение для миграции.")
    sqlite = connection.dialect.name == "sqlite"

    def begin_sqlite_transaction(conn):
        # sqlite3 legacy transaction control does not BEGIN for DDL. Alembic
        # already commits each successful revision: open a physical transaction
        # for that boundary too, including old revisions without their own BEGIN.
        if not conn.connection.driver_connection.in_transaction:
            conn.exec_driver_sql("BEGIN IMMEDIATE")

    if sqlite:
        event.listen(connection, "begin", begin_sqlite_transaction)
    try:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
            render_as_batch=sqlite,
        )
        # An externally owned logical transaction may predate our listener.
        # Materialize it without committing it or nesting a physical BEGIN.
        if sqlite and connection.in_transaction():
            begin_sqlite_transaction(connection)
        with context.begin_transaction():
            context.run_migrations()
    finally:
        if sqlite:
            event.remove(connection, "begin", begin_sqlite_transaction)


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
