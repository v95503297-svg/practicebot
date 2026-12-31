"""Offline real routing for private meeting lists, details, periods and returns."""

from datetime import datetime, timedelta
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from telegram import Update

from appointment_bot import client_statistics, meeting_history, texts
from appointment_bot.config import DEFAULT_TIMEZONE, settings
from appointment_bot.database_models import Client
from appointment_bot.handlers import constants as c, meeting_history_handlers as ui
from appointment_bot.handlers.states import State
from appointment_bot.repositories import DatabaseOperationError
from test_menu_scenarios import CLIENT_ID, menu_scene  # noqa: F401
from test_client_statistics_dialogs import snapshot as stats_snapshot
from test_admin_client_card_dialogs import card_ui, open_card  # noqa: F401
from test_admin_client_search import ADMIN, OTHER_ADMIN, button, latest_output, search_ui  # noqa: F401
from test_subscription_pause_dialogs import pause_ui  # noqa: F401


NOW = DEFAULT_TIMEZONE.localize(datetime(2030, 6, 15, 12))


def output(driver):
    return next(call["parameters"] for call in reversed(driver.request.calls)
                if call["method"] in ("sendMessage", "editMessageText"))


def labels(driver):
    return [item["text"] for row in output(driver)["reply_markup"]["inline_keyboard"] for item in row]


def item(index, *, status="past", moved=False):
    start = NOW - timedelta(days=index + 1)
    return SimpleNamespace(meeting_id=f"meeting-{index}", event_id=f"event-{index}",
        start=start, end=start + timedelta(minutes=55), status=status,
        recurring=index % 2 == 0, moved=moved, actor="client", reason="Заболел" if status == "cancelled" else None)


@pytest.fixture
def ledger(monkeypatch):
    rows = [item(index, status="cancelled" if index == 1 else "no_show" if index == 2 else "past",
                 moved=index == 0) for index in range(12)]
    changes = [SimpleNamespace(action="rescheduled", created_at=NOW - timedelta(days=2), actor="client",
        old_start=NOW - timedelta(days=3), new_start=rows[0].start, reason=None)]

    def listing(_db, _chat_id, *, now, offset=0, limit=5, start_date=None, end_date=None, exceptions_only=False):
        selected = [row for row in rows if (not start_date or start_date <= row.start.date() <= end_date)
                    and (not exceptions_only or row.status in ("cancelled", "no_show"))]
        return SimpleNamespace(items=tuple(selected[offset:offset + limit]), has_more=len(selected) > offset + limit,
            first_date=min((row.start.date() for row in rows), default=None),
            last_date=max([now.date(), *(row.start.date() for row in rows)]))

    def details(_db, _chat_id, meeting_id, *, now):
        found = next((row for row in rows if row.meeting_id == meeting_id), None)
        return SimpleNamespace(meeting=found, changes=tuple(changes if found.moved else ())) if found else None

    refresh = AsyncMock(return_value=SimpleNamespace(imported=12, skipped=0, incomplete=True, as_of=NOW))
    listing = Mock(side_effect=listing)
    details = Mock(side_effect=details)
    monkeypatch.setattr(meeting_history, "refresh", refresh)
    monkeypatch.setattr(meeting_history, "list_meetings", listing)
    monkeypatch.setattr(meeting_history, "detail", details)
    monkeypatch.setattr(ui, "_now", lambda: NOW)
    return SimpleNamespace(rows=rows, changes=changes, refresh=refresh, listing=listing, detail=details)


async def open_client(driver):
    await driver.send(texts.VIEW_SESSIONS_TEXT)
    await driver.click("my_appointments:history:")
    assert driver.state is State.MEETING_HISTORY


