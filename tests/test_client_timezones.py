"""Manual preferences, date-aware display and additive schema on synthetic data."""

import datetime as dt
import sqlite3
from types import SimpleNamespace

from alembic import command
import pytest
import pytz
from sqlalchemy import create_engine, event, inspect
from sqlalchemy.exc import SQLAlchemyError

from appointment_bot import client_timezones as zones
from appointment_bot.backups import DatabaseBackupService, restore_database
from appointment_bot.database import Database
from appointment_bot.database_models import Base, Client, MeetingHistoryProfile
from appointment_bot.database_schema import schema_for_revision, validate_schema
from appointment_bot.migrations import _make_config, current_revision, upgrade_database
from appointment_bot.repositories import ClientRepository, DatabaseOperationError


BASE = "0021_meeting_history"
TARGET = "0022_client_timezones"


@pytest.mark.parametrize("value,expected", [
    (" Москва ", "Europe/Moscow"), ("МСК", "Europe/Moscow"),
    ("Санкт-Петербург", "Europe/Moscow"), ("берлин", "Europe/Berlin"),
    ("Казань", "Europe/Moscow"), ("СПб", "Europe/Moscow"),
    ("Тель-Авив", "Asia/Jerusalem"), ("Тель Авив", "Asia/Jerusalem"),
    ("тель–авив", "Asia/Jerusalem"), (" ТЕЛЬ‑АВИВ ", "Asia/Jerusalem"),
    ("Лимасол", "Asia/Nicosia"), ("Лимассол", "Asia/Nicosia"),
    ("Хошимин", "Asia/Ho_Chi_Minh"), (" хОшИмИн ", "Asia/Ho_Chi_Minh"),
    ("еКАТЕРИНБУРГ", "Asia/Yekaterinburg"), (" Тбилиси ", "Asia/Tbilisi"),
    ("europe/BERLIN", "Europe/Berlin"), ("america/new_york", "America/New_York"),
    ("UTC+4", "UTC+04:00"), ("+5:45", "UTC+05:45"),
    ("GMT -03:30", "UTC-03:30"), ("UTC−12:00", "UTC-12:00"),
    ("UTC+14:00", "UTC+14:00"), ("UTC+00:00", "UTC"),
    ("-00:00", "UTC"), ("UTC", "UTC"),
])
def test_manual_input_normalizes_supported_cities_regions_and_offsets(value, expected):
    assert zones.normalize_timezone(value) == expected
    assert zones.normalize_timezone(expected) == expected


@pytest.mark.parametrize("value", [
    None, True, 3, "", " ", "A" * 65, "Europe/Unknown", "UTC+14:15", "UTC-12:15",
    "UTC+15", "UTC-13", "UTC+2:99", "UTC+5:10", "UTC+5:3", "UTC+3.5",
    "Москва\n<script>", "system", "auto", "UTC+4\x00", "UTC+99", "+3:60",
])
def test_invalid_or_automatic_input_rejected_without_echo(value):
    with pytest.raises(ValueError, match="Укажите город") as caught:
        zones.normalize_timezone(value)
    assert str(caught.value) == zones._INVALID_TIMEZONE


def test_presets_have_unique_valid_values_and_labels_without_fixed_dst_claims():
    assert len(zones.TIMEZONE_PRESETS) == 20
    assert len({zone for _, zone in zones.TIMEZONE_PRESETS}) == 20
    assert ("Хошимин", "Asia/Ho_Chi_Minh") in zones.TIMEZONE_PRESETS
    assert "Asia/Nicosia" not in {zone for _, zone in zones.TIMEZONE_PRESETS}
    for label, zone in zones.TIMEZONE_PRESETS:
        assert zones.normalize_timezone(label) == zone
        assert zones.timezone_for(zone).zone == zone
        assert zones.timezone_label(zone) == label
        assert "UTC" not in label


