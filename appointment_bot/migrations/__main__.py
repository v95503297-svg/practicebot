"""CLI для просмотра и ручного применения миграций."""

import argparse

from sqlalchemy import create_engine

from ..config import initialize_runtime
initialize_runtime()
from ..config import DATABASE_FILE_PATH
from . import current_revision, upgrade_database


def main() -> int:
    parser = argparse.ArgumentParser(description="Управление миграциями базы бота.")
    parser.add_argument("command", choices=("current", "upgrade"))
    args = parser.parse_args()

    engine = create_engine(f"sqlite:///{DATABASE_FILE_PATH.as_posix()}")
    try:
        if args.command == "upgrade":
            revision = upgrade_database(engine)
            print(f"Схема обновлена до ревизии: {revision}")
        else:
            revision = current_revision(engine)
            print(f"Текущая ревизия: {revision or 'миграции ещё не применялись'}")
    finally:
        engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
