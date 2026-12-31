"""Offline real-Application coverage for private history and profile navigation."""

from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from telegram import Update
from telegram.ext import MessageHandler, filters

from appointment_bot import client_statistics as history, texts
from appointment_bot.handlers import client_statistics_handlers as ui, constants as c
from appointment_bot.handlers.states import State
from appointment_bot.main import _ignore_edited_update
from test_menu_scenarios import CLIENT_ID, menu_scene  # noqa: F401

NOW = history.MOSCOW.localize(datetime(2030, 6, 15, 12))


def snapshot(*, empty=False):
    first = history.MOSCOW.localize(datetime(2018, 4, 2, 10))
    recent = NOW - timedelta(days=2)
    items = () if empty else (
        history.Occurrence(first, first + timedelta(hours=1), False),
        history.Occurrence(recent, recent + timedelta(hours=1), True),
        history.Occurrence(NOW - timedelta(hours=2), NOW - timedelta(hours=1), False),
    )
    return history.History(CLIENT_ID, NOW, None if empty else first.date(), items)


def output(driver):
    return next(call['parameters'] for call in reversed(driver.request.calls)
                if call['method'] in ('sendMessage', 'editMessageText'))


def buttons(driver):
    return [button for row in output(driver)['reply_markup']['inline_keyboard'] for button in row]


async def choose_period(driver, action):
    await driver.click('client_stats:periods:')
    await driver.click(f'client_stats:{action}:')


@pytest.fixture
def loaded(monkeypatch):
    fetch = AsyncMock(return_value=snapshot())
    monkeypatch.setattr(history, 'load_history', fetch)
    return fetch


@pytest.mark.asyncio
async def test_profile_statistics_periods_are_cached_and_return_to_profile(menu_scene, loaded):
    async with menu_scene.application() as driver:
        await driver.send(texts.PROFILE_MENU_TEXT)
        assert driver.state is State.PROFILE_MENU
        rows = output(driver)['reply_markup']['keyboard']
        labels = [button['text'] for row in rows for button in row]
        assert labels == [texts.PROFILE_SETTINGS_TEXT, texts.STATISTICS_TEXT, texts.BACK_BUTTON_TEXT]
        await driver.send(texts.STATISTICS_TEXT)
        assert driver.state is State.CLIENT_STATISTICS
        assert '15.05.2030 — 15.06.2030' in output(driver)['text']
        assert 'За последний месяц' in output(driver)['text']
        assert 'Из них отмечено пропусков: 1' in output(driver)['text']
        assert [button['text'] for button in buttons(driver)] == [
            '📅 Выбрать другой период', '🕘 Посмотреть список встреч', '⬅️ В мой профиль']
        for action, start in [('m3', '15.03.2030'), ('m6', '15.12.2029'),
                              ('m12', '15.06.2029'), ('all', '02.04.2018')]:
            await choose_period(driver, action)
            assert f'{start} — 15.06.2030' in output(driver)['text']
        assert 'Записей в календаре: 3' in output(driver)['text']
        loaded.assert_awaited_once()
        assert loaded.await_args.args[:2] == (menu_scene.db, CLIENT_ID)
        await driver.click('client_stats:profile:')
        assert driver.state is State.PROFILE_MENU
        assert c.UD_CLIENT_STATISTICS not in driver.app.user_data[CLIENT_ID]
        await driver.send(texts.BACK_BUTTON_TEXT)
        driver.assert_main_menu()
        loaded.return_value = snapshot(empty=True)
        await driver.send(texts.LEGACY_STATISTICS_TEXT)
        assert loaded.await_count == 2
        assert 'Пока нет прошедших записей в календаре' in output(driver)['text']


@pytest.mark.asyncio
@pytest.mark.parametrize('partial', [False, True])
async def test_calendar_pages_to_client_report_or_safe_unavailability(menu_scene, mocker, partial):
    # Real gateway, calculation, SQLite and routing; only HTTP/Telegram are fake.
    from test_google_calendar_gateway import pages
    from test_client_statistics_periods import event

    mocker.patch.object(ui, 'datetime').now.return_value = NOW
    own = event('own', owner=CLIENT_ID, start=NOW - timedelta(hours=3))
    foreign = event('foreign', owner=CLIENT_ID + 1, start=NOW - timedelta(hours=4))
    client = pages(mocker, [
        {'kind': 'calendar#events', 'accessRole': 'owner', 'items': [own, foreign],
         'nextPageToken': 'second'},
        {'kind': 'calendar#events', 'accessRole': 'reader' if partial else 'writer', 'items': []},
    ])
    async with menu_scene.application() as driver:
        await driver.send('/stats')
        assert driver.state is State.CLIENT_STATISTICS
        text = output(driver)['text']
        if partial:
            assert text == ui.CALENDAR_UNAVAILABLE
            assert 'Прошедших встреч' not in text and 'Пока нет' not in text
            assert driver.app.user_data[CLIENT_ID][c.UD_CLIENT_STATISTICS]['history'] is None
        else:
            assert 'Записей в календаре: 1' in text
            assert 'пропусков' not in text
            await choose_period(driver, 'all')
        assert client.get.await_count == 2
        assert all(call.kwargs['params']['privateExtendedProperty'] == f'telegram_chat_id={CLIENT_ID}'
                   for call in client.get.await_args_list)
        assert 'SYNTHETIC_PRIVATE_NAME' not in str(driver.request.calls)
        await driver.click('client_stats:profile:')
        assert driver.state is State.PROFILE_MENU


