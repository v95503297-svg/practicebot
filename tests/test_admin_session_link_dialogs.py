"""Offline admin routes: permanent links never write Calendar or save before confirmation."""

from contextlib import asynccontextmanager
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.exc import SQLAlchemyError
from telegram.error import BadRequest

from appointment_bot.database_models import BlockedUser, Client, ClientBookingState
from appointment_bot.handlers import admin_session_link_handlers as links, admin_panel_handlers as panel, constants as c
from appointment_bot.handlers.states import State
from appointment_bot.repositories import ClientRepository
from appointment_bot.session_links import ClientSessionLinkService, SessionLinkRejected
from test_admin_client_search import ADMIN, OTHER_ADMIN, button, callbacks, latest_output, search, search_ui, visible_ids  # noqa: F401
from test_subscription_pause_dialogs import pause_ui  # noqa: F401


CLIENT_ID = 3006
URL = "https://session.example.invalid/client/synthetic-secret-one"
OTHER_URL = "https://session.example.invalid/client/synthetic-secret-two"
FIRST_TOKEN = "b" * 32


@pytest.fixture
def link_ui(search_ui):
    stored = {"url": None, "version": None}

    def view(admin_id, client_id):
        assert admin_id in {ADMIN, OTHER_ADMIN}
        with search_ui.db.get_session() as session:
            client = session.get(Client, client_id)
            if client is None:
                raise SessionLinkRejected("Client no longer exists")
            profile = {field: getattr(client, field) for field in ("chat_id", "name", "telegram_contact", "reminder_hours")}
        return {"chat_id": client_id, "name": profile["name"], "client": profile, **stored}

    def preview(admin_id, client_id, url):
        if url not in {URL, OTHER_URL}:
            raise SessionLinkRejected("PRIVATE_INVALID_INPUT_MUST_NOT_RENDER")
        return {**view(admin_id, client_id), "url": url, "opaque_service_field": {"preserve": True}}

    async def save(admin_id, item):
        stored.update(url=item["url"], version="new-version")
        return view(admin_id, item["chat_id"])

    async def remove(admin_id, item):
        stored.update(url=None, version="removed-version")
        return True

    service = SimpleNamespace(view_admin=Mock(side_effect=view), preview=Mock(side_effect=preview),
        preview_remove=Mock(side_effect=view), save=AsyncMock(side_effect=save),
        remove=AsyncMock(side_effect=remove), resolve_first_booking=Mock(return_value=CLIENT_ID))

    @asynccontextmanager
    async def application():
        async with search_ui.application() as app:
            app.app.bot_data["session_link_service"] = service
            app.service = service
            yield app

    return SimpleNamespace(application=application, service=service, stored=stored,
                           db=search_ui.db, calendar=search_ui.calendar)


async def open_link(app):
    await search(app, "Алексей")
    await app.send(data=button(app, "admin_clients:search_page:", page=1))
    entry = next(value for value in callbacks(app)
                 if value.startswith("admin_card:open:") and value.endswith(f":{CLIENT_ID}"))
    await app.send(data=entry)
    await app.send(data=button(app, "admin_card:link:"))
    assert app.state() is State.ADMIN_SESSION_LINK


@pytest.mark.asyncio
@pytest.mark.parametrize("url", [None, URL])
async def test_normal_link_view_has_only_link_actions_and_back_not_refresh(link_ui, url):
    link_ui.stored.update(url=url)
    async with link_ui.application() as app:
        await open_link(app)
        assert not any(value.startswith("admin_link:view:") for value in callbacks(app))
        assert [value.split(":")[1] for value in callbacks(app)] == (
            ["set", "remove", "card"] if url else ["set", "card"]
        )
        assert "Мой профиль" in latest_output(app)["text"]


