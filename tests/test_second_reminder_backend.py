"""Optional second reminders reuse existing delivery identities and batch reads."""

import datetime as dt
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event
from telegram.error import Forbidden, TelegramError

from appointment_bot import scheduler_reminders
from appointment_bot.config import DEFAULT_TIMEZONE
from appointment_bot.database import Database
from appointment_bot.database_models import BlockedUser, Client, ClientArchive, ClientSessionLink, PendingReschedule, SentReminder
from appointment_bot.reminder_settings import FIFTEEN_MINUTES_HOURS, format_reminders, reminder_intervals
from appointment_bot.repositories import ClientRepository, SentReminderRepository
from appointment_bot.scheduler_reminders import ReminderScheduler


@pytest.mark.parametrize("primary,secondary,expected,label", [
    (None, None, (), "выключены"),
    (0, -1, (), "выключены"),
    (True, "24", (), "выключены"),
    (24.0, False, (), "выключены"),
    (None, 1, (1,), "за 1 ч."),
    (24, 1, (24, 1), "за 24 ч. и за 1 ч."),
    (1, 24, (24, 1), "за 24 ч. и за 1 ч."),
    (1, 1, (1,), "за 1 ч."),
    (72, None, (72,), "за 72 ч."),
    (0.25, None, (0.25,), "за 15 мин."),
    (0.25, 24, (24, 0.25), "за 24 ч. и за 15 мин."),
    (None, 0.25, (0.25,), "за 15 мин."),
    (0.25, 0.25, (0.25,), "за 15 мин."),
    (0.5, float("nan"), (), "выключены"),
    (float("inf"), "0.25", (), "выключены"),
])
def test_normalized_intervals_and_labels(primary, secondary, expected, label):
    assert reminder_intervals(primary, secondary) == expected
    assert format_reminders(primary, secondary) == label


@pytest.fixture
def db():
    database = Database("sqlite:///:memory:")
    database.init_models()
    yield database
    database.engine.dispose()


def test_repository_projects_three_columns_once_and_retains_legacy_pairs(db):
    with db.get_session() as session:
        session.add_all([
            Client(chat_id=101, name="Synthetic", reminder_hours=24, second_reminder_hours=1),
            Client(chat_id=102, name="Synthetic", reminder_hours=None, second_reminder_hours=1),
            Client(chat_id=103, name="Synthetic", reminder_hours=1, second_reminder_hours=1),
            Client(chat_id=104, name="Synthetic", reminder_hours=72),
            Client(chat_id=105, name="Synthetic", reminder_hours=0, second_reminder_hours=-1),
            Client(chat_id=106, name="Synthetic", reminder_hours=None),
            Client(chat_id=107, name="Synthetic", reminder_hours=None, second_reminder_hours=1),
            Client(chat_id=108, name="Synthetic", reminder_hours=24, second_reminder_hours=1),
            BlockedUser(chat_id=107, blocked_by=1001),
            PendingReschedule(chat_id=108, payload="{}"),
        ])
        session.commit()
    reads = []

    def record(connection, cursor, statement, parameters, context, executemany):
        if cursor.description is not None:
            reads.append(tuple(column[0] for column in cursor.description))

    event.listen(db.engine, "after_cursor_execute", record)
    try:
        with db.get_session() as session:
            pairs = ClientRepository(session).get_users_with_reminders()
            assert not session.identity_map
    finally:
        event.remove(db.engine, "after_cursor_execute", record)
    assert set(pairs) == {(101, 24), (101, 1), (102, 1), (103, 1), (104, 72)}
    assert len(pairs) == 5
    assert len(reads) == 1 and len(reads[0]) == 3


def test_new_client_default_and_explicit_opt_out_are_distinct(db):
    with db.get_session() as session:
        session.add_all([
            Client(chat_id=101, name="New default"),
            Client(chat_id=102, name="Explicitly disabled", reminder_hours=None),
        ])
        session.commit()
    with db.get_session() as session:
        assert session.get(Client, 101).reminder_hours == FIFTEEN_MINUTES_HOURS
        assert session.get(Client, 101).second_reminder_hours is None
        assert session.get(Client, 102).reminder_hours is None
        assert ClientRepository(session).get_users_with_reminders() == [(101, FIFTEEN_MINUTES_HOURS)]