@pytest.mark.asyncio
async def test_latest_five_are_direct_compact_and_paginated_without_calendar_reloads(menu_scene, ledger):
    async with menu_scene.application() as driver:
        await open_client(driver)
        buttons = labels(driver)
        assert len([label for label in buttons if "2030" in label]) == 5
        assert "14.06.2030" not in output(driver)["text"]  # identity is shown once, on its button
        assert "← Новее" not in buttons and "Раньше →" in buttons
        assert not any("Обновить" in label for label in buttons)
        await driver.click("meeting_history:older:")
        assert ledger.listing.call_args.kwargs["offset"] == 5
        assert "← Новее" in labels(driver)
        await driver.click("meeting_history:older:")
        assert ledger.listing.call_args.kwargs["offset"] == 10
        assert "Раньше →" not in labels(driver)
        await driver.click("meeting_history:newer:")
        assert ledger.listing.call_args.kwargs["offset"] == 5
        ledger.refresh.assert_awaited_once()
        assert ledger.refresh.await_args.args[:2] == (menu_scene.db, CLIENT_ID)
        assert all(call.args[1] == CLIENT_ID for call in ledger.listing.call_args_list)
        await driver.click("meeting_history:exit:")
        assert driver.state is State.VIEWING_APPOINTMENTS
        assert c.UD_MEETING_HISTORY not in driver.app.user_data[CLIENT_ID]


@pytest.mark.asyncio
async def test_detail_has_transfer_chain_reason_and_no_mutations_or_nested_log(menu_scene, ledger):
    async with menu_scene.application() as driver:
        await open_client(driver)
        await driver.click("meeting_history:item_0:")
        text = output(driver)["text"]
        assert "Регулярная встреча" in text and "Перенесена клиентом" in text
        assert "12.06.2030 12:00 → 14.06.2030 12:00" in text
        assert labels(driver) == ["⬅️ К истории"]
        await driver.click("meeting_history:list:")
        await driver.click("meeting_history:item_1:")
        assert "Отменена: клиентом" in output(driver)["text"]
        assert "Причина: Заболел" in output(driver)["text"]
        assert output(driver).get("parse_mode") is None
        assert all(len(item["callback_data"].encode()) <= 64
                   for row in output(driver)["reply_markup"]["inline_keyboard"] for item in row)


@pytest.mark.asyncio
async def test_empty_upcoming_still_has_history_and_empty_history_is_honest(menu_scene, ledger):
    menu_scene.listing.side_effect = None
    menu_scene.listing.return_value = []
    ledger.rows.clear()
    async with menu_scene.application() as driver:
        await open_client(driver)
        assert "Пока нет прошедших или отменённых" in output(driver)["text"]
        assert labels(driver) == ["⬅️ К предстоящим"]
        await driver.click("meeting_history:exit:")
        assert driver.button("my_appointments:history:")


@pytest.mark.asyncio
async def test_statistics_to_meetings_preserves_selection_and_original_report(menu_scene, ledger, monkeypatch):
    load = AsyncMock(return_value=stats_snapshot())
    monkeypatch.setattr(client_statistics, "load_history", load)
    async with menu_scene.application() as driver:
        await driver.send("/stats")
        await driver.click("client_stats:periods:")
        await driver.click("client_stats:m3:")
        report = driver.app.user_data[CLIENT_ID][c.UD_CLIENT_STATISTICS]
        selected = report["selection"]
        await driver.click("client_stats:meetings:")
        assert driver.state is State.MEETING_HISTORY
        saved = driver.app.user_data[CLIENT_ID][c.UD_MEETING_HISTORY]["statistics_return"]
        assert saved is not report  # Navigation state is detached, immutable history is not copied.
        assert saved["history"] is report["history"] is load.return_value
        assert isinstance(saved["actions"], frozenset)
        report["selection"] = None
        assert saved["selection"] == selected
        assert ledger.listing.call_args.kwargs["start_date"] == selected[0]
        assert ledger.listing.call_args.kwargs["end_date"] == selected[1]
        assert "В списке могут быть отмены" in output(driver)["text"]
        assert c.UD_CLIENT_STATISTICS not in driver.app.user_data[CLIENT_ID]
        await driver.click("meeting_history:periods:")
        await driver.click("meeting_history:all:")
        await driver.click("meeting_history:exit:")
        assert driver.state is State.CLIENT_STATISTICS
        assert driver.app.user_data[CLIENT_ID][c.UD_CLIENT_STATISTICS]["selection"] == selected
        assert driver.app.user_data[CLIENT_ID][c.UD_CLIENT_STATISTICS]["history"] is load.return_value
        assert c.UD_MEETING_HISTORY not in driver.app.user_data[CLIENT_ID]
        load.assert_awaited_once()