def test_preset_groups_cover_each_city_once_and_keep_old_callback_indexes():
    assert zones.TIMEZONE_PRESETS[:8] == (
        ("Москва", "Europe/Moscow"),
        ("Калининград", "Europe/Kaliningrad"),
        ("Екатеринбург", "Asia/Yekaterinburg"),
        ("Новосибирск", "Asia/Novosibirsk"),
        ("Владивосток", "Asia/Vladivostok"),
        ("Тбилиси", "Asia/Tbilisi"),
        ("Берлин", "Europe/Berlin"),
        ("Бангкок", "Asia/Bangkok"),
    )
    assert tuple(label for label, _ in zones.TIMEZONE_PRESET_GROUPS) == ("Россия", "Другие страны")
    assert set(zones.TIMEZONE_PRESET_GROUPS[0][1]) == {
        "Europe/Moscow", "Europe/Kaliningrad", "Europe/Samara", "Asia/Yekaterinburg",
        "Asia/Novosibirsk", "Asia/Krasnoyarsk", "Asia/Irkutsk", "Asia/Vladivostok",
    }
    assert set(zones.TIMEZONE_PRESET_GROUPS[1][1]) == {
        "Asia/Tbilisi", "Europe/Berlin", "Asia/Bangkok", "Europe/Belgrade",
        "Asia/Jerusalem", "Asia/Yerevan", "Asia/Dubai", "Asia/Almaty",
        "Europe/Istanbul", "Asia/Ho_Chi_Minh", "Europe/Madrid", "Europe/Lisbon",
    }
    grouped = [zone for _, group in zones.TIMEZONE_PRESET_GROUPS for zone in group]
    assert len(grouped) == len(set(grouped)) == len(zones.TIMEZONE_PRESETS)
    assert set(grouped) == {zone for _, zone in zones.TIMEZONE_PRESETS}
    for city in ("Москва", "Санкт-Петербург", "Казань"):
        assert zones.timezone_label(zones.normalize_timezone(city)) == "Москва"


@pytest.mark.parametrize("zone,minutes", [
    ("UTC-12:00", -720), ("UTC+14:00", 840), ("UTC+05:45", 345),
    ("UTC-03:30", -210), ("UTC", 0), (None, 180),
])
def test_fixed_timezone_offsets(zone, minutes):
    value = dt.datetime(2030, 1, 1, tzinfo=dt.timezone.utc).astimezone(zones.timezone_for(zone))
    assert value.utcoffset() == dt.timedelta(minutes=minutes)


def test_default_moscow_is_single_clock_and_input_is_unchanged():
    assert zones.format_slot_time("2030-01-01", "10:00") == "10:00 МСК"
    assert zones.format_booking_moment("2030-01-01", "10:00", "Europe/Moscow") == "01.01.2030 · 10:00 МСК"


@pytest.mark.parametrize("date_str,local", [("2030-01-01", "08:00"), ("2030-07-01", "09:00")])
def test_region_uses_offset_on_appointment_date_not_current_offset(date_str, local):
    assert zones.format_slot_time(date_str, "10:00", "Europe/Berlin") == f"10:00 МСК · {local} Берлин"
    assert f"{local} Берлин" in zones.format_booking_moment(date_str, "10:00", "Europe/Berlin")


@pytest.mark.parametrize("date_str", ["2030-01-01", "2030-07-01"])
def test_ho_chi_minh_stays_four_hours_ahead_of_moscow_in_winter_and_summer(date_str):
    display_date = dt.date.fromisoformat(date_str).strftime("%d.%m.%Y")
    assert zones.format_slot_time(date_str, "10:00", "Asia/Ho_Chi_Minh") == "10:00 МСК · 14:00 Хошимин"
    assert zones.format_booking_moment(date_str, "10:00", "Asia/Ho_Chi_Minh") == (
        f"{display_date} · 10:00 МСК\n{display_date} · 14:00 Хошимин"
    )


@pytest.mark.parametrize("date_str,tel_aviv,belgrade", [
    ("2026-01-15", "09:00", "08:00"),
    ("2026-03-26", "09:00", "08:00"),
    ("2026-03-27", "10:00", "08:00"),
    ("2026-03-28", "10:00", "08:00"),
    ("2026-03-29", "10:00", "09:00"),
    ("2026-07-15", "10:00", "09:00"),
    ("2026-12-15", "09:00", "08:00"),
])
def test_israeli_and_serbian_cities_use_their_own_appointment_date_dst(date_str, tel_aviv, belgrade):
    display_date = dt.date.fromisoformat(date_str).strftime("%d.%m.%Y")
    for zone, label, local in (
        ("Asia/Jerusalem", "Тель-Авив", tel_aviv),
        ("Europe/Belgrade", "Белград", belgrade),
    ):
        assert zones.format_slot_time(date_str, "10:00", zone) == f"10:00 МСК · {local} {label}"
        assert zones.format_booking_moment(date_str, "10:00", zone) == (
            f"{display_date} · 10:00 МСК\n{display_date} · {local} {label}"
        )