@pytest.fixture
def delivery(db, mocker):
    clock = SimpleNamespace(now=DEFAULT_TIMEZONE.localize(dt.datetime(2030, 1, 2, 12)), parses=0)

    class FrozenDateTime(dt.datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.now.astimezone(tz) if tz else clock.now.replace(tzinfo=None)

        @classmethod
        def fromisoformat(cls, value):
            clock.parses += 1
            return super().fromisoformat(value)

    mocker.patch.object(scheduler_reminders, "datetime", SimpleNamespace(datetime=FrozenDateTime))
    batch = mocker.patch.object(scheduler_reminders.gc_services, "get_user_appointments_batch", new_callable=AsyncMock)
    bot = SimpleNamespace(send_message=AsyncMock())
    return SimpleNamespace(db=db, clock=clock, batch=batch, bot=bot,
                           context=SimpleNamespace(bot=bot), scheduler=ReminderScheduler(db))


def _configure(delivery, primary, secondary, *, client_id=101, hours_until=24):
    with delivery.db.get_session() as session:
        session.add(Client(chat_id=client_id, name="Synthetic", reminder_hours=primary,
                           second_reminder_hours=secondary))
        session.commit()
    meeting = {
        "id": f"event-{client_id}",
        "start": {"dateTime": (delivery.clock.now + dt.timedelta(hours=hours_until)).isoformat()},
    }
    delivery.batch.return_value = {client_id: [meeting]}
    return meeting


def _keys(db):
    with db.get_session() as session:
        return set(session.query(SentReminder.event_id, SentReminder.chat_id, SentReminder.reminder_hours).all())


_SESSION_URL = "https://www.remotemdr.com/ru/session/" + "a" * 24
_OTHER_SESSION_URL = "https://www.remotemdr.com/ru/session/" + "b" * 24


def _save_link(db, url, *, client_id=101):
    with db.get_session() as session, session.begin():
        session.merge(ClientSessionLink(chat_id=client_id, url=url, version="a" * 32,
                                        updated_at=1, updated_by=1001))


def _url_buttons(call):
    markup = call.kwargs.get("reply_markup")
    return [button for row in markup.inline_keyboard for button in row if button.url] if markup else []


@pytest.mark.asyncio
@pytest.mark.parametrize("has_reference", [True, False])
@pytest.mark.parametrize("url", [_SESSION_URL, "https://us02web.zoom.us/j/12345678901?pwd=Synthetic.Test_1"])
async def test_saved_link_accompanies_both_reminders_once(delivery, has_reference, url):
    meeting = _configure(delivery, 0.25, 24)
    if has_reference:
        meeting["end"] = {"dateTime": (delivery.clock.now + dt.timedelta(hours=25)).isoformat()}
    _save_link(delivery.db, url)
    initial = delivery.clock.now
    for minutes in (0, 0, 24 * 60 - 15, 24 * 60 - 15):
        delivery.clock.now = initial + dt.timedelta(minutes=minutes)
        await delivery.scheduler.check_and_send_reminders(delivery.context)

    assert delivery.bot.send_message.await_count == 2
    for call in delivery.bot.send_message.await_args_list:
        buttons = _url_buttons(call)
        assert [(button.text, button.url) for button in buttons] == [("🎥 Подключиться к встрече", url)]
        assert call.kwargs["chat_id"] == 101
        assert call.kwargs["protect_content"] is True
        assert call.kwargs["disable_web_page_preview"] is True
        assert call.kwargs["parse_mode"] is None
        assert url not in call.kwargs["text"]
        callbacks = [button.callback_data for row in call.kwargs["reply_markup"].inline_keyboard
                     for button in row if button.callback_data]
        assert "session_link:open" not in callbacks  # No duplicate video action.
        assert len(callbacks) == (3 if has_reference else 0)
    assert _keys(delivery.db) == {("event-101", 101, 0.25), ("event-101", 101, 24)}


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["absent", "removed", "invalid", "other_client"])
async def test_missing_or_invalid_saved_link_does_not_suppress_reminder(delivery, state, caplog):
    _configure(delivery, 0.25, None, hours_until=0.2)
    if state != "absent":
        _save_link(delivery.db, None if state == "removed" else
                   "https://untrusted.invalid/private-invitation" if state == "invalid" else _OTHER_SESSION_URL,
                   client_id=202 if state == "other_client" else 101)
    await delivery.scheduler.check_and_send_reminders(delivery.context)

    delivery.bot.send_message.assert_awaited_once()
    assert _url_buttons(delivery.bot.send_message.await_args) == []
    assert _keys(delivery.db) == {("event-101", 101, 0.25)}
    assert "private-invitation" not in caplog.text
    assert _OTHER_SESSION_URL not in str(delivery.bot.send_message.await_args)