@pytest.mark.asyncio
async def test_link_read_error_retains_load_retry_and_reloads_fresh_value_without_writes(link_ui):
    read = link_ui.service.view_admin.side_effect
    link_ui.service.view_admin.side_effect = SQLAlchemyError("PRIVATE_READ_FAILURE")
    async with link_ui.application() as app:
        await open_link(app)
        output = latest_output(app)
        assert output["reply_markup"]["inline_keyboard"][0][0]["text"] == "🔄 Повторить загрузку"
        assert "PRIVATE_READ_FAILURE" not in output["text"]
        link_ui.stored.update(url=OTHER_URL)
        link_ui.service.view_admin.side_effect = read
        await app.send(data=button(app, "admin_link:view:"))
        assert OTHER_URL in latest_output(app)["text"]
        assert not any(value.startswith("admin_link:view:") for value in callbacks(app))
        app.service.save.assert_not_awaited()
        app.service.remove.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("synthetic_url", [
    "https://www.remotemdr.com/ru/session/" + "3" * 24,
    "https://us02web.zoom.us/j/12345678901?pwd=Synthetic.Test_1&omn=98765432109",
])
async def test_persisted_first_booking_token_opens_direct_input_and_saves_real_link(link_ui, synthetic_url):
    real_service = ClientSessionLinkService(link_ui.db)
    with link_ui.db.get_session() as session:
        session.add(ClientBookingState(chat_id=CLIENT_ID, first_operation="a" * 64,
                                       setup_token=FIRST_TOKEN, created_at=1))
        session.commit()
    async with link_ui.application() as app:
        app.app.bot_data["session_link_service"] = real_service
        await app.send(data="admin_link:first:" + FIRST_TOKEN)
        assert "remotEMDR или Zoom" in latest_output(app)["text"]
        assert app.app.user_data[ADMIN][c.UD_ADMIN_SESSION_LINK]["stage"] == "input"
        assert real_service.get_for_client(CLIENT_ID) is None
        await app.send(synthetic_url)
        assert real_service.get_for_client(CLIENT_ID) is None
        await app.send(data=button(app, "admin_link:confirm_save:"))
        assert real_service.get_for_client(CLIENT_ID) == synthetic_url
        assert not link_ui.calendar.writes


@pytest.mark.asyncio
async def test_duplicate_link_rejection_is_explained_without_private_error_body(link_ui):
    async with link_ui.application() as app:
        await open_link(app)
        await app.send(data=button(app, "admin_link:set:"))
        app.service.preview.side_effect = SessionLinkRejected(URL, code="already_assigned")
        await app.send(OTHER_URL)
        assert "уже закреплена за другим клиентом" in latest_output(app)["text"]
        assert URL not in latest_output(app)["text"]
        app.service.save.assert_not_awaited()


async def save_preview(app, url=URL):
    await open_link(app)
    await app.send(data=button(app, "admin_link:set:"))
    await app.send(url)
    return button(app, "admin_link:confirm_save:")


@pytest.mark.asyncio
async def test_add_link_requires_explicit_confirmation_preserves_opaque_preview_and_never_writes_calendar(link_ui):
    async with link_ui.application() as app:
        confirm = await save_preview(app)
        expected = deepcopy(app.app.user_data[ADMIN][c.UD_ADMIN_SESSION_LINK]["preview"])
        assert expected["opaque_service_field"] == {"preserve": True}
        app.service.save.assert_not_awaited()
        assert link_ui.stored["url"] is None
        assert not link_ui.calendar.writes
        assert "Алексей Волков" in latest_output(app)["text"]
        assert URL in latest_output(app)["text"]
        assert not any(URL in value for value in callbacks(app))
        await app.send(data=confirm)
        app.service.save.assert_awaited_once_with(ADMIN, expected)
        assert link_ui.stored["url"] == URL
        assert "Ссылка сохранена" in latest_output(app)["text"]
        await app.send(data=confirm)
        app.service.save.assert_awaited_once()
        assert not link_ui.calendar.writes