@pytest.mark.parametrize("value,label,local", [
    ("берлин", "Берлин", "08:00"),
    ("UTC+4", "UTC+04:00", "11:00"),
    ("america/new_york", "America/New_York", "02:00"),
])
def test_booking_labels_match_selected_settings_label(value, label, local):
    zone = zones.normalize_timezone(value)
    assert zones.timezone_label(zone) == label
    assert zones.format_slot_time("2030-01-01", "10:00", zone) == f"10:00 МСК · {local} {label}"
    assert zones.format_booking_moment("2030-01-01", "10:00", zone) == (
        f"01.01.2030 · 10:00 МСК\n01.01.2030 · {local} {label}"
    )


@pytest.mark.parametrize("date_str,time_str,zone,expected,local_moment", [
    ("2030-01-01", "00:30", "America/New_York", "00:30 МСК · 31.12.2029 · 16:30 America/New_York", "31.12.2029 · 16:30"),
    ("2030-12-31", "23:30", "UTC+14:00", "23:30 МСК · 01.01.2031 · 10:30 UTC+14:00", "01.01.2031 · 10:30"),
    ("2030-01-01", "10:00", "UTC+05:45", "10:00 МСК · 12:45 UTC+05:45", "01.01.2030 · 12:45"),
])
def test_cross_day_year_and_fractional_offsets_are_explicit(date_str, time_str, zone, expected, local_moment):
    assert zones.format_slot_time(date_str, time_str, zone) == expected
    assert local_moment in zones.format_booking_moment(date_str, time_str, zone)


def test_non_moscow_scheduling_configuration_is_not_relabelled_or_reinterpreted(monkeypatch):
    monkeypatch.setattr(zones, "DEFAULT_TIMEZONE", pytz.timezone("Europe/Berlin"))
    assert zones.format_slot_time("2030-07-01", "10:00", "Asia/Tbilisi") == "10:00 Europe/Berlin · 12:00 Тбилиси"
    assert zones.format_slot_time("2030-07-01", "10:00") == "10:00 Europe/Berlin · 11:00 Москва"


@pytest.mark.parametrize("date_str,time_str", [("2030-02-30", "10:00"), ("2030-01-01", "25:00"), ("2030-01-01", "10:00+03:00")])
def test_formatter_refuses_invalid_or_already_zoned_callback_clock(date_str, time_str):
    with pytest.raises(ValueError):
        zones.format_slot_time(date_str, time_str, "Asia/Tbilisi")


@pytest.fixture
def db():
    database = Database("sqlite:///:memory:")
    Base.metadata.create_all(database.engine)
    with database.get_session() as session:
        ClientRepository(session).save(Client(chat_id=202, name="Synthetic", reminder_hours=None, second_reminder_hours=24))
    yield database
    database.engine.dispose()


def test_preferences_persist_without_changing_name_reminders_or_profile_identity(db):
    initial = zones.read_timezone_snapshot(db, 202)
    assert initial[0] == zones.MOSCOW_TIMEZONE
    assert zones.set_timezone(db, 202, "берлин", expected_profile=initial[1])
    assert zones.read_timezone_snapshot(db, 202) == ("Europe/Berlin", initial[1])
    assert zones.read_timezone(db, 202) == "Europe/Berlin"
    with db.get_session() as session:
        client = session.get(Client, 202)
        assert (client.name, client.reminder_hours, client.second_reminder_hours) == ("Synthetic", None, 24)
    assert zones.set_timezone(db, 202, "Москва", expected_profile=initial[1])
    with db.get_session() as session:
        assert session.get(Client, 202).timezone_name is None


def test_removed_limassol_preset_does_not_rewrite_saved_timezone(db):
    generation = zones.read_timezone_snapshot(db, 202)[1]
    with db.get_session() as session:
        session.get(Client, 202).timezone_name = "Asia/Nicosia"
        session.commit()
    assert zones.read_timezone(db, 202) == "Asia/Nicosia"
    assert zones.read_timezone_snapshot(db, 202) == ("Asia/Nicosia", generation)
    with db.get_session() as session:
        assert session.get(Client, 202).timezone_name == "Asia/Nicosia"