@pytest.mark.asyncio
async def test_empty_statistics_can_open_cancelled_meetings(menu_scene, ledger, monkeypatch):
    monkeypatch.setattr(client_statistics, "load_history", AsyncMock(return_value=stats_snapshot(empty=True)))
    async with menu_scene.application() as driver:
        await driver.send("/stats")
        await driver.click("client_stats:meetings:")
        assert driver.state is State.MEETING_HISTORY
        assert "отменена" in " ".join(labels(driver))
        await driver.click("meeting_history:exit:")
        assert driver.state is State.CLIENT_STATISTICS


@pytest.mark.asyncio
async def test_custom_dates_bound_to_actual_history_and_cancel_keeps_old_selection(menu_scene, ledger):
    async with menu_scene.application() as driver:
        await open_client(driver)
        await driver.click("meeting_history:periods:")
        assert labels(driver) == ["Месяц", "3 месяца", "Год", "Все встречи", "Свои даты", "⬅️ К истории"]
        await driver.click("meeting_history:custom:")
        for raw in ("31.02.2030", "01.01.1000", "01.01.9999", "не дата"):
            await driver.send(raw)
            assert driver.app.user_data[CLIENT_ID][c.UD_MEETING_HISTORY]["phase"] == "start"
        await driver.send("10.06.2030")
        await driver.send("09.06.2030")
        assert "не раньше" in output(driver)["text"]
        await driver.send("12.06.2030")
        selected = driver.app.user_data[CLIENT_ID][c.UD_MEETING_HISTORY]["selection"]
        assert selected[0].isoformat() == "2030-06-10" and selected[1].isoformat() == "2030-06-12"
        await driver.click("meeting_history:periods:")
        await driver.click("meeting_history:custom:")
        await driver.send("11.06.2030")
        await driver.send("/cancel")
        assert driver.app.user_data[CLIENT_ID][c.UD_MEETING_HISTORY]["selection"] == selected
        assert "draft_start" not in driver.app.user_data[CLIENT_ID][c.UD_MEETING_HISTORY]
        ledger.refresh.assert_awaited_once()


@pytest.mark.asyncio
async def test_future_cancelled_meeting_can_be_selected_by_custom_dates(menu_scene, ledger):
    ledger.rows[:] = [item(0, status="cancelled")]
    ledger.rows[0].start = NOW + timedelta(days=3)
    ledger.rows[0].end = NOW + timedelta(days=3, hours=1)
    async with menu_scene.application() as driver:
        await open_client(driver)
        await driver.click("meeting_history:periods:")
        await driver.click("meeting_history:custom:")
        assert "18.06.2030 — 18.06.2030" in output(driver)["text"]
        await driver.send("18.06.2030")
        await driver.send("18.06.2030")
        assert "18.06.2030" in " ".join(labels(driver))
        await driver.click("meeting_history:periods:")
        await driver.click("meeting_history:m1:")
        assert "За выбранный период встреч не найдено" in output(driver)["text"]
        assert driver.app.user_data[CLIENT_ID][c.UD_MEETING_HISTORY]["selection"][1] == NOW.date()


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["owner", "expired", "action"])
async def test_wrong_owner_expired_and_unissued_actions_do_not_query_or_take_over(menu_scene, ledger, invalid):
    async with menu_scene.application() as driver:
        await open_client(driver)
        callback, message_id = driver.button("meeting_history:item_0:")
        data = driver.app.user_data[CLIENT_ID][c.UD_MEETING_HISTORY]
        if invalid == "owner":
            data["owner"] = CLIENT_ID + 1
        elif invalid == "expired":
            data["expires"] = 0
        else:
            callback = callback.replace("item_0", "item_90")
        ledger.listing.reset_mock()
        await driver.send(data=callback, message_id=message_id)
        assert "устарел" in driver.request.calls[-1]["parameters"]["text"]
        ledger.detail.assert_not_called()
        ledger.listing.assert_not_called()


