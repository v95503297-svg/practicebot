"""Schema reuse must not turn independent persistence tests into shared state."""

from contextlib import closing
import hashlib
import sqlite3

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

from appointment_bot.database import Database
from appointment_bot.database_models import Client, ClientArchive, NotificationOutbox
from appointment_bot.migrations import MIGRATIONS_DIRECTORY, current_revision
from scenario_support import _clone_scenario_database, _clone_sqlite_template
from test_admin_clients import db as admin_clients_db  # noqa: F401
from test_client_archive_service import scenario as archive_scenario  # noqa: F401
from test_menu_scenarios import CLIENT_ID, menu_scene  # noqa: F401
from test_notifications import outbox  # noqa: F401
from test_therapist_profile import CLIENT_ID as THERAPIST_CLIENT_ID, therapist_ui  # noqa: F401
from test_rescheduling import scenario as rescheduling_case  # noqa: F401
from test_session_link_dialogs import link_ui  # noqa: F401
from test_session_link_service import links  # noqa: F401
from test_attendance_service import scenario as attendance_case  # noqa: F401
from test_admin_client_deletion import scenario as deletion_case  # noqa: F401
from test_cancellation_confirmation import scenario as cancellation_case  # noqa: F401
from test_recurring_frequency_consumers import cadence_db  # noqa: F401
from test_therapist_digest_service import digests  # noqa: F401
from test_admin_absence_dialogs import absence_ui  # noqa: F401
from test_admin_attendance_dialogs import case as attendance_ui  # noqa: F401
from test_admin_digest_dialogs import digest_ui  # noqa: F401
from test_admin_notifications import notification_db  # noqa: F401
from test_client_name_search import search_db  # noqa: F401
from test_recurring_operation_ui import journal_db  # noqa: F401
from test_statistics import db as statistics_db  # noqa: F401
from test_user_blocking import db as blocking_db  # noqa: F401
from test_waitlist_lifecycle import waitlist_db  # noqa: F401


def _read_template(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as connection:
        schema = connection.execute(
            "SELECT type, name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
        ).fetchall()
        tables = [name for kind, name, _sql in schema if kind == "table"]
        counts = {
            name: connection.execute('SELECT COUNT(*) FROM "' + name.replace('"', '""') + '"').fetchone()[0]
            for name in tables
        }
        revision = connection.execute("SELECT version_num FROM alembic_version").fetchone()[0]
        assert connection.execute("PRAGMA quick_check").fetchall() == [("ok",)]
        return schema, counts, revision


@pytest.fixture(autouse=True)
def reuse_migrated_schema(migrated_scenario_template, monkeypatch):
    # This fixture depends on the completed session template. None of the clones
    # or functional fixtures below may rerun migrations after that preparation.
    def unexpected_migration(_db):
        raise AssertionError("A scenario clone must reuse the migrated template")

    monkeypatch.setattr(Database, "migrate", unexpected_migration)


def test_template_contains_full_migrated_schema_but_no_business_data(migrated_scenario_template):
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_DIRECTORY))
    head = ScriptDirectory.from_config(config).get_current_head()
    schema, counts, revision = _read_template(migrated_scenario_template)

    assert revision == head
    assert counts.pop("alembic_version") == 1
    assert counts and all(count == 0 for count in counts.values())
    assert {"clients", "session_attendance", "therapist_digest_preferences"} <= set(counts)
    assert any(kind == "index" for kind, _name, _sql in schema)


def test_clones_preserve_schema_and_restart_without_sharing_rows(tmp_path, migrated_scenario_template):
    before = hashlib.sha256(migrated_scenario_template.read_bytes()).digest()
    schema, _counts, revision = _read_template(migrated_scenario_template)
    paths = [tmp_path / "first.sqlite3", tmp_path / "second.sqlite3"]

    for path, name in zip(paths, ("First synthetic client", "Second synthetic client")):
        db = _clone_scenario_database(migrated_scenario_template, path)
        try:
            assert _read_template(path)[0] == schema
            assert current_revision(db.engine) == revision
            with db.get_session() as session:
                assert session.get(Client, 101) is None
                session.add(Client(chat_id=101, name=name))
                session.commit()
        finally:
            db.engine.dispose()

    for path, expected_name in zip(paths, ("First synthetic client", "Second synthetic client")):
        reopened = Database(f"sqlite:///{path.as_posix()}")
        try:
            with reopened.get_session() as session:
                assert session.get(Client, 101).name == expected_name
        finally:
            reopened.engine.dispose()

    assert _read_template(migrated_scenario_template)[1]["clients"] == 0
    assert hashlib.sha256(migrated_scenario_template.read_bytes()).digest() == before