@pytest.mark.asyncio
@pytest.mark.parametrize("new_url", [_OTHER_SESSION_URL, None])
async def test_reminder_reads_link_after_calendar_wait(delivery, new_url):
    meeting = _configure(delivery, 0.25, None, hours_until=0.2)
    _save_link(delivery.db, _SESSION_URL)

    async def changed_link(*args, **kwargs):
        _save_link(delivery.db, new_url)
        return {101: [meeting]}

    delivery.batch.side_effect = changed_link
    await delivery.scheduler.check_and_send_reminders(delivery.context)

    delivery.bot.send_message.assert_awaited_once()
    assert [button.url for button in _url_buttons(delivery.bot.send_message.await_args)] == ([new_url] if new_url else [])
    assert _SESSION_URL not in str(delivery.bot.send_message.await_args)


@pytest.mark.asyncio
async def test_reminder_retry_uses_new_link_and_redacts_delivery_error(delivery, caplog):
    _configure(delivery, 0.25, None, hours_until=0.2)
    _save_link(delivery.db, _SESSION_URL)
    delivery.bot.send_message.side_effect = [TelegramError(_SESSION_URL), None]
    await delivery.scheduler.check_and_send_reminders(delivery.context)
    assert _keys(delivery.db) == set()
    _save_link(delivery.db, _OTHER_SESSION_URL)
    await delivery.scheduler.check_and_send_reminders(delivery.context)
    await delivery.scheduler.check_and_send_reminders(delivery.context)

    assert delivery.bot.send_message.await_count == 2
    assert [button.url for button in _url_buttons(delivery.bot.send_message.await_args)] == [_OTHER_SESSION_URL]
    assert _keys(delivery.db) == {("event-101", 101, 0.25)}
    assert _SESSION_URL not in caplog.text and _OTHER_SESSION_URL not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("same_client", [True, False])
async def test_links_are_recipient_scoped_and_refreshed_between_messages(delivery, same_client):
    first = _configure(delivery, 0.25, None, hours_until=0.2)
    target_id = 101 if same_client else 202
    second = ({**first, "id": "event-second"} if same_client else
              _configure(delivery, 0.25, None, client_id=target_id, hours_until=0.2))
    delivery.batch.return_value = {101: [first, second]} if same_client else {101: [first], 202: [second]}
    _save_link(delivery.db, _SESSION_URL)
    if not same_client:
        _save_link(delivery.db, "https://www.remotemdr.com/ru/session/" + "c" * 24, client_id=target_id)

    async def changed_link_during_send(**kwargs):
        _save_link(delivery.db, _OTHER_SESSION_URL, client_id=target_id)

    delivery.bot.send_message.side_effect = changed_link_during_send
    await delivery.scheduler.check_and_send_reminders(delivery.context)

    calls = delivery.bot.send_message.await_args_list
    assert [call.kwargs["chat_id"] for call in calls] == [101, target_id]
    assert [[button.url for button in _url_buttons(call)] for call in calls] == [[_SESSION_URL], [_OTHER_SESSION_URL]]


@pytest.mark.asyncio
@pytest.mark.parametrize("client_id", [-101, 0])
async def test_session_reminders_never_send_to_non_private_recipient(delivery, client_id):
    _configure(delivery, 0.25, None, client_id=client_id, hours_until=0.2)
    _save_link(delivery.db, _SESSION_URL, client_id=client_id)
    await delivery.scheduler.check_and_send_reminders(delivery.context)
    delivery.bot.send_message.assert_not_awaited()
    assert _keys(delivery.db) == set()


