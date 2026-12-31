"""Single-client messages use actual SQLite/outbox and synthetic Telegram only."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import event as sqlalchemy_event
from telegram.error import BadRequest, Forbidden, NetworkError, RetryAfter

from appointment_bot import client_messages as messages
from appointment_bot.config import settings
from appointment_bot.database import Database
from appointment_bot.database_models import BlockedUser, Client, NotificationOutbox
from appointment_bot.notifications import NotificationService
from test_notifications import notification, outbox  # noqa: F401


ADMIN, CLIENT = 1001, 101
TOKEN = "1" * 32
PRIVATE = "PRIVATE_MESSAGE_MUST_NOT_APPEAR_IN_LOGS <b>literal</b>"


def snapshot(db, client_id=CLIENT):
    with db.get_session() as session:
        client = session.get(Client, client_id)
        return {field: getattr(client, field) for field in
                ("chat_id", "name", "telegram_contact", "reminder_hours")}


def queue(outbox, *, token=TOKEN, raw=PRIVATE, **overrides):
    db, _, service = outbox
    args = dict(admin_id=ADMIN, client_id=CLIENT, expected_client=snapshot(db), token=token, raw=raw)
    args.update(overrides)
    return messages.enqueue(db, service, **args)


@pytest.mark.parametrize("contact,expected", [
    (None, "tg://user?id=101"), ("", "tg://user?id=101"),
    ("@synthetic_5", "https://t.me/synthetic_5"),
    ("https://t.me/Synthetic_5", "https://t.me/Synthetic_5"),
    ("@abc", "https://t.me/abc"),
    ("https://t.me/valid_name?start=secret", "tg://user?id=101"),
    ("https://t.me/valid_name/123", "tg://user?id=101"),
    ("https://t.me.evil.invalid/valid_name", "tg://user?id=101"),
    ("https://t.me@evil.invalid/valid_name", "tg://user?id=101"),
    ("javascript:alert(1)", "tg://user?id=101"),
    ("tg://user?id=202", "tg://user?id=101"),
    ("@valid_name\n", "tg://user?id=101"),
    ("@" + "a" * 33, "tg://user?id=101"),
    ("@имя", "tg://user?id=101"), (123, "tg://user?id=101"),
])
def test_profile_url_accepts_only_safe_usernames_or_own_id(contact, expected):
    assert messages.profile_url({"chat_id": CLIENT, "telegram_contact": contact}) == expected


@pytest.mark.parametrize("client_id", [True, False, "101", 0, -1, 2**63, None])
def test_profile_url_rejects_bad_ids(client_id):
    with pytest.raises(messages.ClientMessageRejected):
        messages.profile_url({"chat_id": client_id, "telegram_contact": "@synthetic_5"})


@pytest.mark.parametrize("raw", [None, False, "", " \t\n", "a" * 3001, "😀" * 1501, "\ud800"])
def test_message_rejects_empty_invalid_or_oversize_text(raw):
    with pytest.raises(messages.ClientMessageRejected):
        messages.format_message(raw)


@pytest.mark.parametrize("raw", ["a" * 3000, "😀" * 1500, "\n  <b>plain</b>\nsecond line  \n"])
def test_message_preserves_plain_text_and_bounds_signature(raw, monkeypatch):
    monkeypatch.setattr(settings, "BOT_CONTACT_NAME", "😀" * 10000)
    formatted = messages.format_message(raw)
    assert formatted.endswith(raw.strip())
    assert "Сообщение от терапевта" in formatted
    assert len(formatted.encode("utf-16-le")) // 2 < 4096


@pytest.mark.parametrize("overrides", [
    {"admin_id": 202}, {"admin_id": True}, {"admin_id": "1001"},
    {"client_id": True}, {"client_id": "101"}, {"client_id": -1},
    {"client_id": 2**63}, {"token": "a" * 31}, {"token": "G" * 32},
    {"token": "1" * 32 + "\n"}, {"token": None}, {"expected_client": None},
    {"expected_client": {"chat_id": CLIENT}},
])
def test_bad_authority_recipient_snapshot_or_token_never_enqueues(outbox, overrides):
    db, _, service = outbox
    with pytest.raises(messages.ClientMessageRejected):
        queue(outbox, **overrides)
    assert not any(service.summary().values())


@pytest.mark.parametrize("change", ["deleted", "blocked", "renamed", "contact", "reminders"])
def test_fresh_profile_guard_rejects_changed_client(outbox, change):
    db, _, service = outbox
    expected = snapshot(db)
    with db.get_session() as session:
        client = session.get(Client, CLIENT)
        if change == "deleted":
            session.delete(client)
        elif change == "blocked":
            session.add(BlockedUser(chat_id=CLIENT, blocked_by=ADMIN))
        elif change == "renamed":
            client.name = "Changed name"
        elif change == "contact":
            client.telegram_contact = "@changed_contact"
        else:
            client.reminder_hours = None
        session.commit()
    with pytest.raises(messages.ClientMessageRejected):
        messages.enqueue(db, service, ADMIN, CLIENT, expected, TOKEN, PRIVATE)
    assert not any(service.summary().values())


def test_one_confirmation_deduplicates_and_binds_exact_body(outbox):
    db, _, service = outbox
    key = queue(outbox)
    assert key == f"admin_message:{ADMIN}:{CLIENT}:{TOKEN}"
    assert queue(outbox) == key
    assert service.summary()["pending"] == 1
    with pytest.raises(messages.ClientMessageRejected):
        queue(outbox, raw="Different body")
    row = notification(db, key)
    assert row["text"] == messages.format_message(PRIVATE)
    assert row["subject_id"] == row["recipient_id"] == CLIENT
    assert row["recipient_is_client"] == 1
    assert messages.status(db, ADMIN, CLIENT, key) == {"status": "pending", "error_category": None}


def test_preexisting_mismatched_recipient_is_safe_rejection(outbox):
    db, _, service = outbox
    key = f"admin_message:{ADMIN}:{CLIENT}:{TOKEN}"
    service.enqueue(key, 202, PRIVATE, subject_id=202)
    with pytest.raises(messages.ClientMessageRejected) as error:
        queue(outbox)
    assert PRIVATE not in str(error.value)
    assert notification(db, key)["recipient_id"] == 202
    assert messages.status(db, ADMIN, CLIENT, key) is None


@pytest.mark.asyncio
async def test_delivery_is_plain_private_single_message_and_old_click_cannot_resend(outbox):
    db, _, service = outbox
    key = queue(outbox)
    bot = SimpleNamespace(send_message=AsyncMock())
    assert (await service.deliver(bot, key=key))["sent"] == 1
    assert queue(outbox) == key
    assert not any((await service.deliver(bot, key=key)).values())
    bot.send_message.assert_awaited_once_with(
        chat_id=CLIENT, text=messages.format_message(PRIVATE), parse_mode=None,
        protect_content=True, disable_web_page_preview=True,
    )
    assert messages.status(db, ADMIN, CLIENT, key) == {"status": "sent", "error_category": None}


@pytest.mark.asyncio
@pytest.mark.parametrize("error,expected_status,category", [
    (Forbidden(PRIVATE), "failed", "forbidden"),
    (BadRequest(PRIVATE), "failed", "bad_request"),
    (NetworkError(PRIVATE), "pending", "network"),
    (RetryAfter(45), "pending", "rate_limit"),
])
async def test_delivery_failure_status_does_not_expose_text(outbox, error, expected_status, category, caplog):
    db, _, service = outbox
    key = queue(outbox)
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=error))
    await service.deliver(bot, key=key)
    assert messages.status(db, ADMIN, CLIENT, key) == {"status": expected_status, "error_category": category}
    assert PRIVATE not in caplog.text
    bot.send_message.assert_awaited_once()


@pytest.mark.asyncio
async def test_network_retry_survives_database_reopen_without_recreating_message(outbox):
    db, now, service = outbox
    key = queue(outbox)
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=NetworkError(PRIVATE)))
    await service.deliver(bot, key=key)
    db.engine.dispose()
    reopened = Database(str(db.engine.url))
    try:
        restored = NotificationService(reopened, clock=lambda: now[0])
        assert messages.latest_status(reopened, ADMIN, CLIENT) == {
            "key": key, "status": "pending", "error_category": "network",
        }
        bot.send_message = AsyncMock()
        assert not any((await restored.deliver(bot, key=key)).values())
        now[0] += 30
        assert (await restored.deliver(bot, key=key))["sent"] == 1
        bot.send_message.assert_awaited_once()
    finally:
        reopened.engine.dispose()


@pytest.mark.asyncio
async def test_earlier_pending_notification_keeps_message_queued(outbox):
    db, _, service = outbox
    service.enqueue("booking:older", CLIENT, "Earlier notification", subject_id=CLIENT)
    key = queue(outbox)
    bot = SimpleNamespace(send_message=AsyncMock())
    assert not any((await service.deliver(bot, key=key)).values())
    bot.send_message.assert_not_awaited()
    assert messages.status(db, ADMIN, CLIENT, key)["status"] == "pending"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["deleted", "blocked"])
async def test_client_changed_after_enqueue_suppresses_and_scrubs_message(outbox, change):
    db, _, service = outbox
    key = queue(outbox)
    with db.get_session() as session:
        if change == "deleted":
            session.delete(session.get(Client, CLIENT))
        else:
            session.add(BlockedUser(chat_id=CLIENT, blocked_by=ADMIN))
        session.commit()
    bot = SimpleNamespace(send_message=AsyncMock())
    assert (await service.deliver(bot, key=key))["suppressed"] == 1
    bot.send_message.assert_not_awaited()
    assert notification(db, key)["text"] == ""
    assert messages.status(db, ADMIN, CLIENT, key) == {
        "status": "suppressed", "error_category": "recipient_" + change,
    }


def test_status_and_latest_are_exact_actor_recipient_scope_without_bodies(outbox, monkeypatch):
    db, _, service = outbox
    monkeypatch.setattr(settings, "ADMIN_IDS", [ADMIN, 1002])
    first = queue(outbox)
    latest = queue(outbox, token="2" * 32, raw="Second message")
    other_actor = messages.enqueue(db, service, 1002, CLIENT, snapshot(db), "3" * 32, "Other actor")
    service.enqueue("cancellation:latest", CLIENT, "Other kind", subject_id=CLIENT)
    assert messages.latest_status(db, ADMIN, CLIENT) == {"key": latest, "status": "pending", "error_category": None}
    assert messages.latest_status(db, 1002, CLIENT)["key"] == other_actor
    assert messages.status(db, ADMIN, CLIENT, first)["status"] == "pending"
    assert messages.status(db, ADMIN, CLIENT, f"admin_message:{ADMIN}:{CLIENT}:" + "4" * 32) is None
    assert messages.latest_status(db, ADMIN, 202) is None
    with pytest.raises(messages.ClientMessageRejected):
        messages.status(db, ADMIN, CLIENT, other_actor)
    with pytest.raises(messages.ClientMessageRejected):
        messages.status(db, ADMIN, 202, first)
    with pytest.raises(messages.ClientMessageRejected):
        messages.latest_status(db, 202, CLIENT)


def test_status_queries_never_select_or_log_body(outbox):
    db, _, _ = outbox
    key = queue(outbox)
    queries = []

    def record(_conn, _cursor, statement, _parameters, _context, _executemany):
        queries.append(statement)

    sqlalchemy_event.listen(db.engine, "before_cursor_execute", record)
    try:
        messages.status(db, ADMIN, CLIENT, key)
        messages.latest_status(db, ADMIN, CLIENT)
    finally:
        sqlalchemy_event.remove(db.engine, "before_cursor_execute", record)
    assert len(queries) == 2
    assert all("notification_outbox.text" not in query and PRIVATE not in query for query in queries)


def test_privacy_suppression_preserves_status_not_body(outbox):
    db, _, service = outbox
    key = queue(outbox)
    service.suppress_subject(CLIENT)
    assert notification(db, key)["text"] == ""
    assert messages.latest_status(db, ADMIN, CLIENT) == {
        "key": key, "status": "suppressed", "error_category": "subject_deleted",
    }
    with pytest.raises(messages.ClientMessageRejected):
        queue(outbox)