@pytest.mark.asyncio
async def test_replay_restart_and_main_navigation_retire_history_callbacks(menu_scene, ledger):
    async with menu_scene.application() as driver:
        await driver.send(data="meeting_history:all:0123456789abcdef")
        ledger.listing.assert_not_called()
        await open_client(driver)
        old, message_id = await driver.click("meeting_history:item_0:")
        await driver.send(data=old, message_id=message_id)
        ledger.detail.assert_called_once()
        current, message_id = driver.button("meeting_history:list:")
        await driver.send("/start")
        assert c.UD_MEETING_HISTORY not in driver.app.user_data[CLIENT_ID]
        await driver.send(data=current, message_id=message_id)
        assert driver.state is State.CHOOSING
        assert "устарел" in driver.request.calls[-1]["parameters"]["text"]


@pytest.mark.asyncio
async def test_group_cannot_read_history_or_reuse_private_token(menu_scene, ledger):
    async with menu_scene.application() as driver:
        await open_client(driver)
        current, message_id = driver.button("meeting_history:item_0:")
        await driver.send(data=current, message_id=message_id, chat_id=-100, chat_type="group")
        ledger.detail.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("empty", [False, True])
async def test_calendar_failure_keeps_saved_history_without_false_empty_claim(menu_scene, ledger, empty):
    ledger.refresh.side_effect = meeting_history.HistoryUnavailable("PRIVATE failure details")
    if empty:
        ledger.rows.clear()
    async with menu_scene.application() as driver:
        await open_client(driver)
        assert "Календарь временно недоступен" in output(driver)["text"]
        assert "Пока нет" not in output(driver)["text"] and "PRIVATE" not in output(driver)["text"]
        if not empty:
            assert "прошедшая" in " ".join(labels(driver))


@pytest.mark.asyncio
async def test_database_failure_never_becomes_zero_and_has_exit(menu_scene, ledger):
    ledger.listing.side_effect = DatabaseOperationError("PRIVATE db")
    async with menu_scene.application() as driver:
        await open_client(driver)
        assert "Не удалось прочитать историю" in output(driver)["text"]
        assert "PRIVATE" not in output(driver)["text"]
        assert labels(driver) == ["⬅️ К предстоящим"]


@pytest.mark.asyncio
async def test_skipped_calendar_records_do_not_become_an_unqualified_empty_history(menu_scene, ledger):
    ledger.rows.clear()
    ledger.refresh.return_value.skipped = 2
    async with menu_scene.application() as driver:
        await open_client(driver)
        assert "часть записей не удалось распознать" in output(driver)["text"]
        assert "Пока нет" not in output(driver)["text"]
        assert "неполными данными: 2" in output(driver)["text"]


@pytest.mark.asyncio
async def test_expired_statistics_snapshot_returns_to_profile_not_reused_report(menu_scene, ledger, monkeypatch):
    monkeypatch.setattr(client_statistics, "load_history", AsyncMock(return_value=stats_snapshot()))
    async with menu_scene.application() as driver:
        await driver.send("/stats")
        await driver.click("client_stats:meetings:")
        driver.app.user_data[CLIENT_ID][c.UD_MEETING_HISTORY]["statistics_return"]["expires"] = 0
        await driver.click("meeting_history:exit:")
        assert driver.state is State.PROFILE_MENU
        assert c.UD_MEETING_HISTORY not in driver.app.user_data[CLIENT_ID]
        assert c.UD_CLIENT_STATISTICS not in driver.app.user_data[CLIENT_ID]