@pytest.mark.asyncio
async def test_custom_dates_validate_bounds_and_cancel_preserves_previous_report(menu_scene, loaded, mocker):
    count = mocker.spy(history, 'summarize')
    async with menu_scene.application() as driver:
        await driver.send('/stats')
        count.reset_mock()
        await choose_period(driver, 'custom')
        for raw in ('31.02.2030', '01.01.2018', '16.06.2030', 'not a date'):
            await driver.send(raw)
            assert driver.app.user_data[CLIENT_ID][c.UD_CLIENT_STATISTICS]['phase'] == 'start'
        await driver.send('02.04.2018')
        assert driver.app.user_data[CLIENT_ID][c.UD_CLIENT_STATISTICS]['phase'] == 'end'
        await driver.send('01.04.2018')
        assert 'не позже' in output(driver)['text']
        count.assert_not_called()  # Validation is independent of history size.
        await driver.send('2018-04-02')
        count.assert_called_once()
        assert '02.04.2018 — 02.04.2018' in output(driver)['text']
        assert 'Записей в календаре: 1' in output(driver)['text']
        await choose_period(driver, 'custom')
        await driver.send('14.06.2030')
        await driver.send('/cancel')
        assert '02.04.2018 — 02.04.2018' in output(driver)['text']
        assert 'draft_start' not in driver.app.user_data[CLIENT_ID][c.UD_CLIENT_STATISTICS]
        loaded.assert_awaited_once()


@pytest.mark.asyncio
async def test_empty_selected_range_is_not_missing_history(menu_scene, loaded):
    async with menu_scene.application() as driver:
        await driver.send('/stats')
        await choose_period(driver, 'custom')
        await driver.send('01.01.2025')
        await driver.send('31.01.2025')
        assert 'За эти даты встреч нет. Выберите другой период.' in output(driver)['text']
        assert 'Записей в календаре: 0' not in output(driver)['text']
        await driver.click('client_stats:periods:')
        assert 'История доступна с 02.04.2018' in output(driver)['text']
        assert 'За всё время' in str(output(driver)['reply_markup'])
        assert [button['text'] for button in buttons(driver) if button['text'].startswith('✓')] == [
            '✓ Указать даты самостоятельно']


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', [False, True])
async def test_no_history_and_fetch_failure_have_profile_exit_without_fake_totals(menu_scene, loaded, failure):
    loaded.return_value = snapshot(empty=True)
    if failure:
        loaded.side_effect = history.HistoryUnavailable('PRIVATE event contents')
    async with menu_scene.application() as driver:
        await driver.send('/stats')
        message = output(driver)
        assert ('недоступны' in message['text']) == failure
        assert ('Пока нет' in message['text']) != failure
        assert 'PRIVATE' not in message['text'] and 'пропусков: 0' not in message['text']
        buttons = message['reply_markup']['inline_keyboard']
        assert len(buttons) == (1 if failure else 2)
        assert all(len(row) == 1 for row in buttons)
        await driver.click('client_stats:profile:')
        assert driver.state is State.PROFILE_MENU


@pytest.mark.asyncio
async def test_old_replayed_and_expired_statistics_buttons_do_not_steal_other_dialog(menu_scene, loaded):
    async with menu_scene.application() as driver:
        await driver.send('/stats')
        await driver.click('client_stats:periods:')
        old, message_id = await driver.click('client_stats:all:')
        await driver.send(data=old, message_id=message_id)
        assert driver.request.calls[-1]['method'] == 'answerCallbackQuery'
        current, message_id = driver.button('client_stats:periods:')
        driver.app.user_data[CLIENT_ID][c.UD_CLIENT_STATISTICS]['expires'] = 0
        await driver.send(data=current, message_id=message_id)
        assert 'устарел' in driver.request.calls[-1]['parameters']['text']
        await driver.send(texts.PROFILE_SETTINGS_TEXT)
        assert driver.state is State.EDIT_INFO_MENU
        assert c.UD_CLIENT_STATISTICS not in driver.app.user_data[CLIENT_ID]
        await driver.send(data=current, message_id=message_id)
        assert driver.state is State.EDIT_INFO_MENU
        loaded.assert_awaited_once()