@pytest.mark.parametrize("journal_mode", ["DELETE", "WAL"])
def test_sqlite_template_copies_seeded_rows_and_schema_without_sharing_changes(tmp_path, monkeypatch, journal_mode):
    # Schema-release tests start from older populated schemas, not current ORM
    # models. Include committed WAL rows so a raw main-file copy would fail.
    template = tmp_path / "older schema.sqlite3"
    first, second = tmp_path / "first.sqlite3", tmp_path / "second.sqlite3"

    def unexpected_database(*args, **kwargs):
        raise AssertionError("Copying an older schema must not construct or migrate a Database")

    monkeypatch.setattr(Database, "__init__", unexpected_database)
    with closing(sqlite3.connect(template)) as source:
        assert source.execute("PRAGMA journal_mode=" + journal_mode).fetchone()[0].upper() == journal_mode
        source.executescript("""
            CREATE TABLE alembic_version(version_num TEXT PRIMARY KEY);
            INSERT INTO alembic_version VALUES ('synthetic_old_revision');
            CREATE TABLE legacy_probe(marker BLOB, note TEXT);
            CREATE INDEX ix_probe ON legacy_probe(note);
            CREATE VIEW probe_view AS SELECT marker FROM legacy_probe;
            CREATE TRIGGER probe_trigger AFTER INSERT ON legacy_probe BEGIN SELECT 1; END;
        """)
        with source:
            source.executemany("INSERT INTO legacy_probe VALUES (?, ?)", [(b"\x00\xff", "Synthetic duplicate")] * 2)
        original = _read_template(template)
        before = hashlib.sha256(template.read_bytes()).digest()
        for destination in (first, second):
            assert _clone_sqlite_template(template, destination) == destination
            assert _read_template(destination) == original
            with closing(sqlite3.connect(destination)) as copy:
                assert copy.execute("SELECT * FROM legacy_probe").fetchall() == [(b"\x00\xff", "Synthetic duplicate")] * 2

        with closing(sqlite3.connect(first)) as changed, changed:
            changed.execute("UPDATE legacy_probe SET note='Changed only in first'")
            changed.execute("ALTER TABLE legacy_probe ADD COLUMN extra INTEGER")
        assert _read_template(first) != original
        assert _read_template(second) == _read_template(template) == original
        with closing(sqlite3.connect(second)) as unchanged:
            assert unchanged.execute("SELECT note FROM legacy_probe").fetchall() == [("Synthetic duplicate",)] * 2
        assert hashlib.sha256(template.read_bytes()).digest() == before

    # No helper connection can keep a Windows file handle alive after return.
    moved = tmp_path / "moved.sqlite3"
    first.rename(moved)
    moved.rename(first)


def test_admin_and_therapist_fixtures_keep_independent_data(
    admin_clients_db, therapist_ui, tmp_path, migrated_scenario_template,
):
    before = hashlib.sha256(migrated_scenario_template.read_bytes()).digest()
    assert admin_clients_db.engine.url.database == (tmp_path / "admin-clients.sqlite3").as_posix()
    assert therapist_ui.db.engine.url.database == (tmp_path / "therapist-menu.sqlite3").as_posix()
    assert admin_clients_db.engine is not therapist_ui.db.engine
    assert admin_clients_db.Session is not therapist_ui.db.Session

    with admin_clients_db.get_session() as admin_session, therapist_ui.db.get_session() as therapist_session:
        assert admin_session is not therapist_session
        assert admin_session.query(Client).count() == 0
        assert [row.chat_id for row in therapist_session.query(Client)] == [THERAPIST_CLIENT_ID]
        assert therapist_session.get(Client, THERAPIST_CLIENT_ID).telegram_contact == "https://t.me/test_client"
        admin_session.add(Client(chat_id=101, name="Independent admin client"))
        therapist_session.add(Client(chat_id=101, name="Independent therapist-page client"))
        admin_session.commit()
        therapist_session.commit()

    with admin_clients_db.get_session() as admin_session, therapist_ui.db.get_session() as therapist_session:
        assert admin_session.get(Client, 101).name == "Independent admin client"
        assert therapist_session.get(Client, 101).name == "Independent therapist-page client"
        assert admin_session.get(Client, THERAPIST_CLIENT_ID) is None
        assert therapist_session.get(Client, THERAPIST_CLIENT_ID).name == "Тестовый клиент"

    _schema, counts, _revision = _read_template(migrated_scenario_template)
    counts.pop("alembic_version")
    assert all(count == 0 for count in counts.values())
    assert hashlib.sha256(migrated_scenario_template.read_bytes()).digest() == before