@pytest.mark.asyncio
async def test_replace_and_delete_are_separate_confirmed_actions(link_ui):
    link_ui.stored.update(url=URL, version="old-version")
    async with link_ui.application() as app:
        confirm = await save_preview(app, OTHER_URL)
        assert link_ui.stored["url"] == URL
        await app.send(data=confirm)
        assert link_ui.stored["url"] == OTHER_URL
        await app.send(data=button(app, "admin_link:remove:"))
        assert "Удаление не отзывает доступ" in latest_output(app)["text"]
        app.service.remove.assert_not_awaited()
        confirm = button(app, "admin_link:confirm_remove:")
        await app.send(data=confirm)
        app.service.remove.assert_awaited_once()
        assert link_ui.stored["url"] is None
        assert "Ссылка пока не назначена" in latest_output(app)["text"]
        await app.send(data=confirm)
        app.service.remove.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["view", "set", "card"])
async def test_back_or_new_input_invalidates_old_save_confirmation(link_ui, action):
    async with link_ui.application() as app:
        confirm = await save_preview(app)
        if action == "card":
            await app.send(data=button(app, "admin_link:view:"))
        await app.send(data=button(app, f"admin_link:{action}:"))
        await app.send(data=confirm)
        app.service.save.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["expired", "menu", "restart", "other-admin", "non-admin", "wrong-chat", "group", "nonhex", "unicode"])
async def test_stale_or_unauthorized_save_does_not_reach_backend(link_ui, kind):
    async with link_ui.application() as app:
        confirm = await save_preview(app)
        kwargs = {}
        if kind == "expired":
            app.app.user_data[ADMIN][c.UD_ADMIN_SESSION_LINK]["expires"] = 0
        elif kind == "menu":
            await app.send(panel.MAIN)
            assert c.UD_ADMIN_SESSION_LINK not in app.app.user_data[ADMIN]
        elif kind == "restart":
            app.app.user_data[ADMIN].clear()
        elif kind in {"other-admin", "non-admin"}:
            kwargs["user_id"] = OTHER_ADMIN if kind == "other-admin" else 99999
        elif kind == "wrong-chat":
            kwargs["chat_id"] = 88888
        elif kind == "group":
            kwargs.update(chat_type="group", chat_id=-88888)
        else:
            confirm = "admin_link:confirm_save:" + ("я" if kind == "unicode" else "z") * 16
        app.service.view_admin.reset_mock()
        await app.send(data=confirm, **kwargs)
        app.service.save.assert_not_awaited()
        app.service.view_admin.assert_not_called()


@pytest.mark.asyncio
async def test_url_input_menu_escape_expiry_and_edited_message_do_not_create_preview(link_ui):
    async with link_ui.application() as app:
        await open_link(app)
        await app.send(data=button(app, "admin_link:set:"))
        original = deepcopy(app.app.user_data[ADMIN][c.UD_ADMIN_SESSION_LINK])
        context = SimpleNamespace(user_data=app.app.user_data[ADMIN])
        assert await links.receive_link_text(SimpleNamespace(message=None), context) is None
        assert app.app.user_data[ADMIN][c.UD_ADMIN_SESSION_LINK] == original
        app.app.user_data[ADMIN][c.UD_ADMIN_SESSION_LINK]["expires"] = 0
        await app.send(URL)
        app.service.preview.assert_not_called()
        await app.send(panel.MAIN)
        assert app.state() is State.CHOOSING
        assert c.UD_ADMIN_SESSION_LINK not in app.app.user_data[ADMIN]
        app.service.save.assert_not_awaited()


@pytest.mark.asyncio
async def test_invalid_url_is_not_echoed_and_a_corrected_value_can_be_confirmed(link_ui):
    async with link_ui.application() as app:
        await open_link(app)
        await app.send(data=button(app, "admin_link:set:"))
        await app.send("https://untrusted.example.invalid/PRIVATE_SECRET")
        assert "PRIVATE" not in latest_output(app)["text"]
        assert "HTTPS" in latest_output(app)["text"]
        assert app.app.user_data[ADMIN][c.UD_ADMIN_SESSION_LINK]["stage"] == "input"
        await app.send(URL)
        assert button(app, "admin_link:confirm_save:")
        app.service.save.assert_not_awaited()