@pytest.mark.asyncio
async def test_restart_group_and_wrong_owner_callbacks_do_not_read_history(menu_scene, loaded):
    async with menu_scene.application() as driver:
        await driver.send(data='client_stats:all:0123456789abcdef')
        assert driver.state is None
        await driver.send('/stats', chat_id=-100, chat_type='group')
        loaded.assert_not_awaited()
        await driver.send('/stats')
        await driver.click('client_stats:periods:')
        data, message_id = driver.button('client_stats:all:')
        driver.app.user_data[CLIENT_ID][c.UD_CLIENT_STATISTICS]['owner'] = CLIENT_ID + 1
        await driver.send(data=data, message_id=message_id)
        assert 'устарел' in driver.request.calls[-1]['parameters']['text']
        loaded.assert_awaited_once()


@pytest.mark.asyncio
async def test_nontext_input_is_explained_and_edited_date_is_ignored(menu_scene, loaded):
    async with menu_scene.application() as driver:
        driver.app.add_handler(MessageHandler(filters.UpdateType.EDITED, _ignore_edited_update), group=-110)
        await driver.send('/stats')
        await choose_period(driver, 'custom')
        base = {'message_id': 2000, 'date': 1,
                'chat': {'id': CLIENT_ID, 'type': 'private'},
                'from': {'id': CLIENT_ID, 'first_name': 'Unit', 'is_bot': False}}
        await driver.app.process_update(Update.de_json({'update_id': 90, 'message': {
            **base, 'photo': [{'file_id': 'unit-photo', 'file_unique_id': 'unit-photo', 'width': 1, 'height': 1}]}}, driver.app.bot))
        assert 'формате ДД.ММ.ГГГГ' in output(driver)['text']
        await driver.app.process_update(Update.de_json({'update_id': 91, 'edited_message': {
            **base, 'text': '02.04.2018'}}, driver.app.bot))
        assert driver.app.user_data[CLIENT_ID][c.UD_CLIENT_STATISTICS]['phase'] == 'start'
        assert not driver.errors


@pytest.mark.asyncio
async def test_current_button_with_inaccessible_message_sends_fresh_statistics(menu_scene, loaded):
    async with menu_scene.application() as driver:
        await driver.send('/stats')
        await driver.click('client_stats:periods:')
        callback, message_id = driver.button('client_stats:all:')
        update = Update.de_json({'update_id': 95, 'callback_query': {
            'id': 'inaccessible-statistics', 'chat_instance': 'offline', 'data': callback,
            'from': {'id': CLIENT_ID, 'first_name': 'Unit', 'is_bot': False},
            'message': {'message_id': message_id, 'date': 0,
                        'chat': {'id': CLIENT_ID, 'type': 'private'}}}}, driver.app.bot)
        await driver.app.process_update(update)
        assert not driver.errors
        assert driver.state is State.CLIENT_STATISTICS
        assert driver.request.calls[-1]['method'] == 'sendMessage'
        assert '02.04.2018 — 15.06.2030' in output(driver)['text']
        assert output(driver)['protect_content'] is True
        loaded.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('first,expected', [
    (date(2030, 6, 1), ['all']),
    (date(2030, 5, 15), ['all']),  # exactly one month: still only one range
    (date(2030, 2, 1), ['m1', 'm3', 'all']),
    (date(2029, 10, 1), ['m1', 'm3', 'm6', 'all']),
    (date(2018, 4, 2), ['m1', 'm3', 'm6', 'm12', 'all']),
])
async def test_period_picker_shows_only_distinct_ranges_and_one_selection(menu_scene, loaded, first, expected):
    start = history.MOSCOW.localize(datetime.combine(first, datetime.min.time()))
    loaded.return_value = history.History(CLIENT_ID, NOW, first, (
        history.Occurrence(start, start + timedelta(hours=1), False),))
    async with menu_scene.application() as driver:
        await driver.send('/stats')
        initial = output(driver)['text']
        assert ('Пока показываем все встречи' in initial) == (expected == ['all'])
        await driver.click('client_stats:periods:')
        assert [button['callback_data'].split(':')[1] for button in buttons(driver)] == [*expected, 'custom', 'report']
        ranges = [dates for _, _, dates in ui._period_options(loaded.return_value)]
        assert len(set(ranges)) == len(expected)
        selected = [button for button in buttons(driver) if button['text'].startswith('✓')]
        assert len(selected) == 1
        assert selected[0]['callback_data'].split(':')[1] == expected[0]
        assert first.strftime('%d.%m.%Y') in output(driver)['text']
        await driver.click('client_stats:all:')
        assert 'За всё время' in output(driver)['text']
        await driver.click('client_stats:periods:')
        assert [button['text'] for button in buttons(driver) if button['text'].startswith('✓')] == ['✓ За всё время']
        await driver.click('client_stats:report:')
        loaded.assert_awaited_once()