@pytest.mark.asyncio
async def test_two_intervals_still_use_one_batch_and_one_parse_per_appointment(delivery):
    first = _configure(delivery, 24, 1, hours_until=2)
    second = _configure(delivery, 24, 1, client_id=202, hours_until=0.5)
    delivery.batch.return_value = {101: [first], 202: [second]}
    await delivery.scheduler.check_and_send_reminders(delivery.context)
    delivery.batch.assert_awaited_once_with((101, 202), days_ahead=2)
    assert delivery.clock.parses == 2
    assert delivery.bot.send_message.await_count == 2
    assert _keys(delivery.db) == {("event-101", 101, 24), ("event-202", 202, 1)}


@pytest.mark.asyncio
@pytest.mark.parametrize("malformed", [
    {"id": "bad", "start": {"dateTime": "private-invalid-date"}},
    {"id": "bad", "start": {"dateTime": "9999-12-31T23:59:59-14:00"}},
    {"id": "bad", "start": {"dateTime": "0001-01-01T00:00:00+14:00"}},
    {"id": "bad", "start": None},
    {"id": "bad", "start": {"date": "2030-01-02", "dateTime": "2030-01-02T12:10:00+03:00"}},
    {"id": ["bad"], "start": {"dateTime": "2030-01-02T12:10:00+03:00"}},
    None,
])
async def test_bad_calendar_event_does_not_hide_later_reminders(delivery, malformed, caplog):
    first = _configure(delivery, 0.25, None, hours_until=0.2)
    other = _configure(delivery, 0.25, None, client_id=202, hours_until=0.2)
    delivery.batch.return_value = {101: [malformed, first], 202: [other]}
    await delivery.scheduler.check_and_send_reminders(delivery.context)
    assert [call.kwargs["chat_id"] for call in delivery.bot.send_message.await_args_list] == [101, 202]
    assert _keys(delivery.db) == {("event-101", 101, 0.25), ("event-202", 202, 0.25)}
    assert "private-invalid-date" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["calendar", "telegram", "unexpected"])
async def test_reminder_errors_do_not_log_private_exception_bodies(delivery, caplog, failure):
    _configure(delivery, 24, None, hours_until=2)
    private = "synthetic-private-token-and-session-link"
    if failure == "calendar":
        delivery.batch.side_effect = scheduler_reminders.gc_services.CalendarServiceError(private)
    else:
        delivery.bot.send_message.side_effect = (
            TelegramError(private) if failure == "telegram" else RuntimeError(private)
        )
    await delivery.scheduler.check_and_send_reminders(delivery.context)
    assert private not in caplog.text
    assert _keys(delivery.db) == set()


@pytest.mark.asyncio
async def test_two_thresholds_sent_independently_once_with_unique_calendar_ids(delivery):
    meeting = _configure(delivery, 24, 1)
    # Duplicate Calendar observations must not cause duplicate messages either.
    delivery.batch.return_value[101].append(meeting.copy())
    start = delivery.clock.now
    for elapsed in (0, 0, 1, 23, 23, 24):
        delivery.clock.now = start + dt.timedelta(hours=elapsed)
        await delivery.scheduler.check_and_send_reminders(delivery.context)
    assert delivery.bot.send_message.await_count == 2
    assert _keys(delivery.db) == {("event-101", 101, 24), ("event-101", 101, 1)}
    assert delivery.batch.await_count == 6
    for call in delivery.batch.await_args_list:
        assert call.args == ((101,),)
        assert call.kwargs == {"days_ahead": 2}


@pytest.mark.asyncio
@pytest.mark.parametrize("hours_until,expected", [
    (24.0001, None), (24, 24), (1.0001, 24), (1, 1), (0.5, 1), (0, None), (-1, None),
])
async def test_late_scan_uses_nearest_due_threshold_never_both(delivery, hours_until, expected):
    _configure(delivery, 24, 1, hours_until=hours_until)
    await delivery.scheduler.check_and_send_reminders(delivery.context)
    await delivery.scheduler.check_and_send_reminders(delivery.context)
    assert delivery.bot.send_message.await_count == int(expected is not None)
    assert _keys(delivery.db) == ({("event-101", 101, expected)} if expected is not None else set())


