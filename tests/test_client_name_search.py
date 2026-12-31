"""SQLite Unicode client search stays literal, bounded and privacy-safe."""

import traceback
from unittest.mock import Mock

import pytest
from scenario_support import _clone_scenario_database
from sqlalchemy import event
from sqlalchemy.exc import OperationalError

from appointment_bot.client_search import (
    MAX_NAME_QUERY_LENGTH,
    client_name_casefold,
    normalize_name_query,
)
from appointment_bot.database_models import BlockedUser, Client
from appointment_bot.repositories import ClientRepository, DatabaseOperationError


@pytest.fixture
def search_db(tmp_path, migrated_scenario_template):
    db = _clone_scenario_database(migrated_scenario_template, tmp_path / "client_search.sqlite3")
    names = [
        "АЛЕКСЕЙ Иванов", "Михаил Алексей", "Александр", "Ёлкин", "Елкин",
        "Straße", "STRASSE", "И\u0306осиф", "Émilie", "Client_One", "100% Client",
        "Star*Client", "Client-One", "Percent Client", "Star Client", "Σίσυφος",
        "Literal ' OR 1=1 -- name",
    ]
    with db.get_session() as session:
        session.add_all(Client(chat_id=1001 + index, name=name) for index, name in enumerate(names))
        session.add(BlockedUser(chat_id=1002, blocked_by=2001))
        session.commit()
    try:
        yield db
    finally:
        db.engine.dispose()


@pytest.mark.parametrize("value, expected", [
    ("  Алексей  ", "Алексей"), ("АЛЕКСЕЙ", "АЛЕКСЕЙ"),
    ("И\u0306осиф", "Йосиф"), ("  Михаил Алексей  ", "Михаил Алексей"),
    ("_ % *", "_ % *"), ("ß" * MAX_NAME_QUERY_LENGTH, "ß" * MAX_NAME_QUERY_LENGTH),
])
def test_name_query_normalization_preserves_display_case_and_is_idempotent(value, expected):
    normalized = normalize_name_query(value)
    assert normalized == expected
    assert normalize_name_query(normalized) == normalized


@pytest.mark.parametrize("value", [None, 123, "", " \n\t ", "а" * 101, "A\0B", "A\nB", "A\ud800B"])
def test_invalid_name_query_is_rejected_without_echoing_input(value):
    with pytest.raises(ValueError) as caught:
        normalize_name_query(value)
    if isinstance(value, str) and value.strip():
        assert value not in str(caught.value)


@pytest.mark.parametrize("query, expected_ids", [
    ("алексей", [1001, 1002]), ("  Алексей  ", [1001, 1002]),
    ("МИХАИЛ АЛЕКСЕЙ", [1002]), ("й ив", [1001]),
    ("ёЛК", [1004]), ("елк", [1005]),
    ("strasse", [1006, 1007]), ("STRAẞE", [1006, 1007]),
    ("йосиф", [1008]), ("И\u0306ОСИФ", [1008]), ("e\u0301MILIE", [1009]),
    ("ΣΊΣΥΦΟΣ", [1016]), ("does not exist", []),
])
def test_name_search_matches_unicode_casefold_and_canonical_text(search_db, query, expected_ids):
    with search_db.get_session() as session:
        total, page, clients = ClientRepository(session).get_clients_page(0, 100, name_query=query)
        assert total == len(expected_ids)
        assert page == 0
        assert [client.chat_id for client in clients] == expected_ids


@pytest.mark.parametrize("query, expected_ids", [
    ("_", [1010]), ("%", [1011]), ("*", [1012]),
    ("' OR 1=1 --", [1017]), ("%_", []),
])
def test_wildcards_and_sql_like_text_are_literal_substrings(search_db, query, expected_ids):
    with search_db.get_session() as session:
        total, _, clients = ClientRepository(session).get_clients_page(0, 100, name_query=query)
        assert total == len(expected_ids)
        assert [client.chat_id for client in clients] == expected_ids


def test_filtered_pagination_counts_all_matches_and_clamps_to_last_page(search_db):
    with search_db.get_session() as session:
        repo = ClientRepository(session)
        for requested_page, expected_page, ids in [(0, 0, [1001]), (1, 1, [1002]), (100, 1, [1002])]:
            total, page, clients = repo.get_clients_page(requested_page, 1, name_query="алексей")
            assert (total, page) == (2, expected_page)
            assert [client.chat_id for client in clients] == ids
        # Blocked clients remain in the administrator's search results.
        assert session.get(BlockedUser, 1002) is not None
        assert repo.get_clients_page(50, 5, name_query="absent") == (0, 0, [])


