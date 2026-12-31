"""Real offline admin navigation: one visible tool menu and safe old buttons."""

from unittest.mock import AsyncMock

import pytest

from appointment_bot import texts
from appointment_bot.database_models import Client
from appointment_bot.handlers import admin_absence_handlers as absences, admin_panel_handlers as panel, constants as c
from appointment_bot.handlers.states import State
from appointment_bot.therapist_absences import TherapistAbsenceService
from test_admin_client_card_dialogs import card_ui, cancel_preview  # noqa: F401
from test_admin_client_search import ADMIN, button, callbacks, latest_output, search, search_ui, visible_ids  # noqa: F401
from test_admin_session_link_dialogs import URL, link_ui, open_link, save_preview  # noqa: F401
from test_subscription_pause_dialogs import pause_ui  # noqa: F401


def visible_lower_keyboard(app):
    """Inline edits leave the previously sent reply keyboard visible in Telegram."""
    for call in reversed(app.request.calls):
        markup = call["parameters"].get("reply_markup", {})
        if "keyboard" in markup:
            return [[item["text"] for item in row] for row in markup["keyboard"]]
        if markup.get("remove_keyboard"):
            return None
    return None


def section_description_count(app, section="clients"):
    title, description, _ = panel.SECTIONS[section]
    return sum(call["parameters"].get("text") == f"{title}\n\n{description}"
               for call in app.request.calls)


def assert_workspace(app):
    assert visible_lower_keyboard(app) == [[texts.ADMIN_MENU_TEXT]]
    assert c.UD_ADMIN_PARENT_MENU not in app.app.user_data[ADMIN]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", [panel.CLIENTS, panel.MANAGE_CLIENTS, "⚙️ Управление клиентами"])
async def test_section_tools_are_replaced_by_local_list_navigation_and_restored_only_on_back(search_ui, tool):
    async with search_ui.application() as app:
        await app.send("/admin")
        assert visible_lower_keyboard(app) == panel.MENU_ROWS
        await app.send(panel.CLIENT_BASE)
        assert visible_lower_keyboard(app) == panel.SECTIONS["clients"][2]
        assert section_description_count(app) == 1
        await app.send(tool)
        assert_workspace(app)
        assert section_description_count(app) == 1
        actions = callbacks(app)
        assert actions.count("admin_panel:clients") == 1
        assert "admin_clients:search" not in actions
        assert "admin_clients:close" not in actions
        assert not any(value.startswith("admin_book:pick:") for value in actions)
        await app.send(data=button(app, "admin_panel:clients"))
        assert visible_lower_keyboard(app) == panel.SECTIONS["clients"][2]
        assert section_description_count(app) == 2


@pytest.mark.asyncio
async def test_search_card_and_return_keep_one_workspace_and_original_filter(search_ui):
    async with search_ui.application() as app:
        await search(app)
        assert_workspace(app)
        # search() clears transport history before the query; it must not resend
        # the section description as an extra menu above the results.
        assert section_description_count(app) == 0
        await app.send(data=button(app, "admin_clients:search_page:", page=1))
        await app.send(data=button(app, "admin_card:open:"))
        assert app.state() is State.ADMIN_CLIENT_CARD
        assert_workspace(app)
        assert callbacks(app)[-1].startswith("admin_card:list:")
        await app.send(data=button(app, "admin_card:list:"))
        assert visible_ids(app) == {3006, 3007}
        assert app.app.user_data[ADMIN][c.UD_ADMIN_CLIENT_SEARCH]["query"] == "Алексей"
        assert_workspace(app)
        assert section_description_count(app) == 0
        await app.send(data=button(app, "admin_panel:clients"))
        assert visible_lower_keyboard(app) == panel.SECTIONS["clients"][2]
        assert c.UD_ADMIN_CLIENT_SEARCH not in app.app.user_data[ADMIN]


@pytest.mark.asyncio
@pytest.mark.parametrize("tool,refresh", [(panel.CLIENTS, "admin_clients:page:0"),
                                         (panel.MANAGE_CLIENTS, "admin_clients:manage:0")])
async def test_old_list_refresh_after_parent_return_replaces_parent_keyboard_again(search_ui, tool, refresh):
    async with search_ui.application() as app:
        await app.send(panel.CLIENT_BASE)
        await app.send(tool)
        assert refresh not in callbacks(app)
        old_refresh = refresh  # Previously sent callbacks remain valid after the UI simplification.
        await app.send(data=button(app, "admin_panel:clients"))
        assert visible_lower_keyboard(app) == panel.SECTIONS["clients"][2]
        descriptions = section_description_count(app)
        await app.send(data=old_refresh)
        assert_workspace(app)
        assert section_description_count(app) == descriptions
        assert callbacks(app)[-1] == "admin_panel:clients"


@pytest.mark.asyncio
async def test_admin_home_escape_invalidates_card_confirmation(card_ui):
    async with card_ui.application() as app:
        confirmation = await cancel_preview(app)
        assert_workspace(app)
        await app.send(texts.ADMIN_MENU_TEXT)
        assert visible_lower_keyboard(app) == panel.MENU_ROWS
        assert c.UD_ADMIN_CLIENT_CARD not in app.app.user_data[ADMIN]
        await app.send(data=confirmation)
        app.cancel.assert_not_awaited()
        app.move.assert_not_awaited()