@pytest.mark.asyncio
async def test_inaccessible_message_falls_back_to_protected_send(menu_scene, ledger):
    async with menu_scene.application() as driver:
        await open_client(driver)
        callback, message_id = driver.button("meeting_history:item_0:")
        update = Update.de_json({"update_id": 100, "callback_query": {
            "id": "inaccessible-history", "chat_instance": "offline", "data": callback,
            "from": {"id": CLIENT_ID, "first_name": "Unit", "is_bot": False},
            "message": {"message_id": message_id, "date": 0,
                        "chat": {"id": CLIENT_ID, "type": "private"}}}}, driver.app.bot)
        await driver.app.process_update(update)
        assert not driver.errors
        assert driver.request.calls[-1]["method"] == "sendMessage"
        assert output(driver)["protect_content"] is True


@pytest.mark.asyncio
async def test_meeting_removed_between_list_and_detail_has_safe_back(menu_scene, ledger):
    async with menu_scene.application() as driver:
        await open_client(driver)
        ledger.rows.clear()
        await driver.click("meeting_history:item_0:")
        assert "больше недоступна" in output(driver)["text"]
        assert labels(driver) == ["⬅️ К истории"]


@pytest.mark.asyncio
async def test_admin_exception_filter_and_return_preserve_client_search(card_ui, ledger):
    async with card_ui.application() as app:
        await open_card(app)
        await app.send(data=button(app, "admin_card:history:"))
        assert app.state() is State.MEETING_HISTORY
        assert ledger.refresh.await_args.args[:2] == (card_ui.db, 3006)
        await app.send(data=button(app, "meeting_history:exceptions:"))
        assert ledger.listing.call_args.kwargs["exceptions_only"] is True
        assert "Только отмены" in latest_output(app)["text"]
        await app.send(data=button(app, "meeting_history:exit:"))
        assert app.state() is State.ADMIN_CLIENT_CARD
        card = app.app.user_data[ADMIN][c.UD_ADMIN_CLIENT_CARD]
        assert card["client"]["chat_id"] == 3006 and card["return_query"] == "Алексей" and card["return_page"] == 1
        assert c.UD_MEETING_HISTORY not in app.app.user_data[ADMIN]
        app.cancel.assert_not_awaited()
        app.move.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["other-admin", "revoked", "renamed", "deleted"])
async def test_admin_permission_and_client_snapshot_are_checked_for_each_history_action(card_ui, ledger, monkeypatch, invalid):
    async with card_ui.application() as app:
        await open_card(app)
        await app.send(data=button(app, "admin_card:history:"))
        callback = button(app, "meeting_history:item_0:")
        if invalid == "revoked":
            monkeypatch.setattr(settings, "ADMIN_IDS", [])
        elif invalid in ("renamed", "deleted"):
            with card_ui.db.get_session() as session:
                client = session.get(Client, 3006)
                if invalid == "deleted":
                    session.delete(client)
                else:
                    client.name = "Changed"
                session.commit()
        await app.send(data=callback, **({"user_id": OTHER_ADMIN} if invalid == "other-admin" else {}))
        ledger.detail.assert_not_called()


def test_long_details_remain_telegram_bounded():
    meeting = item(0, status="cancelled")
    meeting.reason = "x" * 9000
    change = SimpleNamespace(action="rescheduled", created_at=NOW, actor="client",
                             old_start=NOW, new_start=NOW + timedelta(days=1), reason=None)
    text = ui._detail_text(SimpleNamespace(meeting=meeting, changes=(change,) * 200))
    assert len(text) < 4096
    assert "не поместились" in text


def test_emoji_reason_and_many_transfers_fit_telegram_utf16_budget():
    meeting = item(0, status="cancelled")
    meeting.reason = "😀" * 500
    changes = tuple(SimpleNamespace(action="rescheduled", created_at=NOW, actor="client",
        old_start=NOW + timedelta(days=index), new_start=NOW + timedelta(days=index + 1), reason=None)
        for index in range(25))
    text = ui._detail_text(SimpleNamespace(meeting=meeting, changes=changes))
    assert len(text.encode("utf-16-le")) // 2 <= 4096
    assert "😀" * 500 in text
    assert (NOW + timedelta(days=25)).strftime("%d.%m.%Y %H:%M") in text
    assert text.endswith("Прошедшая дата не подтверждает посещение.")


