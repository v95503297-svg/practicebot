"""Private messaging through real offline PTB routes, SQLite and durable delivery."""

from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import SQLAlchemyError
from telegram.error import Forbidden, NetworkError

from appointment_bot import client_messages, texts
from appointment_bot.database_models import BlockedUser, Client, NotificationOutbox
from appointment_bot.handlers import constants as c
from appointment_bot.notifications import NotificationService
from test_admin_client_card_dialogs import card_ui, open_card  # noqa: F401
from test_admin_client_search import ADMIN, OTHER_ADMIN, button, callbacks, latest_output, search_ui  # noqa: F401
from test_subscription_pause_dialogs import pause_ui  # noqa: F401


CLIENT = 3006
BODY = "Тестовое личное сообщение <b>без разметки</b>"


@pytest.fixture
def messaging_ui(card_ui):
    @asynccontextmanager
    async def application():
        async with card_ui.application() as app:
            app.app.bot_data["notifications"] = NotificationService(card_ui.db)
            yield app
    return SimpleNamespace(application=application, db=card_ui.db, calendar=card_ui.calendar)


def rows(ui):
    with ui.db.get_session() as session:
        return [dict(key=row.key, status=row.status, text=row.text, recipient=row.recipient_id)
                for row in session.query(NotificationOutbox).filter_by(kind="admin_message").all()]


def received(app):
    return [call["parameters"] for call in app.request.calls
            if call["method"] == "sendMessage" and call["parameters"]["chat_id"] == CLIENT]


async def compose(app, text=BODY):
    await open_card(app)
    await app.send(data=button(app, "admin_card:message:"))
    await app.send(text)
    return button(app, "admin_card:message_send:")