@pytest.mark.asyncio
@pytest.mark.parametrize("minutes_until", [16, 15, 14, 1, 0, -1])
@pytest.mark.parametrize("primary,secondary", [(0.25, None), (None, 0.25)])
async def test_quarter_hour_window_is_minutes_not_hours(delivery, minutes_until, primary, secondary):
    _configure(delivery, primary, secondary, hours_until=minutes_until / 60)
    await delivery.scheduler.check_and_send_reminders(delivery.context)
    await delivery.scheduler.check_and_send_reminders(delivery.context)
    due = 0 < minutes_until <= 15
    assert delivery.bot.send_message.await_count == int(due)
    assert _keys(delivery.db) == ({("event-101", 101, 0.25)} if due else set())
    assert type(delivery.batch.await_args.kwargs["days_ahead"]) is int


@pytest.mark.asyncio
async def test_hourly_secondary_and_quarter_hour_primary_have_independent_receipts(delivery):
    _configure(delivery, 0.25, 1, hours_until=1)
    initial = delivery.clock.now
    for minute in (0, 0, 44, 45, 45, 59, 60):
        delivery.clock.now = initial + dt.timedelta(minutes=minute)
        await delivery.scheduler.check_and_send_reminders(delivery.context)
    assert delivery.bot.send_message.await_count == 2
    assert _keys(delivery.db) == {("event-101", 101, 1), ("event-101", 101, 0.25)}


@pytest.mark.asyncio
async def test_late_scan_only_sends_quarter_hour_not_missed_earlier_reminder(delivery):
    _configure(delivery, 0.25, 24, hours_until=0.2)
    await delivery.scheduler.check_and_send_reminders(delivery.context)
    delivery.bot.send_message.assert_awaited_once()
    assert _keys(delivery.db) == {("event-101", 101, 0.25)}


@pytest.mark.asyncio
@pytest.mark.parametrize("primary,secondary,hours_until,expected,days_ahead", [
    (None, 1, 0.5, 1, 1), (1, 1, 0.5, 1, 1), (72, None, 60, 72, 4),
])
async def test_secondary_only_duplicate_and_legacy_single_reminders(delivery, primary, secondary,
                                                                  hours_until, expected, days_ahead):
    _configure(delivery, primary, secondary, hours_until=hours_until)
    await delivery.scheduler.check_and_send_reminders(delivery.context)
    await delivery.scheduler.check_and_send_reminders(delivery.context)
    delivery.bot.send_message.assert_awaited_once()
    assert _keys(delivery.db) == {("event-101", 101, expected)}
    assert delivery.batch.await_args.kwargs == {"days_ahead": days_ahead}


@pytest.mark.asyncio
async def test_prior_primary_receipt_does_not_suppress_secondary(delivery):
    _configure(delivery, 24, 1, hours_until=0.5)
    with delivery.db.get_session() as session:
        SentReminderRepository(session).mark_sent("event-101", 101, 24)
    await delivery.scheduler.check_and_send_reminders(delivery.context)
    delivery.bot.send_message.assert_awaited_once()
    assert _keys(delivery.db) == {("event-101", 101, 24), ("event-101", 101, 1)}


