import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from scenario_support import seed_completed_meeting
from telegram.error import NetworkError

from appointment_bot.config import DEFAULT_TIMEZONE
from appointment_bot.backup_remote import RemoteBackupError, RemoteBackupResult
from appointment_bot.backups import BackupError, BackupResult
from appointment_bot.database import (
    Client,
    ClientRepository,
    Database,
    RecurringBooking,
    RecurringBookingRepository,
    RecurringBookingSkipRepository,
)
from appointment_bot.scheduler import SchedulerService
from appointment_bot.services import (
    BulkCancellationResult,
    CancellationResult,
)


@pytest.mark.asyncio
async def test_system_health_job_uses_monitor():
    health_monitor = SimpleNamespace(run_check=AsyncMock())
    service = SchedulerService(
        db=make_database(),
        booking_service=AsyncMock(),
        health_monitor=health_monitor,
    )
    bot = SimpleNamespace()

    await service.check_system_health(SimpleNamespace(bot=bot))

    health_monitor.run_check.assert_awaited_once_with(bot)


@pytest.mark.asyncio
async def test_database_backup_runs_without_success_notification(tmp_path):
    backup_path = tmp_path / "backup.sqlite3"
    backup_service = SimpleNamespace(
        create_daily_backup=Mock(
            return_value=BackupResult(backup_path, created=True, removed_count=2)
        )
    )
    bot = SimpleNamespace(send_message=AsyncMock())
    service = SchedulerService(
        db=make_database(),
        booking_service=AsyncMock(),
        backup_service=backup_service,
    )

    await service.backup_database(SimpleNamespace(bot=bot))

    backup_service.create_daily_backup.assert_called_once()
    bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("recovery", ["none", "at_recheck", "before_recheck"])
async def test_database_backup_confirms_failure_with_one_recheck_before_alert(mocker, tmp_path, recovery):
    from appointment_bot.scheduler_maintenance import BACKUP_RECHECK_JOB
    clock = SimpleNamespace(now=0.0)
    mocker.patch("appointment_bot.scheduler_maintenance.time", SimpleNamespace(monotonic=lambda: clock.now))
    backup_service = SimpleNamespace(
        create_daily_backup=Mock(side_effect=BackupError("disk full"))
    )
    bot = SimpleNamespace(send_message=AsyncMock())
    mocker.patch("appointment_bot.scheduler_maintenance.settings.NOTIFY_USER_ID", 777)
    mocker.patch("appointment_bot.scheduler_maintenance.settings.MONITORING_NOTIFY_ADMIN", True)
    service = SchedulerService(
        db=make_database(),
        booking_service=AsyncMock(),
        backup_service=backup_service,
    )

    retry_job = SimpleNamespace(name=BACKUP_RECHECK_JOB, callback=service.backup_database)
    ctx = SimpleNamespace(bot=bot, job_queue=SimpleNamespace(run_once=Mock(return_value=retry_job)),
                          job=SimpleNamespace(name="database_backup", callback=service.backup_database))
    await service.backup_database(ctx)
    clock.now = 299.999
    await service.backup_database(ctx)
    ctx.job_queue.run_once.assert_called_once_with(service.backup_database, when=300, name=BACKUP_RECHECK_JOB)
    bot.send_message.assert_not_awaited()
    if recovery != "none":
        backup_service.create_daily_backup.side_effect = None
        backup_service.create_daily_backup.return_value = BackupResult(tmp_path / "daily.sqlite3", created=False)
    if recovery == "before_recheck":
        await service.backup_database(ctx)
    calls = backup_service.create_daily_backup.call_count
    ctx.job = retry_job
    clock.now = 300
    await retry_job.callback(ctx)
    await retry_job.callback(ctx)
    assert backup_service.create_daily_backup.call_count == calls + int(recovery != "before_recheck")
    assert bot.send_message.await_count == int(recovery == "none")
    if recovery == "none":
        assert bot.send_message.await_args.args[0] == 777
        clock.now = 86400
        await service.backup_database(SimpleNamespace(bot=bot))
        bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_database_backup_uploads_existing_daily_copy_to_remote(tmp_path):
    backup_path = tmp_path / "backup.sqlite3"
    backup_service = SimpleNamespace(
        create_daily_backup=Mock(
            return_value=BackupResult(backup_path, created=False)
        )
    )
    remote_storage = SimpleNamespace(
        upload=Mock(
            return_value=RemoteBackupResult(
                local_path=backup_path,
                remote_path="archive:backups/backup.sqlite3",
            )
        )
    )
    bot = SimpleNamespace(send_message=AsyncMock())
    service = SchedulerService(
        db=make_database(),
        booking_service=AsyncMock(),
        backup_service=backup_service,
        remote_backup_storage=remote_storage,
    )

    await service.backup_database(SimpleNamespace(bot=bot))

    remote_storage.upload.assert_called_once_with(backup_path)
    bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_remote_backup_failure_notifies_admin_but_keeps_local_copy(
        mocker,
        tmp_path,
):
    clock = SimpleNamespace(now=0.0)
    mocker.patch("appointment_bot.scheduler_maintenance.time", SimpleNamespace(monotonic=lambda: clock.now))
    backup_path = tmp_path / "backup.sqlite3"
    backup_service = SimpleNamespace(
        create_daily_backup=Mock(
            return_value=BackupResult(backup_path, created=True)
        )
    )
    remote_storage = SimpleNamespace(
        upload=Mock(side_effect=RemoteBackupError("remote unavailable"))
    )
    bot = SimpleNamespace(send_message=AsyncMock())
    mocker.patch("appointment_bot.scheduler_maintenance.settings.NOTIFY_USER_ID", 777)
    mocker.patch("appointment_bot.scheduler_maintenance.settings.MONITORING_NOTIFY_ADMIN", True)
    service = SchedulerService(
        db=make_database(),
        booking_service=AsyncMock(),
        backup_service=backup_service,
        remote_backup_storage=remote_storage,
        health_monitor=SimpleNamespace(run_check=AsyncMock()),
    )

    await service.backup_database(SimpleNamespace(bot=bot))

    backup_service.create_daily_backup.assert_called_once()
    remote_storage.upload.assert_called_once_with(backup_path)
    bot.send_message.assert_not_awaited()
    clock.now = 300
    bot.send_message.side_effect = NetworkError("temporary")
    await service.backup_database(SimpleNamespace(bot=bot))
    bot.send_message.assert_awaited_once()
    bot.send_message.side_effect = None
    await service.check_system_health(SimpleNamespace(bot=bot))
    await service.check_system_health(SimpleNamespace(bot=bot))
    assert bot.send_message.await_count == 2 and remote_storage.upload.call_count == 2
    assert bot.send_message.await_args.args[0] == 777
    assert "внешнее хранилище" in bot.send_message.await_args.args[1]


