"""Offline acceptance checks for the English distribution."""
import datetime as dt
import json
from pathlib import Path
import re
import shutil

import pytest
from telegram_fixture import menu_scene, State, CLIENT_ID, c
from appointment_bot import bot_keyboards, google_calendar_services as calendar, texts, practice
from appointment_bot.client_timezones import normalize_timezone
from appointment_bot.waitlist_time import parse_time_window
from appointment_bot.reminder_settings import format_reminders
from appointment_bot.config import settings
from appointment_bot.services import AppointmentOwnershipError
from appointment_bot.therapist_digest_reports import _name

ROOT = Path(__file__).resolve().parents[1]
CYRILLIC = re.compile('[А-Яа-яЁё]')


def test_english_setup_and_labels(tmp_path):
    shutil.copyfile(ROOT / 'practice.example.toml', tmp_path / 'practice.toml')
    profile = practice.read_public(tmp_path, preview=True)
    assert profile['timezone'] == 'Etc/UTC'
    assert profile['slot_title'] == settings.FREE_SLOT_SUMMARY == 'Available'
    assert not CYRILLIC.search(' '.join(practice.pages(profile).values()))
    assert texts.BOOK_SESSION_TEXT == '✍️ Book a session'
    assert texts.SINGLE_BOOKING_TEXT == '📅 Single appointment'
    assert texts.ADMIN_MENU_TEXT == '🛠 Admin dashboard'
    assert texts.PROFILE_MENU_TEXT == '👤 My profile'
    labels = [s for k, s in vars(texts).items() if k.endswith('_TEXT') and isinstance(s, str)]
    assert not CYRILLIC.search(' '.join(labels))


def test_english_admin_and_client_buttons():
    def menu(user):
        return [button.text for row in bot_keyboards.main_menu_keyboard(user).keyboard for button in row]
    owner = menu(settings.ADMIN_IDS[0])
    assert '🛠 Admin dashboard' in owner
    assert '🛠 Admin dashboard' not in menu(CLIENT_ID)
    assert len(set(owner)) == len(owner)
    assert not CYRILLIC.search(' '.join(owner))


def test_english_schedule_and_reminder_inputs():
    assert normalize_timezone('London') == 'Europe/London'
    assert normalize_timezone('New York') == 'America/New_York'
    assert parse_time_window('from 9:15 to 12:30') == (555, 750)
    assert parse_time_window('from 20 to 10') is None
    assert format_reminders(3, 0.25) == '3 h before and 15 min before'
    labels = [button.text for row in bot_keyboards.reminder_hours_keyboard(1, 'example').inline_keyboard
              for button in row]
    assert '1 h before' in labels and '24 h before' in labels


@pytest.mark.asyncio
async def test_reminder_navigation(menu_scene):
    async with menu_scene.application() as driver:
        await driver.send(text='🔔 Reminders')
        assert driver.state is State.SETTING_REMINDER
        token = driver.app.user_data[CLIENT_ID][c.UD_REMINDER_SETTINGS]["token"]
        await driver.click(f"reminder:{token}:back")
        assert driver.state is State.EDIT_INFO_MENU
        await driver.send(data="set_reminder:back")
        driver.assert_main_menu()
        await driver.send(text=texts.CONTACT_MENU_TEXT)
        assert driver.state is State.THERAPIST_CONTACT_MENU
        assert not CYRILLIC.search(json.dumps(driver.request.calls, ensure_ascii=False))


@pytest.mark.asyncio
async def test_english_menus_and_preview(menu_scene):
    async with menu_scene.application() as driver:
        await driver.send(text='✍️ Book a session')
        assert driver.state is State.BOOKING_MENU
        await driver.send(text='🔄 Recurring booking')
        assert driver.state is State.MANAGE_SUBSCRIPTION
        await driver.send(text=texts.BACK_BUTTON_TEXT)
        await driver.send(text=texts.BACK_BUTTON_TEXT)
        driver.assert_main_menu()
        await driver.send(text='✍️ Book a session')
        await driver.send(text='📅 Single appointment')
        assert driver.state is State.DATE
        await driver.click(f'select_date:{menu_scene.day}')
        assert driver.state is State.TIME
        await driver.click('select_time:12:00')
        assert driver.state is State.CONFIRMING_BOOKING
        driver.button('booking_confirm:')
        rendered = json.dumps([call['parameters'] for call in driver.request.calls], ensure_ascii=False)
        assert not CYRILLIC.search(rendered)
        for label in ['✅ Confirm booking', 'Another date', 'Another time', 'Do not book']:
            assert label in rendered


async def free(event):
    day = dt.datetime.fromisoformat(event['start']['dateTime']).date().isoformat()
    return next(s for s in await calendar.get_free_slots(day) if s['event_id'] == event['id'])


@pytest.mark.asyncio
@pytest.mark.parametrize('name', ['Alex', 'Анна'])
async def test_single_booking_move_and_cancel(booking_scenario, name):
    s = booking_scenario
    first = s.calendar.add_slot('one', days=2)
    dest = s.calendar.add_slot('two', days=4)
    assert await s.booking.book_appointment(101, name, None, await free(first))
    source = await calendar.get_event('one')
    assert source['summary'] == f'Client booked ({name})'
    assert _name(source['summary'], 'bot') == name
    with pytest.raises(AppointmentOwnershipError, match='belongs to another user'):
        await s.booking.cancel_appointment('one', 202, expected_etag=source['etag'])
    assert (await calendar.get_event('one'))['summary'] == source['summary']
    assert (await s.reschedule.start(101, source, await free(dest))).status == 'success'
    assert (await calendar.get_event('one'))['summary'] == 'Available'
    current = await calendar.get_raw_user_appointments(101)
    assert [e['id'] for e in current] == ['two']
    assert await s.booking.cancel_appointment('two', 101, expected_etag=current[0]['etag'])
    assert (await calendar.get_event('two'))['summary'] == 'Available'
    assert not await calendar.get_raw_user_appointments(101)