def test_archive_fixture_does_not_share_rows_or_markers_with_other_clones(
    archive_scenario, admin_clients_db, tmp_path, migrated_scenario_template,
):
    before = hashlib.sha256(migrated_scenario_template.read_bytes()).digest()
    db = archive_scenario.db
    assert db.engine.url.database == (tmp_path / "archive.sqlite3").as_posix()
    assert db.engine is not admin_clients_db.engine
    assert db.Session is not admin_clients_db.Session
    with db.get_session() as session, admin_clients_db.get_session() as other:
        assert sorted(row.chat_id for row in session.query(Client)) == [101, 202]
        assert other.query(Client).count() == 0
        assert session.query(ClientArchive).count() == 0
    snapshot = archive_scenario.service.snapshot(1001, 101)
    archive_scenario.service.set_archived(1001, snapshot, True)
    with db.get_session() as session, admin_clients_db.get_session() as other:
        session.get(Client, 101).name = "Archive clone only"
        session.commit()
        assert session.get(ClientArchive, 101).archived == 1
        assert other.get(Client, 101) is None
        assert other.query(ClientArchive).count() == 0
    # Reopening the archive clone still observes its own durable changes.
    reopened = Database(f"sqlite:///{(tmp_path / 'archive.sqlite3').as_posix()}")
    try:
        with reopened.get_session() as session:
            assert session.get(Client, 101).name == "Archive clone only"
            assert session.get(ClientArchive, 101).archived == 1
    finally:
        reopened.engine.dispose()
    counts = _read_template(migrated_scenario_template)[1]
    counts.pop("alembic_version")
    assert all(count == 0 for count in counts.values())
    assert hashlib.sha256(migrated_scenario_template.read_bytes()).digest() == before


@pytest.mark.parametrize("existing", ["template", "other"])
def test_clone_never_overwrites_an_existing_file(tmp_path, migrated_scenario_template, existing):
    destination = migrated_scenario_template if existing == "template" else tmp_path / "existing.sqlite3"
    if existing == "other":
        destination.write_bytes(b"Another test owns this file")
    before = destination.read_bytes()

    with pytest.raises(FileExistsError):
        _clone_scenario_database(migrated_scenario_template, destination)

    assert destination.read_bytes() == before


@pytest.mark.asyncio
async def test_booking_scenario_seeds_only_its_own_clone(booking_scenario, tmp_path, migrated_scenario_template):
    assert booking_scenario.db.engine.url.database == (tmp_path / "scenario.sqlite3").as_posix()
    with booking_scenario.db.get_session() as session:
        assert [row.chat_id for row in session.query(Client).order_by(Client.chat_id)] == [101, 202]
        session.delete(session.get(Client, 101))
        session.commit()
    assert _read_template(migrated_scenario_template)[1]["clients"] == 0
    assert not booking_scenario.calendar.events
    booking_scenario.bot.send_message.assert_not_awaited()