def make_database() -> Database:
    db = Database("sqlite:///:memory:")
    db.init_models()
    return db


@pytest.mark.asyncio
async def test_reminder_is_sent_only_once(mocker):
    db = make_database()
    session = db.get_session()
    try:
        ClientRepository(session).save(
            Client(chat_id=123, name="Тест", reminder_hours=3)
        )
    finally:
        session.close()

    start = datetime.datetime.now(DEFAULT_TIMEZONE) + datetime.timedelta(hours=2)
    get_appointments = mocker.patch(
        "appointment_bot.scheduler_reminders.gc_services.get_user_appointments_batch",
        new_callable=AsyncMock,
        return_value={
            123: [{
                "id": "event-1",
                "start": {"dateTime": start.isoformat()},
            }],
        },
    )
    bot = SimpleNamespace(send_message=AsyncMock())
    context = SimpleNamespace(bot=bot)
    service = SchedulerService(db=db, booking_service=AsyncMock())

    await service.check_and_send_reminders(context)
    await service.check_and_send_reminders(context)

    assert get_appointments.await_count == 2
    bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_reminders_use_one_calendar_request_for_multiple_users(mocker):
    db = make_database()
    session = db.get_session()
    try:
        repo = ClientRepository(session)
        repo.save(Client(chat_id=101, name="Первый", reminder_hours=3))
        repo.save(Client(chat_id=202, name="Второй", reminder_hours=3))
    finally:
        session.close()

    start = datetime.datetime.now(DEFAULT_TIMEZONE) + datetime.timedelta(hours=2)
    get_appointments = mocker.patch(
        "appointment_bot.scheduler_reminders.gc_services.get_user_appointments_batch",
        new_callable=AsyncMock,
        return_value={
            101: [{"id": "event-101", "start": {"dateTime": start.isoformat()}}],
            202: [{"id": "event-202", "start": {"dateTime": start.isoformat()}}],
        },
    )
    bot = SimpleNamespace(send_message=AsyncMock())
    service = SchedulerService(db=db, booking_service=AsyncMock())

    await service.check_and_send_reminders(SimpleNamespace(bot=bot))

    get_appointments.assert_awaited_once()
    assert bot.send_message.await_count == 2


