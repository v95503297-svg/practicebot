"""SQLite FIFO query-plan regression; synthetic archives, no wall-time limits."""

from alembic import command
from sqlalchemy import inspect, literal_column, select, text

from appointment_bot.database import Database
from appointment_bot.database_models import NotificationOutbox
from appointment_bot.database_schema import LATEST_REVISION
from appointment_bot.migrations import _make_config, current_revision, upgrade_database
from appointment_bot.notifications import NotificationService


INDEX_NAME = "ix_notification_outbox_recipient_status"
NOW = 2_000_000_000


def _candidate_query(db):
    # Compile the same bound expressions used in NotificationService._claim.
    query = select(NotificationOutbox.key).where(
        NotificationService._eligible(NOW), NotificationOutbox.attempts < 5,
        NotificationService._no_earlier_pending(),
    ).order_by(literal_column("notification_outbox.rowid")).limit(1)
    compiled = query.compile(dialect=db.engine.dialect, compile_kwargs={"render_postcompile": True})
    return str(compiled), tuple(compiled.params[name] for name in compiled.positiontup)


def _seed_archive(raw, count):
    raw.executemany(
        "INSERT INTO notification_outbox "
        "(key,recipient_id,recipient_is_client,kind,text,status,attempts,due_at,created_at,updated_at) "
        "VALUES (?, ?, 0, 'booking', '', 'sent', 1, ?, ?, ?)",
        ((f"archive:{index}", index % 100 + 1, NOW - 40 * 86400, NOW - 40 * 86400, NOW - 40 * 86400)
         for index in range(count)),
    )
    raw.executemany(
        "INSERT INTO notification_outbox "
        "(key,recipient_id,recipient_is_client,kind,text,status,attempts,due_at,created_at,updated_at) "
        "VALUES (?, ?, 0, 'booking', 'Synthetic pending notification', 'pending', 0, ?, ?, ?)",
        ((f"pending:{index}", index + 1, NOW, NOW, NOW) for index in range(20)),
    )
    raw.commit()


def _vm_steps(raw, sql, parameters):
    ticks = [0]

    def count():
        ticks[0] += 100
        return 0

    raw.set_progress_handler(count, 100)
    try:
        result = raw.execute(sql, parameters).fetchall()
    finally:
        raw.set_progress_handler(None, 0)
    assert result == [("pending:0",)]
    return ticks[0]


def test_fifo_query_uses_recipient_status_index_and_does_not_scan_growing_archive(tmp_path):
    measurements = []
    for archive_size in (5000, 50000):
        db = Database(f"sqlite:///{(tmp_path / f'archive-{archive_size}.sqlite3').as_posix()}")
        connection = None
        try:
            db.migrate()
            connection = db.engine.raw_connection()
            raw = connection.driver_connection
            _seed_archive(raw, archive_size)
            sql, parameters = _candidate_query(db)
            plan = [row[3] for row in raw.execute("EXPLAIN QUERY PLAN " + sql, parameters)]
            assert any(INDEX_NAME in step and "recipient_id=?" in step and "status=?" in step for step in plan)
            measurements.append(_vm_steps(raw, sql, parameters))
        finally:
            if connection is not None:
                connection.close()
            db.engine.dispose()
    # Ten times as much already-delivered history must not create linear FIFO
    # work. VM instructions are deterministic and independent of machine speed.
    assert measurements[0] > 0
    assert measurements[1] <= measurements[0] * 2


def test_index_migration_preserves_existing_payloads_row_order_and_live_lease(tmp_path):
    db = Database(f"sqlite:///{(tmp_path / 'migration.sqlite3').as_posix()}")
    try:
        upgrade_database(db.engine, "0007_waitlist")
        # Seed the historical outbox without invoking today's Client ORM on an
        # older clients table. The original enqueue/claim state is reproduced
        # explicitly: insertion order, pending rows, then a live first lease.
        with db.engine.begin() as connection:
            connection.execute(text(
                "INSERT INTO notification_outbox "
                "(key,recipient_id,recipient_is_client,kind,text,status,attempts,due_at,created_at,updated_at) "
                "VALUES (:key,:recipient_id,0,:kind,:payload,'pending',0,:now,:now,:now)"
            ), [
                {"key": key, "recipient_id": recipient_id, "kind": key.split(":", 1)[0],
                 "payload": payload, "now": NOW}
                for key, recipient_id, payload in (
                    ("booking:first", 101, "Synthetic first confirmation"),
                    ("cancellation:second", 101, "Synthetic cancellation"),
                    ("booking:other", 202, "Synthetic independent confirmation"),
                )
            ])
            connection.execute(text(
                "UPDATE notification_outbox SET status='sending',attempts=1,lease_token=:token,"
                "lease_until=:lease_until,updated_at=:now WHERE key=:key AND status='pending'"
            ), {"key": "booking:first", "token": "0123456789abcdef0123456789abcdef",
                "lease_until": NOW + 120, "now": NOW})
            claimed = dict(connection.execute(text(
                "SELECT * FROM notification_outbox WHERE key=:key"
            ), {"key": "booking:first"}).mappings().one())
            assert claimed["status"] == "sending"
            assert claimed["lease_until"] == NOW + 120 and claimed["attempts"] == 1
            before = connection.exec_driver_sql("SELECT rowid, * FROM notification_outbox ORDER BY rowid").all()

        db.migrate()
        service = NotificationService(db, clock=lambda: NOW)

        assert current_revision(db.engine) == LATEST_REVISION
        indexes = {item["name"]: item for item in inspect(db.engine).get_indexes("notification_outbox")}
        assert indexes[INDEX_NAME]["column_names"] == ["recipient_id", "status"]
        with db.engine.connect() as connection:
            assert connection.exec_driver_sql("SELECT rowid, * FROM notification_outbox ORDER BY rowid").all() == before
        assert service._claim("cancellation:second") is None
        assert service._claim("booking:other")["recipient_id"] == 202
        assert service._finish(claimed, "sent")
        assert service._claim("cancellation:second")["recipient_id"] == 101

        # The preceding SELECT starts a SQLAlchemy transaction. Alembic treats
        # it as caller-owned, so explicitly commit the multi-revision downgrade.
        with db.engine.begin() as connection:
            before_downgrade = connection.exec_driver_sql("SELECT rowid, * FROM notification_outbox ORDER BY rowid").all()
            command.downgrade(_make_config(connection), "0007_waitlist")
        assert current_revision(db.engine) == "0007_waitlist"
        assert INDEX_NAME not in {item["name"] for item in inspect(db.engine).get_indexes("notification_outbox")}
        with db.engine.connect() as connection:
            assert connection.exec_driver_sql("SELECT rowid, * FROM notification_outbox ORDER BY rowid").all() == before_downgrade
    finally:
        db.engine.dispose()