def test_missing_profile_is_not_created_or_recreated_by_old_settings_dialog(db):
    old = zones.read_timezone_snapshot(db, 202)
    assert zones.read_timezone(db, 909) == zones.MOSCOW_TIMEZONE
    assert zones.read_timezone_snapshot(db, 909) is None
    assert zones.set_timezone(db, 909, "Берлин") is False
    with db.get_session() as session:
        assert ClientRepository(session).delete_all_user_data(202)
    assert zones.set_timezone(db, 202, "Берлин", expected_profile=old[1]) is False
    with db.get_session() as session:
        ClientRepository(session).save(Client(chat_id=202, name="New synthetic"))
    assert zones.read_timezone_snapshot(db, 202)[1] != old[1]
    assert zones.set_timezone(db, 202, "Берлин", expected_profile=old[1]) is False
    assert zones.read_timezone(db, 202) == zones.MOSCOW_TIMEZONE


def test_snapshot_requires_persisted_profile_lifetime_and_never_materializes_one(db):
    with db.get_session() as session:
        session.query(MeetingHistoryProfile).delete()
        session.commit()
    assert zones.read_timezone_snapshot(db, 202) is None
    assert zones.set_timezone(db, 202, "Берлин", expected_profile="f" * 32) is False
    with db.get_session() as session:
        assert session.query(MeetingHistoryProfile).count() == 0


def test_invalid_write_does_not_change_existing_value(db):
    assert zones.set_timezone(db, 202, "Тбилиси")
    with pytest.raises(ValueError):
        zones.set_timezone(db, 202, "UTC+99")
    assert zones.read_timezone(db, 202) == "Asia/Tbilisi"


@pytest.mark.parametrize("value", ["UTC+99", "", "Europe/Unknown", "PRIVATE_INVALID_ZONE"])
def test_invalid_stored_timezone_is_repairable_but_never_guessed(db, value):
    generation = zones.read_timezone_snapshot(db, 202)[1]
    with db.get_session() as session:
        session.get(Client, 202).timezone_name = value
        session.commit()
    assert zones.read_timezone_snapshot(db, 202) == (None, generation)
    with pytest.raises(DatabaseOperationError) as caught:
        zones.read_timezone(db, 202)
    assert str(caught.value) == zones.TIMEZONE_REPAIR_NOTICE
    with db.get_session() as session:
        assert session.get(Client, 202).timezone_name == value
    assert zones.set_timezone(db, 202, "Берлин", expected_profile=generation)
    assert zones.read_timezone(db, 202) == "Europe/Berlin"


@pytest.mark.parametrize("operation", [
    lambda db: zones.read_timezone(db, 202),
    lambda db: zones.read_timezone_snapshot(db, 202),
    lambda db: zones.set_timezone(db, 202, "Берлин"),
    lambda db: zones.read_context_timezone(SimpleNamespace(bot_data={"db": db}), 202),
])
def test_database_errors_are_not_silent_moscow_fallbacks(db, operation):
    with db.engine.begin() as connection:
        connection.exec_driver_sql("DROP TABLE clients")
    with pytest.raises(SQLAlchemyError):
        operation(db)


def test_context_lookup_supports_explicit_db_container_and_unconfigured_context(db):
    assert zones.set_timezone(db, 202, "Бангкок")
    assert zones.read_context_timezone(SimpleNamespace(bot_data={"db": db}), 202) == "Asia/Bangkok"
    assert zones.read_context_timezone(SimpleNamespace(bot_data={"di_container": SimpleNamespace(db=lambda: db)}), 202) == "Asia/Bangkok"
    assert zones.read_context_timezone(SimpleNamespace(bot_data={}), 202) == zones.MOSCOW_TIMEZONE
    assert zones.read_context_timezone(SimpleNamespace(), 202) == zones.MOSCOW_TIMEZONE