@pytest.mark.asyncio
async def test_recurring_booking_uses_clients_from_database(mocker):
    db = make_database()
    tomorrow = datetime.datetime.now(DEFAULT_TIMEZONE).date() + datetime.timedelta(days=1)

    session = db.get_session()
    try:
        ClientRepository(session).save(Client(chat_id=321, name="Клиент"))
        subscription = RecurringBookingRepository(session).create_or_update(
            chat_id=321,
            day_of_week=tomorrow.weekday(),
            time="10:00",
        )
        subscription_id = subscription.id
    finally:
        session.close()

    mocker.patch(
        "appointment_bot.scheduler_recurring.gc_services.get_user_appointments_batch",
        new_callable=AsyncMock,
        return_value={321: []},
    )
    available_slot = {
        "event_id": "free-1",
        "etag": '"version-1"',
        "time_str": "10:00",
        "start_obj": {"dateTime": "2030-01-01T10:00:00+03:00"},
        "end_obj": {"dateTime": "2030-01-01T11:00:00+03:00"},
    }
    mocker.patch(
        "appointment_bot.scheduler_recurring.gc_services.get_free_slots_for_date_range",
        new_callable=AsyncMock,
        return_value={
            tomorrow.isoformat(): [available_slot],
        },
    )
    mocker.patch(
        "appointment_bot.scheduler_recurring.gc_services.get_free_slots",
        new_callable=AsyncMock,
        return_value=[available_slot],
    )
    mocker.patch("appointment_bot.scheduler_recurring.asyncio.sleep", new_callable=AsyncMock)

    booking_service = SimpleNamespace(
        book_appointment=AsyncMock(return_value=True),
        check_booking_limit=AsyncMock(return_value=False),
        notify_admin_of_new_booking=AsyncMock(),
    )
    bot = SimpleNamespace(send_message=AsyncMock())
    service = SchedulerService(db=db, booking_service=booking_service)

    await service.process_recurring_bookings(SimpleNamespace(bot=bot))

    booking_service.book_appointment.assert_awaited_once()
    assert (
        booking_service.book_appointment.await_args.kwargs[
            "recurring_subscription_id"
        ]
        == subscription_id
    )
    bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_recurring_scheduler_removes_orphaned_rule_before_processing():
    db = make_database()
    session = db.get_session()
    try:
        session.add(RecurringBooking(
            chat_id=987654,
            day_of_week=1,
            time="10:00",
        ))
        session.commit()
    finally:
        session.close()

    booking_service = SimpleNamespace(
        book_appointment=AsyncMock(),
        check_booking_limit=AsyncMock(),
    )
    await SchedulerService(db=db, booking_service=booking_service).process_recurring_bookings(
        SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
    )

    booking_service.book_appointment.assert_not_awaited()
    session = db.get_session()
    try:
        assert RecurringBookingRepository(session).get_by_chat_id(987654) is None
    finally:
        session.close()


@pytest.mark.asyncio
async def test_recurring_booking_is_not_masked_by_other_time_on_same_date(mocker):
    db = make_database()
    target_date = (
        datetime.datetime.now(DEFAULT_TIMEZONE).date()
        + datetime.timedelta(days=1)
    )
    chat_id = 323

    session = db.get_session()
    try:
        ClientRepository(session).save(Client(chat_id=chat_id, name="Клиент"))
        RecurringBookingRepository(session).create_or_update(
            chat_id=chat_id,
            day_of_week=target_date.weekday(),
            time="10:00",
        )
    finally:
        session.close()

    target_slot = {
        "event_id": "recurring-slot",
        "etag": '"slot-version"',
        "time_str": "10:00",
        "start_obj": {"dateTime": f"{target_date.isoformat()}T10:00:00+03:00"},
        "end_obj": {"dateTime": f"{target_date.isoformat()}T11:00:00+03:00"},
    }
    mocker.patch(
        "appointment_bot.scheduler_recurring.gc_services.get_user_appointments_batch",
        new_callable=AsyncMock,
        return_value={
            chat_id: [{
                "id": "manual-other-time",
                "start": {
                    "dateTime": f"{target_date.isoformat()}T14:00:00+03:00",
                },
            }],
        },
    )
    mocker.patch(
        "appointment_bot.scheduler_recurring.gc_services.get_free_slots_for_date_range",
        new_callable=AsyncMock,
        return_value={target_date.isoformat(): [target_slot]},
    )
    mocker.patch(
        "appointment_bot.scheduler_recurring.gc_services.get_free_slots",
        new_callable=AsyncMock,
        return_value=[target_slot],
    )
    mocker.patch(
        "appointment_bot.scheduler_recurring.asyncio.sleep",
        new_callable=AsyncMock,
    )
    booking_service = SimpleNamespace(
        book_appointment=AsyncMock(return_value=True),
        check_booking_limit=AsyncMock(return_value=False),
        notify_admin_of_new_booking=AsyncMock(),
    )

    await SchedulerService(
        db=db,
        booking_service=booking_service,
    ).process_recurring_bookings(
        SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
    )

    booking_service.book_appointment.assert_awaited_once()
    assert booking_service.book_appointment.await_args.kwargs["slot_info"] == target_slot