def owned_event(event_id, start):
    return {"id": event_id, "etag": '"history-ui"', "status": "confirmed",
        "summary": "Клиент записан (Private name)", "description": "PRIVATE_CLINICAL_TEXT",
        "start": {"dateTime": start.isoformat()}, "end": {"dateTime": (start + timedelta(minutes=55)).isoformat()},
        "extendedProperties": {"private": {"telegram_chat_id": str(CLIENT_ID), "booking_origin": "recurring"}}}


@pytest.mark.asyncio
async def test_real_ledger_transfer_chain_and_cancel_are_one_card_each(menu_scene, monkeypatch):
    original = owned_event("old-slot", NOW - timedelta(days=5))
    moved = owned_event("new-slot", NOW - timedelta(days=2))
    cancelled = owned_event("cancelled-slot", NOW - timedelta(days=1))
    meeting_history.prepare(menu_scene.db, "ui-booked", CLIENT_ID, "booked", after=original)
    meeting_history.finish(menu_scene.db, "ui-booked")
    meeting_history.prepare(menu_scene.db, "ui-moved", CLIENT_ID, "rescheduled", before=original, after=moved)
    meeting_history.finish(menu_scene.db, "ui-moved")
    meeting_history.prepare(menu_scene.db, "ui-cancelled", CLIENT_ID, "cancelled", before=cancelled, reason="Отпуск")
    meeting_history.finish(menu_scene.db, "ui-cancelled")
    calendar_read = AsyncMock(return_value=[deepcopy(moved)])
    monkeypatch.setattr(meeting_history.calendar, "list_events", calendar_read)
    monkeypatch.setattr(ui, "_now", lambda: NOW)
    async with menu_scene.application() as driver:
        await open_client(driver)
        assert len([label for label in labels(driver) if "2030" in label]) == 2
        assert "был перенос" in " ".join(labels(driver))
        await driver.click("meeting_history:item_1:")
        assert "10.06.2030 12:00 → 13.06.2030 12:00" in output(driver)["text"]
        assert "PRIVATE_CLINICAL_TEXT" not in str(driver.request.calls)
        await driver.click("meeting_history:list:")
        await driver.click("meeting_history:item_0:")
        assert "Причина: Отпуск" in output(driver)["text"]
        calendar_read.assert_awaited_once()


@pytest.mark.asyncio
async def test_real_ledger_future_cancellation_visible_from_empty_upcoming_and_filtered_statistics(menu_scene, monkeypatch):
    upcoming_cancel = owned_event("future-cancel", NOW + timedelta(days=2))
    old_cancel = owned_event("old-cancel", NOW - timedelta(days=90))
    for operation, event in (("future-cancelled", upcoming_cancel), ("old-cancelled", old_cancel)):
        meeting_history.prepare(menu_scene.db, operation, CLIENT_ID, "cancelled", before=event)
        meeting_history.finish(menu_scene.db, operation)
    menu_scene.listing.side_effect = None
    menu_scene.listing.return_value = []
    monkeypatch.setattr(meeting_history.calendar, "list_events", AsyncMock(return_value=[]))
    monkeypatch.setattr(ui, "_now", lambda: NOW)
    monkeypatch.setattr(client_statistics, "load_history", AsyncMock(return_value=stats_snapshot()))
    async with menu_scene.application() as driver:
        await open_client(driver)
        assert len([label for label in labels(driver) if "2030" in label]) == 2
        assert "17.06.2030" in " ".join(labels(driver))
        await driver.click("meeting_history:exit:")
        await driver.send("/stats")
        await driver.click("client_stats:periods:")
        await driver.click("client_stats:m3:")
        await driver.click("client_stats:meetings:")
        assert len([label for label in labels(driver) if "2030" in label]) == 1
        assert "17.06.2030" not in " ".join(labels(driver))
        await driver.click("meeting_history:exit:")
        assert "15.03.2030 — 15.06.2030" in output(driver)["text"]