@pytest.fixture
def legacy(tmp_path):
    path = tmp_path / "client-timezones.sqlite3"
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    upgrade_database(engine, BASE)
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "INSERT INTO clients (chat_id,name,telegram_contact,reminder_hours,second_reminder_hours) "
            "VALUES (202,'Synthetic',NULL,NULL,24), (303,'Synthetic two',NULL,0.25,NULL)"
        )
        connection.exec_driver_sql(
            "INSERT INTO recurring_bookings (id,chat_id,day_of_week,time) VALUES (7,202,1,'12:00')"
        )
    yield engine, path
    engine.dispose()


def _snapshot(engine):
    with engine.connect() as connection:
        schema = tuple(connection.exec_driver_sql("SELECT type,name,tbl_name,sql FROM sqlite_master ORDER BY type,name"))
        rows = {name: tuple(connection.exec_driver_sql('SELECT * FROM "' + name.replace('"', '""') + '"'))
                for kind, name, _, _ in schema if kind == "table"}
        assert connection.exec_driver_sql("PRAGMA integrity_check").all() == [("ok",)]
        return schema, rows


def _downgrade(engine):
    with engine.connect() as connection:
        command.downgrade(_make_config(connection), BASE)


def test_migration_preserves_all_existing_data_and_moscow_defaults_and_is_idempotent(legacy):
    engine, path = legacy
    before = _snapshot(engine)
    assert upgrade_database(engine, TARGET) == TARGET
    after = _snapshot(engine)
    assert after[1]["clients"] == tuple((*row, None) for row in before[1]["clients"])
    for table, rows in before[1].items():
        if table not in {"clients", "alembic_version"}:
            assert after[1][table] == rows
    assert upgrade_database(engine, TARGET) == TARGET
    assert _snapshot(engine) == after
    with sqlite3.connect(path) as connection:
        validate_schema(connection)
    assert "timezone_name" in schema_for_revision(TARGET)["clients"]
    assert "timezone_name" not in schema_for_revision(BASE)["clients"]
    _downgrade(engine)
    assert current_revision(engine) == BASE
    assert "timezone_name" not in {column["name"] for column in inspect(engine).get_columns("clients")}
    assert _snapshot(engine)[1] == before[1]


def test_downgrade_preserves_a_manually_selected_timezone_by_refusing_loss(legacy):
    engine, _ = legacy
    upgrade_database(engine, TARGET)
    with engine.begin() as connection:
        connection.exec_driver_sql("UPDATE clients SET timezone_name='Europe/Berlin' WHERE chat_id=202")
    before = _snapshot(engine)
    with pytest.raises(RuntimeError, match="timezone preferences"):
        _downgrade(engine)
    assert _snapshot(engine) == before


@pytest.mark.parametrize("direction", ["upgrade", "downgrade"])
@pytest.mark.parametrize("timing", ["before_cursor_execute", "after_cursor_execute"])
def test_migration_revision_failure_rolls_back_schema_and_data(legacy, direction, timing):
    engine, _ = legacy
    if direction == "downgrade":
        upgrade_database(engine, TARGET)
    before = _snapshot(engine)

    def fail(connection, cursor, statement, parameters, context, executemany):
        if " ".join(statement.split()).startswith("UPDATE alembic_version"):
            raise RuntimeError("synthetic revision failure")

    event.listen(engine, timing, fail)
    try:
        with pytest.raises(RuntimeError, match="synthetic revision failure"):
            _downgrade(engine) if direction == "downgrade" else upgrade_database(engine, TARGET)
    finally:
        event.remove(engine, timing, fail)
    assert _snapshot(engine) == before


def test_backup_restore_retains_preference_and_original_scheduling_time(legacy, tmp_path):
    engine, path = legacy
    upgrade_database(engine, TARGET)
    with engine.begin() as connection:
        connection.exec_driver_sql("UPDATE clients SET timezone_name='Europe/Berlin' WHERE chat_id=202")
    backup = DatabaseBackupService(path, tmp_path / "backups").create_backup()
    restored = tmp_path / "restored.sqlite3"
    restore_database(backup.path, restored)
    with sqlite3.connect(restored) as connection:
        assert connection.execute("SELECT timezone_name,reminder_hours,second_reminder_hours FROM clients WHERE chat_id=202").fetchone() == ("Europe/Berlin", None, 24)
        assert connection.execute("SELECT day_of_week,time FROM recurring_bookings").fetchall() == [(1, "12:00")]
        validate_schema(connection)