@pytest.mark.asyncio
async def test_recurring_booking_recognizes_same_local_time_across_timezones(mocker):
    db = make_database()
    target_date = (
        datetime.datetime.now(DEFAULT_TIMEZONE).date()
        + datetime.timedelta(days=1)
    )
    chat_id = 324

    session = db.get_session()
    try:
        ClientRepository(session).save(Client(chat_id=chat_id, name="Клиент"))
        RecurringBookingRepository(session).create_or_update(
            chat_id=chat_id,
            day_of_week=target_date.weekday(),
            time="10:00",
        )
    finally:
        session.close()

    existing_start_utc = datetime.datetime.combine(
        target_date,
        datetime.time(hour=10),
        tzinfo=DEFAULT_TIMEZONE,
    ).astimezone(datetime.timezone.utc)
    mocker.patch(
        "appointment_bot.scheduler_recurring.gc_services.get_user_appointments_batch",
        new_callable=AsyncMock,
        return_value={
            chat_id: [{
                "id": "already-at-recurring-time",
                "start": {"dateTime": existing_start_utc.isoformat()},
            }],
        },
    )
    mocker.patch(
        "appointment_bot.scheduler_recurring.gc_services.get_free_slots_for_date_range",
        new_callable=AsyncMock,
        return_value={},
    )
    mocker.patch(
        "appointment_bot.scheduler_recurring.asyncio.sleep",
        new_callable=AsyncMock,
    )
    booking_service = SimpleNamespace(
        book_appointment=AsyncMock(return_value=True),
        check_booking_limit=AsyncMock(return_value=False),
        notify_admin_of_new_booking=AsyncMock(),
    )

    await SchedulerService(
        db=db,
        booking_service=booking_service,
    ).process_recurring_bookings(
        SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
    )

    booking_service.book_appointment.assert_not_awaited()


@pytest.mark.parametrize("has_rule_marker", [True, False])
@pytest.mark.asyncio
async def test_cancelled_recurring_occurrence_is_not_created_again(
        mocker,
        has_rule_marker,
):
    db = make_database()
    target_date = (
        datetime.datetime.now(DEFAULT_TIMEZONE).date()
        + datetime.timedelta(days=1)
    )
    chat_id = 325

    session = db.get_session()
    try:
        ClientRepository(session).save(Client(chat_id=chat_id, name="Клиент"))
        subscription = RecurringBookingRepository(session).create_or_update(
            chat_id=chat_id,
            day_of_week=target_date.weekday(),
            time="10:00",
        )
        subscription_id = subscription.id
    finally:
        session.close()

    target_slot = {
        "event_id": "slot-that-must-stay-free",
        "etag": '"slot-version"',
        "time_str": "10:00",
        "start_obj": {"dateTime": f"{target_date.isoformat()}T10:00:00+03:00"},
        "end_obj": {"dateTime": f"{target_date.isoformat()}T11:00:00+03:00"},
    }
    booking_service = SimpleNamespace(
        cancel_appointment_with_details=AsyncMock(return_value=CancellationResult(
            cancelled=True,
            target_date=target_date.isoformat(),
            target_time="10:00",
            recurring_subscription_id=(subscription_id if has_rule_marker else None),
        )),
        book_appointment=AsyncMock(return_value=True),
        check_booking_limit=AsyncMock(return_value=False),
        notify_admin_of_new_booking=AsyncMock(),
    )
    service = SchedulerService(db=db, booking_service=booking_service)

    assert await service.cancel_appointment("recurring-event", chat_id) is True
    session = db.get_session()
    try:
        assert RecurringBookingSkipRepository(session).is_skipped(
            subscription_id,
            target_date.isoformat(),
        ) is True
    finally:
        session.close()

    mocker.patch(
        "appointment_bot.scheduler_recurring.gc_services.get_user_appointments_batch",
        new_callable=AsyncMock,
        return_value={chat_id: []},
    )
    mocker.patch(
        "appointment_bot.scheduler_recurring.gc_services.get_free_slots_for_date_range",
        new_callable=AsyncMock,
        return_value={target_date.isoformat(): [target_slot]},
    )
    fresh_slots = mocker.patch(
        "appointment_bot.scheduler_recurring.gc_services.get_free_slots",
        new_callable=AsyncMock,
        return_value=[target_slot],
    )
    mocker.patch(
        "appointment_bot.scheduler_recurring.asyncio.sleep",
        new_callable=AsyncMock,
    )

    await service.process_recurring_bookings(
        SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
    )

    booking_service.book_appointment.assert_not_awaited()
    fresh_slots.assert_not_awaited()