def test_unfiltered_old_call_remains_compatible(search_db):
    with search_db.get_session() as session:
        total, page, clients = ClientRepository(session).get_clients_page(1, 5)
        assert (total, page) == (17, 1)
        assert [client.chat_id for client in clients] == list(range(1006, 1011))


def test_search_uses_sql_filter_count_and_bounded_orm_load(search_db):
    with search_db.get_session() as session:
        session.add_all(Client(chat_id=3000 + index, name=f"Synthetic target {index}") for index in range(50))
        session.add_all(Client(chat_id=4000 + index, name=f"Unrelated {index}") for index in range(50))
        session.commit()
    statements, loaded = [], []

    def capture_sql(_connection, _cursor, statement, parameters, _context, _executemany):
        statements.append((statement, parameters))

    def capture_load(client, _context):
        loaded.append(client.chat_id)

    event.listen(search_db.engine, "before_cursor_execute", capture_sql)
    event.listen(Client, "load", capture_load)
    try:
        with search_db.get_session() as session:
            total, page, clients = ClientRepository(session).get_clients_page(3, 4, name_query="TARGET")
            assert (total, page) == (50, 3)
            assert [client.chat_id for client in clients] == [3012, 3013, 3014, 3015]
            assert len(session.identity_map) == 4
    finally:
        event.remove(Client, "load", capture_load)
        event.remove(search_db.engine, "before_cursor_execute", capture_sql)

    assert loaded == [3012, 3013, 3014, 3015]
    assert len(statements) == 2
    count_sql, page_sql = (statement.lower() for statement, _ in statements)
    assert "count(" in count_sql
    assert all("instr(client_name_casefold(clients.name)" in sql for sql in (count_sql, page_sql))
    assert "limit" in page_sql and "offset" in page_sql
    assert all("target" not in sql for sql in (count_sql, page_sql))
    assert all("target" in parameters for _, parameters in statements)


def test_public_search_works_on_distinct_connections_and_after_reconnect(search_db):
    with search_db.get_session() as first, search_db.get_session() as second:
        connections = []
        for session in (first, second):
            for query in ("АЛЕКСЕЙ", "алексей"):
                total, _, clients = ClientRepository(session).get_clients_page(0, 5, name_query=query)
                assert total == 2 and [client.chat_id for client in clients] == [1001, 1002]
            connections.append(session.connection().connection.driver_connection)
        assert connections[0] is not connections[1]
    search_db.engine.dispose()
    with search_db.get_session() as session:
        total, _, clients = ClientRepository(session).get_clients_page(0, 5, name_query="Алексей")
        assert total == 2 and [client.chat_id for client in clients] == [1001, 1002]
    assert client_name_casefold(None) == ""


def test_unfiltered_page_does_not_prepare_name_search(search_db, monkeypatch):
    from appointment_bot import repositories

    prepare = Mock(side_effect=AssertionError("Only a name search should prepare the UDF"))
    monkeypatch.setattr(repositories, "ensure_sqlite_name_search", prepare)
    with search_db.get_session() as session:
        assert ClientRepository(session).get_clients_page(0, 5)[0] == 17
    prepare.assert_not_called()


def test_public_search_recovers_after_connection_invalidation(search_db):
    with search_db.get_session() as session:
        repo = ClientRepository(session)
        assert repo.get_clients_page(0, 5, name_query="АЛЕКСЕЙ")[0] == 2
        session.connection().invalidate()
        session.rollback()
        assert repo.get_clients_page(0, 5, name_query="АЛЕКСЕЙ")[0] == 2


@pytest.mark.parametrize("query", ["", " \t ", "я" * 101, "bad\0query"])
def test_repository_validates_before_starting_sql(query):
    session = Mock()
    with pytest.raises(ValueError):
        ClientRepository(session).get_clients_page(0, 5, name_query=query)
    session.query.assert_not_called()


def test_database_failure_does_not_expose_sql_parameters_or_name(caplog):
    private_name = "SENSITIVE_SEARCHED_NAME"
    raw_sql = "PRIVATE_SELECT_STATEMENT"
    session = Mock()
    session.query.side_effect = OperationalError(raw_sql, {"name": private_name}, RuntimeError(private_name))

    with pytest.raises(DatabaseOperationError) as caught:
        ClientRepository(session).get_clients_page(0, 5, name_query=private_name)

    rendered_error = "".join(traceback.format_exception(caught.type, caught.value, caught.tb))
    assert "client_page_read_failed error_type=OperationalError" in caplog.text
    assert private_name not in caplog.text and raw_sql not in caplog.text
    assert private_name not in rendered_error and raw_sql not in rendered_error
    assert caught.value.__cause__ is None