@pytest.mark.asyncio
async def test_return_keeps_client_card_and_original_search_page(link_ui):
    async with link_ui.application() as app:
        await open_link(app)
        await app.send(data=button(app, "admin_link:card:"))
        assert app.state() is State.ADMIN_CLIENT_CARD
        assert c.UD_ADMIN_SESSION_LINK not in app.app.user_data[ADMIN]
        await app.send(data=button(app, "admin_card:list:"))
        assert visible_ids(app) == {3006, 3007}
        assert app.app.user_data[ADMIN][c.UD_ADMIN_CLIENT_SEARCH]["query"] == "Алексей"
        assert app.app.user_data[ADMIN][c.UD_ADMIN_CLIENT_SEARCH]["page"] == 1


@pytest.mark.asyncio
async def test_admin_may_manage_blocked_clients_link_without_unblocking_or_booking(link_ui):
    with link_ui.db.get_session() as session:
        session.add(BlockedUser(chat_id=CLIENT_ID, blocked_by=ADMIN))
        session.commit()
    async with link_ui.application() as app:
        confirm = await save_preview(app)
        await app.send(data=confirm)
        app.service.save.assert_awaited_once()
        with link_ui.db.get_session() as session:
            assert session.get(BlockedUser, CLIENT_ID)
        assert not link_ui.calendar.writes


@pytest.mark.asyncio
async def test_first_booking_shortcut_resolves_persisted_token_without_assigning_link(link_ui):
    async with link_ui.application() as app:
        await app.send(data=f"admin_link:first:{FIRST_TOKEN}")
        app.service.resolve_first_booking.assert_called_once_with(ADMIN, FIRST_TOKEN)
        assert app.state() is State.ADMIN_SESSION_LINK
        assert app.app.user_data[ADMIN][c.UD_ADMIN_SESSION_LINK]["client_id"] == CLIENT_ID
        assert app.app.user_data[ADMIN][c.UD_ADMIN_SESSION_LINK]["stage"] == "input"
        assert "Алексей Волков" in latest_output(app)["text"]
        assert "Пришлите клиентскую HTTPS-ссылку" in latest_output(app)["text"]
        assert links._REUSE_WARNING in latest_output(app)["text"]
        assert not any(value.startswith("admin_link:set:") for value in callbacks(app))
        app.service.preview.assert_not_called()
        app.service.save.assert_not_awaited()
        app.service.remove.assert_not_awaited()
        await app.send(URL)
        assert links._REUSE_WARNING in latest_output(app)["text"]
        app.service.save.assert_not_awaited()
        await app.send(data=button(app, "admin_link:confirm_save:"))
        app.service.save.assert_awaited_once()


@pytest.mark.asyncio
async def test_first_booking_shortcut_with_existing_link_opens_management_not_replacement(link_ui):
    link_ui.stored.update(url=URL, version="existing-version")
    async with link_ui.application() as app:
        await app.send(data=f"admin_link:first:{FIRST_TOKEN}")
        assert app.app.user_data[ADMIN][c.UD_ADMIN_SESSION_LINK]["stage"] == "view"
        assert URL in latest_output(app)["text"]
        assert "Текущая ссылка" in latest_output(app)["text"]
        assert links._REUSE_WARNING in latest_output(app)["text"]
        app.service.preview.assert_not_called()
        app.service.save.assert_not_awaited()
        await app.send(data=button(app, "admin_link:set:"))
        assert app.app.user_data[ADMIN][c.UD_ADMIN_SESSION_LINK]["stage"] == "input"
        assert links._REUSE_WARNING in latest_output(app)["text"]
        assert link_ui.stored["url"] == URL


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["bad-token", "other-user", "group", "deleted-client"])
async def test_invalid_first_booking_shortcuts_never_expose_link(link_ui, kind):
    link_ui.stored.update(url=URL, version="old")
    async with link_ui.application() as app:
        token, kwargs = FIRST_TOKEN, {}
        if kind == "bad-token":
            token = "я" * 32
        elif kind == "other-user":
            kwargs["user_id"] = 99999
        elif kind == "group":
            kwargs.update(chat_type="group", chat_id=-88888)
        else:
            app.service.resolve_first_booking.side_effect = SessionLinkRejected("PRIVATE_RESOLUTION_FAILURE")
        await app.send(data=f"admin_link:first:{token}", **kwargs)
        assert URL not in str(app.request.calls)
        assert "PRIVATE_RESOLUTION_FAILURE" not in str(app.request.calls)
        app.service.view_admin.assert_not_called()
        app.service.save.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [SessionLinkRejected("PRIVATE_REPLACED_URL"), SQLAlchemyError("PRIVATE_BOUND_URL")])