@pytest.mark.asyncio
async def test_deleting_rule_cancels_only_its_automatic_appointments(mocker):
    db = make_database()
    chat_id = 328
    session = db.get_session()
    try:
        ClientRepository(session).save(Client(chat_id=chat_id, name="Клиент"))
        subscription = RecurringBookingRepository(session).create_or_update(
            chat_id,
            1,
            "09:00",
        )
        subscription_id = subscription.id
    finally:
        session.close()

    mocker.patch(
        "appointment_bot.scheduler_recurring.gc_services.get_raw_user_appointments",
        new_callable=AsyncMock,
        return_value=[
            {
                "id": "manual-appointment",
                "extendedProperties": {"private": {
                    "booking_origin": "manual",
                }},
            },
            {
                "id": "matching-automatic-appointment",
                "extendedProperties": {"private": {
                    "booking_origin": "recurring",
                    "recurring_subscription_id": str(subscription_id),
                }},
            },
            {
                "id": "foreign-automatic-appointment",
                "extendedProperties": {"private": {
                    "booking_origin": "recurring",
                    "recurring_subscription_id": str(subscription_id + 1),
                }},
            },
        ],
    )
    booking_service = SimpleNamespace(
        cancel_appointments=AsyncMock(return_value=BulkCancellationResult(
            requested=1,
            cancelled=1,
            already_absent=0,
            failed=0,
        )),
    )
    service = SchedulerService(db=db, booking_service=booking_service)

    result = await service.delete_recurring_booking(
        chat_id,
        cancel_future_appointments=True,
    )

    assert result.rule_deleted is True
    assert result.cancelled == 1
    assert result.failed == 0
    booking_service.cancel_appointments.assert_awaited_once_with(
        ["matching-automatic-appointment"],
        chat_id,
    )
    session = db.get_session()
    try:
        assert RecurringBookingRepository(session).get_by_chat_id(chat_id) is None
    finally:
        session.close()


@pytest.mark.asyncio
async def test_deleting_rule_stays_disabled_after_partial_automatic_cancellation(mocker):
    db = make_database()
    chat_id = 329
    session = db.get_session()
    try:
        ClientRepository(session).save(Client(chat_id=chat_id, name="Клиент"))
        subscription = RecurringBookingRepository(session).create_or_update(
            chat_id,
            1,
            "09:00",
        )
        subscription_id = subscription.id
    finally:
        session.close()

    mocker.patch(
        "appointment_bot.scheduler_recurring.gc_services.get_raw_user_appointments",
        new_callable=AsyncMock,
        return_value=[{
            "id": "automatic-appointment",
            "extendedProperties": {"private": {
                "booking_origin": "recurring",
                "recurring_subscription_id": str(subscription_id),
            }},
        }],
    )
    booking_service = SimpleNamespace(
        cancel_appointments=AsyncMock(return_value=BulkCancellationResult(
            requested=1,
            cancelled=0,
            already_absent=0,
            failed=1,
        )),
    )
    service = SchedulerService(db=db, booking_service=booking_service)

    result = await service.delete_recurring_booking(
        chat_id,
        cancel_future_appointments=True,
    )

    assert result.rule_deleted is True
    assert result.failed == 1
    session = db.get_session()
    try:
        assert RecurringBookingRepository(session).get_by_chat_id(chat_id) is None
    finally:
        session.close()


