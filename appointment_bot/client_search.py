"""Bounded name search and matching normalization shared with SQLite."""

import unicodedata
import sqlite3

from sqlalchemy.exc import SQLAlchemyError


MAX_NAME_QUERY_LENGTH = 100


def normalize_name_query(value: str) -> str:
    """Validate user input while preserving its case for the search heading."""
    if not isinstance(value, str):
        raise ValueError("Введите имя или часть имени для поиска.")
    query = unicodedata.normalize("NFC", value.strip())
    if not query or len(query) > MAX_NAME_QUERY_LENGTH:
        raise ValueError("Введите от 1 до 100 символов для поиска по имени.")
    if any(unicodedata.category(char) in {"Cc", "Cs"} for char in query):
        raise ValueError("Поисковый запрос содержит недопустимые символы.")
    return query


def client_name_casefold(value: str | None) -> str:
    """SQLite UDF: Unicode/canonical matching without changing stored names."""
    if not isinstance(value, str):
        return ""
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", value).casefold())


def ensure_sqlite_name_search(session) -> None:
    """Prepare only the connection used by a name query, without engine hooks."""
    connection = session.connection()
    if connection.dialect.name != "sqlite":
        return
    # SQLAlchemy's connection info belongs to this pooled DBAPI connection and
    # resets on invalidation/reconnect. Avoid redefining a UDF used by a cursor.
    marker = "appointment_bot.client_name_casefold"
    if connection.info.get(marker) is True:
        return
    try:
        connection.connection.driver_connection.create_function(
            "client_name_casefold", 1, client_name_casefold, deterministic=True,
        )
    except sqlite3.Error:
        raise SQLAlchemyError("Unable to prepare client name search.") from None
    connection.info[marker] = True