@pytest.mark.asyncio
async def test_preview_then_single_plain_delivery_to_the_selected_client(messaging_ui):
    ui = messaging_ui
    async with ui.application() as app:
        confirm = await compose(app)
        preview = latest_output(app)
        assert "Алексей Волков" in preview["text"] and "ID: 3006" in preview["text"]
        assert client_messages.format_message(BODY) in preview["text"]
        assert preview["protect_content"] is True and not preview.get("parse_mode")
        assert not rows(ui) and not received(app)
        await app.send(data=confirm)
        assert "Сообщение отправлено" in latest_output(app)["text"]
        assert received(app)[0]["text"] == client_messages.format_message(BODY)
        assert received(app)[0]["protect_content"] is True
        assert not received(app)[0].get("parse_mode")
        assert rows(ui)[0]["status"] == "sent"
        data = app.app.user_data[ADMIN][c.UD_ADMIN_CLIENT_CARD]
        assert "message_raw" not in data and "message_draft_token" not in data
        await app.send(data=confirm)
        assert len(rows(ui)) == len(received(app)) == 1
        assert not ui.calendar.writes
        await app.send(data=button(app, "admin_card:card:"))
        assert "Последнее ваше сообщение" in latest_output(app)["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize("navigation", ["edit", "card", "cancel", "start", "menu"])
async def test_leaving_or_editing_draft_invalidates_old_send(messaging_ui, navigation):
    async with messaging_ui.application() as app:
        old = await compose(app)
        if navigation in ("edit", "card"):
            action = "message_edit" if navigation == "edit" else "card"
            await app.send(data=button(app, f"admin_card:{action}:"))
        else:
            await app.send({"cancel": "/cancel", "start": "/start", "menu": texts.VIEW_SESSIONS_TEXT}[navigation])
        await app.send(data=old)
        assert not rows(messaging_ui) and not received(app)
        if navigation == "edit":
            await app.send("Исправленный текст")
            await app.send(data=button(app, "admin_card:message_send:"))
            assert received(app)[0]["text"].endswith("Исправленный текст")


@pytest.mark.asyncio
@pytest.mark.parametrize("actor", [OTHER_ADMIN, 3007])
async def test_another_person_cannot_confirm_draft(messaging_ui, actor):
    async with messaging_ui.application() as app:
        confirm = await compose(app)
        await app.send(data=confirm, user_id=actor)
        assert not rows(messaging_ui)
        await app.send(data=confirm)
        assert len(received(app)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["deleted", "blocked", "renamed", "expired", "group"])
async def test_changed_profile_expiry_or_group_cannot_send(messaging_ui, change):
    async with messaging_ui.application() as app:
        confirm = await compose(app)
        if change in ("deleted", "blocked", "renamed"):
            with messaging_ui.db.get_session() as session:
                client = session.get(Client, CLIENT)
                if change == "deleted":
                    session.delete(client)
                elif change == "blocked":
                    session.add(BlockedUser(chat_id=CLIENT, blocked_by=ADMIN))
                else:
                    client.name = "Изменённое имя"
                session.commit()
        if change == "expired":
            app.app.user_data[ADMIN][c.UD_ADMIN_CLIENT_CARD]["expires"] = 0
        await app.send(data=confirm, **({"chat_id": -500, "chat_type": "group"} if change == "group" else {}))
        assert not rows(messaging_ui) and not received(app)


@pytest.mark.asyncio
@pytest.mark.parametrize("body", ["   ", "a" * 3001, "😀" * 1501])
async def test_invalid_input_keeps_composer_without_queueing(messaging_ui, body):
    async with messaging_ui.application() as app:
        await open_card(app)
        await app.send(data=button(app, "admin_card:message:"))
        await app.send(body)
        assert app.app.user_data[ADMIN][c.UD_ADMIN_CLIENT_CARD]["phase"] == "message_input"
        assert not rows(messaging_ui)
        await app.send(BODY)
        assert button(app, "admin_card:message_send:")


@pytest.mark.asyncio
@pytest.mark.parametrize("error,expected", [(NetworkError("synthetic"), "в очереди"), (Forbidden("synthetic"), "Не удалось отправить")])
async def test_transport_status_is_honest_and_survives_reopening(messaging_ui, monkeypatch, error, expected):
    ui = messaging_ui
    async with ui.application() as app:
        original = app.request.do_request

        async def transport(url, method, request_data=None, **kwargs):
            if url.endswith("/sendMessage") and request_data.parameters["chat_id"] == CLIENT:
                raise error
            return await original(url, method, request_data=request_data, **kwargs)

        monkeypatch.setattr(app.request, "do_request", transport)
        await app.send(data=await compose(app))
        assert expected in latest_output(app)["text"]
        key = rows(ui)[0]["key"]
    async with ui.application() as app:
        await open_card(app)
        assert expected in latest_output(app)["text"]
        if isinstance(error, NetworkError):
            check = button(app, "admin_card:message_status:")
            with ui.db.get_session() as session:
                session.get(NotificationOutbox, key).due_at = 0
                session.commit()
            await app.app.bot_data["notifications"].deliver(app.app.bot, key=key)
            await app.send(data=check)
            assert "Сообщение отправлено" in latest_output(app)["text"]
            assert len(received(app)) == 1
        assert len(rows(ui)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("committed", [True, False])
async def test_uncertain_enqueue_checks_or_retries_the_same_key(messaging_ui, monkeypatch, committed):
    ui = messaging_ui
    original = client_messages.enqueue

    def interrupted(*args, **kwargs):
        if committed:
            original(*args, **kwargs)
        raise SQLAlchemyError("synthetic DB interruption")

    async with ui.application() as app:
        confirm = await compose(app)
        monkeypatch.setattr(client_messages, "enqueue", interrupted)
        await app.send(data=confirm)
        assert "пока не подтверждена" in latest_output(app)["text"]
        key = app.app.user_data[ADMIN][c.UD_ADMIN_CLIENT_CARD]["message_key"]
        monkeypatch.setattr(client_messages, "enqueue", original)
        await app.send(data=button(app, "admin_card:message_status:"))
        if committed:
            assert "в очереди" in latest_output(app)["text"]
            assert not any("message_retry" in value for value in callbacks(app))
        else:
            await app.send(data=button(app, "admin_card:message_retry:"))
            assert "Сообщение отправлено" in latest_output(app)["text"]
        assert len(rows(ui)) == 1 and rows(ui)[0]["key"] == key


@pytest.mark.asyncio
async def test_id_only_card_opens_telegram_and_still_allows_message(messaging_ui):
    with messaging_ui.db.get_session() as session:
        session.get(Client, CLIENT).telegram_contact = None
        session.commit()
    async with messaging_ui.application() as app:
        await open_card(app)
        links = [item for row in latest_output(app)["reply_markup"]["inline_keyboard"] for item in row if "url" in item]
        assert {"text": "💬 Открыть Telegram", "url": "tg://user?id=3006"} in links
        assert button(app, "admin_card:message:")