async def _seed_replacement_scenario(scenario):
    seed_completed_meeting(scenario)
    day = scenario.calendar.today + datetime.timedelta(days=2)
    with scenario.db.get_session() as session:
        rule_id = RecurringBookingRepository(session).create_or_update(101, day.weekday(), "12:00").id
    for event_id, days, marker in (
        ("old-0", 2, rule_id), ("old-1", 9, rule_id),
        ("manual", 4, None), ("foreign-rule", 5, rule_id + 100),
    ):
        event = scenario.calendar.add_slot(event_id, days=days)
        await scenario.booking.book_appointment(
            101, "Synthetic", None, scenario.calendar.slot(event), recurring_subscription_id=marker,
        )
    new = scenario.calendar.add_slot("replacement", days=3, hour=13)
    scenario.calendar.writes.clear()
    return rule_id, dict(
        chat_id=101, day_of_week=(day + datetime.timedelta(days=1)).weekday(), time="13:00",
        user_name="Synthetic", telegram_contact=None, slot_info=scenario.calendar.slot(new),
    )


@pytest.mark.asyncio
async def test_replacing_rule_cancels_only_old_automatic_appointments(booking_scenario):
    from appointment_bot.rescheduling import owned

    scenario = booking_scenario
    rule_id, arguments = await _seed_replacement_scenario(scenario)
    scheduler = SchedulerService(scenario.db, scenario.booking)

    result = await scheduler.replace_recurring_booking(**arguments)

    assert result.status == "success"
    assert result.schedule_changed is True
    assert result.cancelled_old_appointments == 2
    assert [event_id for event_id, _ in scenario.calendar.writes] == ["replacement", "old-0", "old-1"]
    assert owned(scenario.calendar.events["manual"], 101)
    assert owned(scenario.calendar.events["foreign-rule"], 101)
    with scenario.db.get_session() as session:
        updated = RecurringBookingRepository(session).get_by_chat_id(101)
        assert (updated.id, updated.day_of_week, updated.time) == (rule_id, arguments["day_of_week"], "13:00")


@pytest.mark.asyncio
async def test_replacing_rule_stops_if_old_automatic_cancellation_is_partial(booking_scenario, monkeypatch):
    from appointment_bot import google_calendar_services as calendar
    from appointment_bot.rescheduling import owned

    scenario = booking_scenario
    rule_id, arguments = await _seed_replacement_scenario(scenario)
    scheduler = SchedulerService(scenario.db, scenario.booking)
    original_update = calendar.update_event
    fail = True

    async def uncertain(event_id, *args, **kwargs):
        nonlocal fail
        if event_id == "old-1" and fail:
            fail = False
            raise calendar.CalendarWriteUncertainError("Synthetic partial release failure")
        return await original_update(event_id, *args, **kwargs)

    monkeypatch.setattr(calendar, "update_event", uncertain)
    result = await scheduler.replace_recurring_booking(**arguments)

    assert result.status == "pending"
    assert [event_id for event_id, _ in scenario.calendar.writes] == ["replacement", "old-0"]
    assert owned(scenario.calendar.events["replacement"], 101)
    assert owned(scenario.calendar.events["old-1"], 101)
    assert scheduler._recurring.replacements.pending(101)["phase"] == "release"
    with scenario.db.get_session() as session:
        updated = RecurringBookingRepository(session).get_by_chat_id(101)
        assert (updated.id, updated.day_of_week, updated.time) == (rule_id, arguments["day_of_week"], "13:00")
    assert (await scheduler._recurring.replacements.resume(101)).status == "success"
    assert [event_id for event_id, _ in scenario.calendar.writes] == ["replacement", "old-0", "old-1"]