def test_functional_fixtures_seed_independent_clones(outbox, menu_scene, tmp_path, migrated_scenario_template):
    db, now, service = outbox
    before = hashlib.sha256(migrated_scenario_template.read_bytes()).digest()
    assert db.engine.url.database == (tmp_path / "notifications.sqlite3").as_posix()
    assert menu_scene.db.engine.url.database == (tmp_path / "offline-menu.sqlite3").as_posix()
    assert db.engine is not menu_scene.db.engine
    assert db.Session is not menu_scene.db.Session

    with db.get_session() as notification_session, menu_scene.db.get_session() as menu_session:
        assert notification_session is not menu_session
        assert [row.chat_id for row in notification_session.query(Client)] == [101]
        assert [row.chat_id for row in menu_session.query(Client)] == [CLIENT_ID]
        assert notification_session.get(Client, 101).name == "Synthetic notification client"
        assert menu_session.get(Client, CLIENT_ID).reminder_hours == 12
        notification_session.get(Client, 101).name = "Changed notification client"
        menu_session.add(Client(chat_id=101, name="Independent menu client"))
        notification_session.commit()
        menu_session.commit()

    key = service.enqueue("booking:fixture-isolation", 101, "Only in the notification clone")
    now[0] += 60
    with db.get_session() as notification_session, menu_scene.db.get_session() as menu_session:
        assert notification_session.get(Client, 101).name == "Changed notification client"
        assert menu_session.get(Client, 101).name == "Independent menu client"
        assert notification_session.get(NotificationOutbox, key).due_at == now[0] - 60
        assert menu_session.query(NotificationOutbox).count() == 0

    _schema, counts, _revision = _read_template(migrated_scenario_template)
    counts.pop("alembic_version")
    assert all(count == 0 for count in counts.values())
    assert hashlib.sha256(migrated_scenario_template.read_bytes()).digest() == before


@pytest.mark.parametrize("fixture_name,accessor,filename", [
    ("rescheduling_case", "tuple", "test.sqlite3"),
    ("link_ui", "db", "session-links.sqlite3"),
    ("links", "db", "links.sqlite3"),
    ("attendance_case", "db", "attendance.sqlite3"),
    ("deletion_case", "db", "clients.sqlite3"),
    ("cancellation_case", "db", "cancel-confirm.sqlite3"),
    ("cadence_db", "self", "frequency.sqlite3"),
    ("digests", "db", "synthetic.sqlite3"),
    ("absence_ui", "db", "absence-dialog.sqlite3"),
    ("attendance_ui", "db", "attendance-ui.sqlite3"),
    ("digest_ui", "db", "digest-dialog.sqlite3"),
    ("notification_db", "self", "admin-notifications.sqlite3"),
    ("search_db", "self", "client_search.sqlite3"),
    ("journal_db", "self", "ui.sqlite3"),
    ("statistics_db", "self", "statistics.sqlite3"),
    ("blocking_db", "self", "blocks.sqlite3"),
    ("waitlist_db", "self", "waitlist-lifecycle.sqlite3"),
])
def test_functional_database_setup_reuses_schema_without_sharing_state(
        request, fixture_name, accessor, filename, tmp_path, migrated_scenario_template):
    # The autouse guard above forbids rerunning migrations in these fixtures.
    # Every test still has a real persisted SQLite database, not shared sessions.
    before = hashlib.sha256(migrated_scenario_template.read_bytes()).digest()
    schema, counts, revision = _read_template(migrated_scenario_template)
    fixture = request.getfixturevalue(fixture_name)
    db = fixture[0] if accessor == "tuple" else fixture.db if accessor == "db" else fixture
    path = tmp_path / filename
    assert db.engine.url.database == path.as_posix()
    assert _read_template(path)[0] == schema
    assert current_revision(db.engine) == revision
    other = _clone_scenario_database(migrated_scenario_template, tmp_path / "independent.sqlite3")
    reopened = Database(f"sqlite:///{path.as_posix()}")
    try:
        assert db.engine is not other.engine and db.Session is not other.Session
        with db.get_session() as session:
            session.add(Client(chat_id=99999991, name="Isolated synthetic client"))
            session.commit()
        with reopened.get_session() as session, other.get_session() as separate:
            assert session.get(Client, 99999991).name == "Isolated synthetic client"
            assert separate.get(Client, 99999991) is None
    finally:
        reopened.engine.dispose()
        other.engine.dispose()
    assert _read_template(migrated_scenario_template) == (schema, counts, revision)
    assert hashlib.sha256(migrated_scenario_template.read_bytes()).digest() == before