async def test_failed_save_redacts_errors_and_does_not_offer_write_retry(link_ui, error, caplog):
    async with link_ui.application() as app:
        confirm = await save_preview(app)
        app.service.save.side_effect = error
        app.request.calls.clear()
        await app.send(data=confirm)
        assert "PRIVATE" not in str(app.request.calls) + caplog.text
        assert not any("confirm_save" in value for value in callbacks(app))
        await app.send(data=confirm)
        app.service.save.assert_awaited_once()


@pytest.mark.asyncio
async def test_url_messages_are_private_protected_plain_and_have_no_preview(link_ui):
    async with link_ui.application() as app:
        await save_preview(app)
        for call in app.request.calls:
            if URL not in call["parameters"].get("text", ""):
                continue
            parameters = call["parameters"]
            assert call["method"] == "sendMessage"  # Fake source notification is not protected.
            assert parameters["chat_id"] == ADMIN
            assert parameters["protect_content"] is True
            assert parameters.get("parse_mode") is None
            assert parameters["link_preview_options"]["is_disabled"] is True


@pytest.mark.asyncio
async def test_telegram_url_error_is_not_logged_or_propagated(link_ui, caplog):
    async with link_ui.application() as app:
        await open_link(app)
        await app.send(data=button(app, "admin_link:set:"))
        request = app.request.do_request

        async def reject_url_message(url, method, request_data=None, **kwargs):
            if request_data and URL in str(request_data.parameters):
                raise BadRequest("PRIVATE_TRANSPORT_URL=" + URL)
            return await request(url, method, request_data=request_data, **kwargs)

        app.request.do_request = reject_url_message
        await app.send(URL)
        assert "PRIVATE_TRANSPORT_URL" not in caplog.text
        assert "token" not in app.app.user_data[ADMIN][c.UD_ADMIN_SESSION_LINK]
        app.service.save.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["renamed", "recreated", "replaced"])
async def test_actual_versioned_service_rejects_confirmation_after_profile_or_link_change(link_ui, change):
    url = "https://www.remotemdr.com/ru/session/" + "a" * 24
    newer = "https://www.remotemdr.com/ru/session/" + "b" * 24
    service = ClientSessionLinkService(link_ui.db)
    async with link_ui.application() as app:
        app.app.bot_data["session_link_service"] = service
        confirm = await save_preview(app, url)
        assert service.get_for_client(CLIENT_ID) is None
        if change == "replaced":
            await service.save(OTHER_ADMIN, service.preview(OTHER_ADMIN, CLIENT_ID, newer))
        else:
            with link_ui.db.get_session() as session:
                profile = session.get(Client, CLIENT_ID)
                if change == "renamed":
                    profile.name = "Changed synthetic name"
                else:
                    fields = {key: getattr(profile, key) for key in ("chat_id", "name", "telegram_contact", "reminder_hours")}
                    assert ClientRepository(session).delete_all_user_data(CLIENT_ID)
                    session.add(Client(**fields))
                session.commit()
        await app.send(data=confirm)
        assert service.get_for_client(CLIENT_ID) == (newer if change == "replaced" else None)
        assert "Не удалось выполнить действие" in latest_output(app)["text"]
        assert not link_ui.calendar.writes