@pytest.mark.asyncio
async def test_disabled_both_skip_calendar_and_delivery(delivery):
    _configure(delivery, None, None)
    await delivery.scheduler.check_and_send_reminders(delivery.context)
    delivery.batch.assert_not_awaited()
    delivery.bot.send_message.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("primary,secondary,hours_until,new_primary,new_secondary", [
    (1, None, 0.5, None, None),
    (24, 1, 0.5, None, None),
    (24, 1, 0.5, 24, None),
    (24, 1, 2, 48, 1),
    (24, None, 0.5, 24, 1),
    (0.25, 24, 0.2, None, 24),
    (0.25, None, 0.2, None, None),
])
async def test_calendar_wait_cannot_deliver_a_stale_reminder_window(
        delivery, primary, secondary, hours_until, new_primary, new_secondary,
):
    meeting = _configure(delivery, primary, secondary, hours_until=hours_until)

    async def load_after_settings_change(*args, **kwargs):
        with delivery.db.get_session() as session:
            session.query(Client).filter_by(chat_id=101).update({
                "reminder_hours": new_primary, "second_reminder_hours": new_secondary,
            })
            session.commit()
        return {101: [meeting]}

    delivery.batch.side_effect = load_after_settings_change
    await delivery.scheduler.check_and_send_reminders(delivery.context)

    delivery.bot.send_message.assert_not_awaited()
    assert _keys(delivery.db) == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("change,expected_sent", [
    ("block", False), ("pending", False), ("delete", False), ("archive", True),
])
async def test_calendar_wait_rechecks_delivery_access_but_ignores_archive(delivery, change, expected_sent):
    meeting = _configure(delivery, 24, 1, hours_until=0.5)
    _save_link(delivery.db, _SESSION_URL)

    async def load_after_access_change(*args, **kwargs):
        with delivery.db.get_session() as session:
            if change == "block":
                session.add(BlockedUser(chat_id=101, blocked_by=1001))
            elif change == "pending":
                session.add(PendingReschedule(chat_id=101, payload="{}"))
            elif change == "delete":
                session.query(Client).filter_by(chat_id=101).delete()
            else:
                session.add(ClientArchive(chat_id=101, archived=1, version="a" * 32,
                                          updated_at=1, updated_by=1001))
            session.commit()
        return {101: [meeting]}

    delivery.batch.side_effect = load_after_access_change
    await delivery.scheduler.check_and_send_reminders(delivery.context)

    assert delivery.bot.send_message.await_count == int(expected_sent)
    assert _keys(delivery.db) == ({("event-101", 101, 1)} if expected_sent else set())
    if expected_sent:
        assert [button.url for button in _url_buttons(delivery.bot.send_message.await_args)] == [_SESSION_URL]


@pytest.mark.asyncio
@pytest.mark.parametrize("same_client", [True, False])
async def test_delivery_wait_rechecks_settings_before_each_later_message(delivery, same_client):
    first = _configure(delivery, 24, 1, hours_until=0.5)
    if same_client:
        target_id = 101
        second = {**first, "id": "event-second"}
        delivery.batch.return_value = {101: [first, second]}
    else:
        target_id = 202
        second = _configure(delivery, 24, 1, client_id=target_id, hours_until=0.5)
        delivery.batch.return_value = {101: [first], target_id: [second]}

    async def send_while_settings_change(*args, **kwargs):
        with delivery.db.get_session() as session:
            session.query(Client).filter_by(chat_id=target_id).update({"second_reminder_hours": None})
            session.commit()

    delivery.bot.send_message.side_effect = send_while_settings_change
    await delivery.scheduler.check_and_send_reminders(delivery.context)

    delivery.bot.send_message.assert_awaited_once()
    assert _keys(delivery.db) == {("event-101", 101, 1)}


@pytest.mark.asyncio
@pytest.mark.parametrize("hours_until,elapsed_hours,expected", [(1.5, 0.5, 1), (0.5, 0.5, None)])
async def test_delivery_wait_rechecks_time_before_each_later_message(
        delivery, hours_until, elapsed_hours, expected,
):
    first = _configure(delivery, 24, 1, hours_until=0.5)
    second = {
        "id": "event-second",
        "start": {"dateTime": (delivery.clock.now + dt.timedelta(hours=hours_until)).isoformat()},
    }
    delivery.batch.return_value = {101: [first, second]}

    async def send_while_time_passes(*args, **kwargs):
        delivery.clock.now += dt.timedelta(hours=elapsed_hours)

    delivery.bot.send_message.side_effect = send_while_time_passes
    await delivery.scheduler.check_and_send_reminders(delivery.context)

    assert delivery.bot.send_message.await_count == 1 + int(expected is not None)
    expected_keys = {("event-101", 101, 1)}
    if expected is not None:
        expected_keys.add(("event-second", 101, expected))
    assert _keys(delivery.db) == expected_keys


@pytest.mark.asyncio
@pytest.mark.parametrize("error,retried", [(TelegramError("temporary"), True), (Forbidden("blocked"), False)])
async def test_secondary_delivery_failure_retains_existing_retry_semantics(delivery, error, retried):
    _configure(delivery, 24, 1, hours_until=0.5)
    delivery.bot.send_message.side_effect = [error, None]
    await delivery.scheduler.check_and_send_reminders(delivery.context)
    assert _keys(delivery.db) == (set() if retried else {("event-101", 101, 1)})
    await delivery.scheduler.check_and_send_reminders(delivery.context)
    assert delivery.bot.send_message.await_count == (2 if retried else 1)
    assert _keys(delivery.db) == {("event-101", 101, 1)}