@pytest.mark.asyncio
async def test_recurring_booking_stops_if_rule_is_deleted_before_booking(mocker):
    db = make_database()
    tomorrow = datetime.datetime.now(DEFAULT_TIMEZONE).date() + datetime.timedelta(days=1)
    chat_id = 322

    session = db.get_session()
    try:
        ClientRepository(session).save(Client(chat_id=chat_id, name="Клиент"))
        RecurringBookingRepository(session).create_or_update(
            chat_id=chat_id,
            day_of_week=tomorrow.weekday(),
            time="10:00",
        )
    finally:
        session.close()

    available_slot = {
        "event_id": "free-1",
        "etag": '"version-1"',
        "time_str": "10:00",
        "start_obj": {"dateTime": f"{tomorrow.isoformat()}T10:00:00+03:00"},
        "end_obj": {"dateTime": f"{tomorrow.isoformat()}T11:00:00+03:00"},
    }
    mocker.patch(
        "appointment_bot.scheduler_recurring.gc_services.get_user_appointments_batch",
        new_callable=AsyncMock,
        return_value={chat_id: []},
    )
    mocker.patch(
        "appointment_bot.scheduler_recurring.gc_services.get_free_slots_for_date_range",
        new_callable=AsyncMock,
        return_value={tomorrow.isoformat(): [available_slot]},
    )

    async def delete_rule_during_refresh(_date_str, *, include_recommendations):
        assert include_recommendations is False
        session = db.get_session()
        try:
            RecurringBookingRepository(session).delete_by_chat_id(chat_id)
        finally:
            session.close()
        return [available_slot]

    mocker.patch(
        "appointment_bot.scheduler_recurring.gc_services.get_free_slots",
        new_callable=AsyncMock,
        side_effect=delete_rule_during_refresh,
    )
    booking_service = SimpleNamespace(
        book_appointment=AsyncMock(return_value=True),
        check_booking_limit=AsyncMock(return_value=False),
        notify_admin_of_new_booking=AsyncMock(),
    )

    await SchedulerService(db=db, booking_service=booking_service).process_recurring_bookings(
        SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock()))
    )

    booking_service.book_appointment.assert_not_awaited()


@pytest.mark.asyncio
async def test_recurring_booking_reserves_future_weeks_up_to_active_limit(mocker):
    db = make_database()
    today = datetime.datetime.now(DEFAULT_TIMEZONE).date()
    first_date = today + datetime.timedelta(days=1)
    target_dates = [
        first_date + datetime.timedelta(days=7 * index)
        for index in range(5)
    ]

    session = db.get_session()
    try:
        ClientRepository(session).save(Client(chat_id=777, name="Регулярный клиент"))
        RecurringBookingRepository(session).create_or_update(
            chat_id=777,
            day_of_week=first_date.weekday(),
            time="10:00",
        )
    finally:
        session.close()

    mocker.patch(
        "appointment_bot.scheduler_recurring.gc_services.get_user_appointments_batch",
        new_callable=AsyncMock,
        return_value={
            777: [{
                "id": "already-booked",
                "start": {"dateTime": f"{first_date.isoformat()}T10:00:00+03:00"},
            }],
        },
    )
    slots_by_date = {}
    for index, target_date in enumerate(target_dates[1:], start=1):
        slots_by_date[target_date.isoformat()] = [{
            "event_id": f"free-{index}",
            "etag": f'"version-{index}"',
            "time_str": "10:00",
            "start_obj": {"dateTime": f"{target_date.isoformat()}T10:00:00+03:00"},
            "end_obj": {"dateTime": f"{target_date.isoformat()}T11:00:00+03:00"},
        }]
    mocker.patch(
        "appointment_bot.scheduler_recurring.gc_services.get_free_slots_for_date_range",
        new_callable=AsyncMock,
        return_value=slots_by_date,
    )
    async def refreshed_slots(date_str, *, include_recommendations):
        assert include_recommendations is False
        return [
            {**slot, "etag": f'"fresh-{date_str}"'}
            for slot in slots_by_date.get(date_str, [])
        ]

    mocker.patch(
        "appointment_bot.scheduler_recurring.gc_services.get_free_slots",
        new_callable=AsyncMock,
        side_effect=refreshed_slots,
    )
    mocker.patch("appointment_bot.scheduler_recurring.asyncio.sleep", new_callable=AsyncMock)

    async def active_limit_reached(_chat_id, active_appointments, *, self_service):
        assert not self_service
        return len(active_appointments) >= 4

    booking_service = SimpleNamespace(
        book_appointment=AsyncMock(return_value=True),
        check_booking_limit=AsyncMock(side_effect=active_limit_reached),
        notify_admin_of_new_booking=AsyncMock(),
    )
    bot = SimpleNamespace(send_message=AsyncMock())

    await SchedulerService(db=db, booking_service=booking_service).process_recurring_bookings(
        SimpleNamespace(bot=bot)
    )

    assert booking_service.book_appointment.await_count == 3
    booked_event_ids = [
        call.kwargs["slot_info"]["event_id"]
        for call in booking_service.book_appointment.await_args_list
    ]
    assert booked_event_ids == ["free-1", "free-2", "free-3"]
    assert all(
        call.kwargs["slot_info"]["etag"].startswith('"fresh-')
        for call in booking_service.book_appointment.await_args_list
    )
    assert booking_service.notify_admin_of_new_booking.await_count == 3
    bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_recurring_bookings_batch_calendar_queries(mocker):
    db = make_database()
    tomorrow = datetime.datetime.now(DEFAULT_TIMEZONE).date() + datetime.timedelta(days=1)
    session = db.get_session()
    try:
        client_repo = ClientRepository(session)
        subscription_repo = RecurringBookingRepository(session)
        client_repo.save(Client(chat_id=101, name="Первый"))
        client_repo.save(Client(chat_id=202, name="Второй"))
        subscription_repo.create_or_update(101, tomorrow.weekday(), "10:00")
        subscription_repo.create_or_update(202, tomorrow.weekday(), "11:00")
    finally:
        session.close()

    appointments_batch = mocker.patch(
        "appointment_bot.scheduler_recurring.gc_services.get_user_appointments_batch",
        new_callable=AsyncMock,
        return_value={101: [], 202: []},
    )
    available_slots = [
        {
            "event_id": "free-101",
            "etag": '"version-101"',
            "time_str": "10:00",
            "start_obj": {"dateTime": "2030-01-01T10:00:00+03:00"},
            "end_obj": {"dateTime": "2030-01-01T11:00:00+03:00"},
        },
        {
            "event_id": "free-202",
            "etag": '"version-202"',
            "time_str": "11:00",
            "start_obj": {"dateTime": "2030-01-01T11:00:00+03:00"},
            "end_obj": {"dateTime": "2030-01-01T12:00:00+03:00"},
        },
    ]
    slots_batch = mocker.patch(
        "appointment_bot.scheduler_recurring.gc_services.get_free_slots_for_date_range",
        new_callable=AsyncMock,
        return_value={
            tomorrow.isoformat(): available_slots,
        },
    )
    fresh_slots = mocker.patch(
        "appointment_bot.scheduler_recurring.gc_services.get_free_slots",
        new_callable=AsyncMock,
        return_value=available_slots,
    )
    mocker.patch("appointment_bot.scheduler_recurring.asyncio.sleep", new_callable=AsyncMock)
    booking_service = SimpleNamespace(
        book_appointment=AsyncMock(return_value=True),
        check_booking_limit=AsyncMock(return_value=False),
        notify_admin_of_new_booking=AsyncMock(),
    )
    bot = SimpleNamespace(send_message=AsyncMock())

    await SchedulerService(db=db, booking_service=booking_service).process_recurring_bookings(
        SimpleNamespace(bot=bot)
    )

    appointments_batch.assert_awaited_once()
    slots_batch.assert_awaited_once()
    assert fresh_slots.await_count == 2
    assert booking_service.book_appointment.await_count == 2