@pytest.mark.asyncio
async def test_admin_home_escape_invalidates_deletion_confirmation_without_changing_profiles(search_ui, monkeypatch):
    async with search_ui.application() as app:
        deletion = AsyncMock(side_effect=AssertionError("An old confirmation must never delete profiles"))
        monkeypatch.setattr(app.scheduler, "delete_client_profiles", deletion)
        await app.send(panel.MANAGE_CLIENTS)
        await app.send(data=button(app, "admin_clients:delete:"))
        confirmation = button(app, "admin_clients:confirm:")
        with search_ui.db.get_session() as session:
            count = session.query(Client).count()
        await app.send(texts.ADMIN_MENU_TEXT)
        assert visible_lower_keyboard(app) == panel.MENU_ROWS
        assert c.UD_ADMIN_CLIENT_DELETE not in app.app.user_data[ADMIN]
        await app.send(data=confirmation)
        deletion.assert_not_awaited()
        with search_ui.db.get_session() as session:
            assert session.query(Client).count() == count


@pytest.mark.asyncio
async def test_admin_home_escape_invalidates_link_confirmation(link_ui):
    async with link_ui.application() as app:
        confirmation = await save_preview(app)
        assert_workspace(app)
        await app.send(texts.ADMIN_MENU_TEXT)
        assert visible_lower_keyboard(app) == panel.MENU_ROWS
        assert c.UD_ADMIN_SESSION_LINK not in app.app.user_data[ADMIN]
        await app.send(data=confirmation)
        app.service.save.assert_not_awaited()
        app.service.remove.assert_not_awaited()


@pytest.mark.asyncio
async def test_legacy_close_and_forged_list_action_remain_fail_safe(search_ui, monkeypatch):
    async with search_ui.application() as app:
        deletion = AsyncMock(side_effect=AssertionError("Hidden or forged callbacks cannot authorize deletion"))
        monkeypatch.setattr(app.scheduler, "delete_client_profiles", deletion)
        await app.send(panel.MANAGE_CLIENTS)
        old_action = button(app, "admin_clients:delete:")
        await app.send(data="admin_clients:close")
        assert latest_output(app)["text"] == "Список клиентов закрыт."
        assert not callbacks(app)
        assert c.UD_ADMIN_CLIENTS_VIEW not in app.app.user_data[ADMIN]
        await app.send(data=old_action)
        await app.send(data="admin_clients:delete:" + "0" * 16 + ":3001")
        deletion.assert_not_awaited()
        assert c.UD_ADMIN_CLIENT_DELETE not in app.app.user_data[ADMIN]
        assert not search_ui.calendar.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_input", [False, True])
@pytest.mark.parametrize("callback", ["admin_clients:page:0", "admin_clients:manage:0", "admin_access:page:0"])
async def test_legacy_list_button_from_search_input_restores_workspace_keyboard(search_ui, callback, invalid_input):
    async with search_ui.application() as app:
        await app.send(panel.SEARCH_CLIENTS)
        assert app.state() is State.ADMIN_CLIENT_SEARCH
        assert visible_lower_keyboard(app) == [[panel.BACK_TO_CLIENTS]]
        if invalid_input:
            await app.send(" ")
            assert app.state() is State.ADMIN_CLIENT_SEARCH
            assert visible_lower_keyboard(app) == [[panel.BACK_TO_CLIENTS]]
        descriptions = section_description_count(app)
        await app.send(data=callback)
        assert app.state() is State.ADMIN_PANEL
        assert_workspace(app)
        assert section_description_count(app) == descriptions


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["save", "remove"])
@pytest.mark.parametrize("callback", ["admin_clients:page:0", "admin_clients:manage:0", "admin_clients:close"])
async def test_legacy_list_navigation_invalidates_link_confirmation(link_ui, operation, callback):
    async with link_ui.application() as app:
        if operation == "save":
            confirmation = await save_preview(app)
        else:
            link_ui.stored.update(url=URL, version="synthetic-existing-link")
            await open_link(app)
            await app.send(data=button(app, "admin_link:remove:"))
            confirmation = button(app, "admin_link:confirm_remove:")
        assert c.UD_ADMIN_SESSION_LINK in app.app.user_data[ADMIN]
        await app.send(data=callback)
        assert c.UD_ADMIN_SESSION_LINK not in app.app.user_data[ADMIN]
        assert app.state() is State.ADMIN_PANEL
        await app.send(data=confirmation)
        app.service.save.assert_not_awaited()
        app.service.remove.assert_not_awaited()
        assert not link_ui.calendar.writes


@pytest.mark.asyncio
@pytest.mark.parametrize("callback", ["admin_clients:page:0", "admin_clients:manage:0", "admin_clients:close"])
async def test_legacy_list_navigation_also_invalidates_sibling_absence_confirmation(search_ui, monkeypatch, callback):
    async with search_ui.application() as app:
        service = TherapistAbsenceService(search_ui.db)
        service.save = AsyncMock(side_effect=AssertionError("An abandoned absence preview must not be saved"))
        app.app.bot_data["absence_service"] = service
        monkeypatch.setattr(absences, "affected_appointments", AsyncMock(return_value=[]))
        await app.send(panel.ABSENCES)
        await app.send(data=button(app, "admin_absence:new:"))
        await app.send(data=button(app, "admin_absence:first_today:"))
        await app.send(data=button(app, "admin_absence:last_day:"))
        confirmation = button(app, "admin_absence:save:")
        assert c.UD_ADMIN_ABSENCE in app.app.user_data[ADMIN]
        # Weekly views are read-only, but their old tokens should expire on the
        # same sibling transition rather than restore a discarded screen.
        app.app.user_data[ADMIN][c.UD_ADMIN_WEEK] = {"token": "synthetic-stale-week"}
        await app.send(data=callback)
        assert c.UD_ADMIN_ABSENCE not in app.app.user_data[ADMIN]
        assert c.UD_ADMIN_WEEK not in app.app.user_data[ADMIN]
        await app.send(data=confirmation)
        service.save.assert_not_awaited()
        assert service.list_absences(ADMIN) == []
        assert not search_ui.calendar.writes