@pytest.mark.asyncio
async def test_today_finishes_custom_period_after_bad_end_and_cannot_be_replayed(menu_scene, loaded):
    async with menu_scene.application() as driver:
        await driver.send('/stats')
        await choose_period(driver, 'custom')
        assert 'шаг 1 из 2' in output(driver)['text']
        assert [button['text'] for button in buttons(driver)] == ['⬅️ К статистике']
        await driver.send('14.06.2030')
        assert 'шаг 2 из 2' in output(driver)['text']
        assert '14.06.2030 — 15.06.2030' in output(driver)['text']
        assert [button['text'] for button in buttons(driver)] == ['По сегодня', '⬅️ К статистике']
        callback, message_id = driver.button('client_stats:today:')
        for invalid in ('13.06.2030', '16.06.2030', 'не дата'):
            await driver.send(invalid)
            data = driver.app.user_data[CLIENT_ID][c.UD_CLIENT_STATISTICS]
            assert data['draft_start'] == date(2030, 6, 14) and data['phase'] == 'end'
        await driver.send(data=callback, message_id=message_id)
        assert 'За выбранные даты' in output(driver)['text']
        assert '14.06.2030 — 15.06.2030' in output(driver)['text']
        assert 'draft_start' not in data
        previous = data['selection']
        await driver.send(data=callback, message_id=message_id)
        assert 'устарел' in driver.request.calls[-1]['parameters']['text']
        assert data['selection'] == previous
        loaded.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize('phase', ['periods', 'start', 'end'])
async def test_single_back_discards_draft_but_preserves_selected_report(menu_scene, loaded, phase):
    async with menu_scene.application() as driver:
        await driver.send('/stats')
        await choose_period(driver, 'm3')
        before = output(driver)['text']
        await driver.click('client_stats:periods:')
        if phase in ('start', 'end'):
            await driver.click('client_stats:custom:')
        if phase == 'end':
            await driver.send('02.04.2018')
        assert len([button for button in buttons(driver) if button['text'].startswith('⬅️')]) == 1
        await driver.click('client_stats:report:')
        assert output(driver)['text'] == before
        assert 'draft_start' not in driver.app.user_data[CLIENT_ID][c.UD_CLIENT_STATISTICS]
        loaded.assert_awaited_once()


@pytest.mark.asyncio
async def test_unissued_preset_and_today_actions_cannot_change_report(menu_scene, loaded):
    loaded.return_value = history.History(CLIENT_ID, NOW, NOW.date(), (
        history.Occurrence(NOW - timedelta(hours=2), NOW - timedelta(hours=1), False),))
    async with menu_scene.application() as driver:
        await driver.send('/stats')
        await driver.click('client_stats:periods:')
        callback, message_id = driver.button('client_stats:all:')
        data = driver.app.user_data[CLIENT_ID][c.UD_CLIENT_STATISTICS]
        before = data.copy()
        for action in ('m12', 'today', 'meetings'):
            await driver.send(data=callback.replace(':all:', f':{action}:'), message_id=message_id)
            assert 'устарел' in driver.request.calls[-1]['parameters']['text']
            assert data == before
        await driver.click('client_stats:all:')
        assert data['phase'] == 'report'
        loaded.assert_awaited_once()


@pytest.mark.asyncio
async def test_only_no_show_is_not_reported_as_empty_or_confirmed_attendance(menu_scene, loaded):
    start = NOW - timedelta(days=2)
    loaded.return_value = history.History(CLIENT_ID, NOW, start.date(), (
        history.Occurrence(start, start + timedelta(hours=1), True),))
    async with menu_scene.application() as driver:
        await driver.send('/stats')
        text = output(driver)['text']
        assert 'Записей в календаре: 1' in text and 'Из них отмечено пропусков: 1' in text
        assert 'не подтверждает посещение' in text and 'встреч нет' not in text
        assert 'Первая запись' not in text and 'Последняя запись' not in text