@pytest.mark.asyncio
async def test_recurring_problem_is_not_reported_every_day_for_same_date(mocker):
    db = make_database()
    tomorrow = datetime.datetime.now(DEFAULT_TIMEZONE).date() + datetime.timedelta(days=1)
    session = db.get_session()
    try:
        ClientRepository(session).save(Client(chat_id=654, name="Клиент"))
        RecurringBookingRepository(session).create_or_update(
            chat_id=654,
            day_of_week=tomorrow.weekday(),
            time="10:00",
        )
    finally:
        session.close()

    mocker.patch(
        "appointment_bot.scheduler_recurring.gc_services.get_user_appointments_batch",
        new_callable=AsyncMock,
        return_value={654: []},
    )
    mocker.patch(
        "appointment_bot.scheduler_recurring.gc_services.get_free_slots_for_date_range",
        new_callable=AsyncMock,
        return_value={},
    )
    mocker.patch("appointment_bot.scheduler_recurring.asyncio.sleep", new_callable=AsyncMock)

    booking_service = SimpleNamespace(
        book_appointment=AsyncMock(return_value=True),
        check_booking_limit=AsyncMock(return_value=False),
        notify_admin_of_new_booking=AsyncMock(),
    )
    bot = SimpleNamespace(send_message=AsyncMock())
    service = SchedulerService(db=db, booking_service=booking_service)

    await service.process_recurring_bookings(SimpleNamespace(bot=bot))
    first_run_messages = bot.send_message.await_count
    await service.process_recurring_bookings(SimpleNamespace(bot=bot))

    assert first_run_messages >= 1
    assert bot.send_message.await_count == first_run_messages
