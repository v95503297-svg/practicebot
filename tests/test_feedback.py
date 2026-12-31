"""Opt-in feedback: private delivery, truthful outcomes, routing and stale buttons."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import Update, User
from telegram.error import BadRequest, Forbidden, TimedOut
from telegram.ext import Application

from appointment_bot import bot_keyboards, texts
from appointment_bot.access_control import UserAccessRepository, build_access_handler
from appointment_bot.config import settings
from appointment_bot.database import Database
from appointment_bot.handlers import common_utils, feedback_handlers as handlers
from appointment_bot.handlers import therapist_handlers
from appointment_bot.handlers import constants as c
from appointment_bot.handlers.states import State
from appointment_bot.main import build_conversation_handler


@pytest.fixture
def scene(mocker):
    clock = {'now': 1000}
    mocker.patch.object(handlers, 'time', SimpleNamespace(monotonic=lambda: clock['now']))
    user = SimpleNamespace(id=2222, full_name='Анна <тест>', username='test_client')
    message = SimpleNamespace(text='/feedback', reply_text=AsyncMock())
    update = SimpleNamespace(effective_user=user, effective_chat=SimpleNamespace(id=user.id, type='private'),
                             effective_message=message, message=message, callback_query=None)
    context = SimpleNamespace(user_data={}, bot_data={}, bot=SimpleNamespace(send_message=AsyncMock()))
    return SimpleNamespace(update=update, message=message, context=context, clock=clock)


def incoming(s, text):
    s.message.text = text
    s.update.message = s.update.effective_message = s.message
    s.update.callback_query = None


def callback(s, action='send', token=None, data=None):
    if data is None:
        token = token or s.context.user_data[c.UD_FEEDBACK]['token']
        data = f'feedback:{action}:{token}'
    s.update.message = None
    s.update.callback_query = SimpleNamespace(data=data, answer=AsyncMock(), edit_message_reply_markup=AsyncMock())
    return s.update.callback_query


async def preview(s, text='Мне удобно записываться через бота.'):
    assert await handlers.start_feedback(s.update, s.context) is State.FEEDBACK_INPUT
    incoming(s, text)
    assert await handlers.receive_feedback(s.update, s.context) is State.FEEDBACK_CONFIRM
    return s.context.user_data[c.UD_FEEDBACK]['token']


def deliveries(s):
    return [call for call in s.context.bot.send_message.await_args_list
            if call.kwargs.get('text', '').startswith('✉️ Обратная связь от клиента')]


def assert_main_menu(s):
    last = s.context.bot.send_message.await_args
    assert last.kwargs['reply_markup'] == bot_keyboards.main_menu_keyboard(s.update.effective_user.id)
    assert c.UD_FEEDBACK not in s.context.user_data


@pytest.mark.asyncio
async def test_contact_submenu_does_not_send_feedback_and_back_restores_menu(scene):
    s = scene
    assert await handlers.show_contact_menu(s.update, s.context) is State.CONTACT_MENU
    rows = s.message.reply_text.await_args.kwargs['reply_markup'].keyboard
    assert [[button.text for button in row] for row in rows] == [[texts.FEEDBACK_TEXT], [texts.BACK_BUTTON_TEXT]]
    contact_card = s.message.reply_text.await_args
    assert texts.BOT_CONTACT_MESSAGE_FINAL in contact_card.args[0]
    assert "Telegram-канал" not in contact_card.args[0]
    assert contact_card.kwargs['disable_web_page_preview'] is True
    assert s.message.reply_text.await_count == 1
    incoming(s, texts.BACK_BUTTON_TEXT)
    assert await handlers.contact_choice(s.update, s.context) is State.THERAPIST_CONTACT_MENU
    assert await therapist_handlers.menu_choice(s.update, s.context) is State.CHOOSING
    assert_main_menu(s)
    assert not deliveries(s)


@pytest.mark.asyncio
async def test_explicit_preview_before_single_private_plaintext_delivery(scene):
    s = scene
    body = '<b>Пожелание</b> & https://example.invalid/private'
    await preview(s, body)
    assert not deliveries(s)
    assert 'не анонимное' in s.message.reply_text.await_args_list[0].args[0]
    preview_args = s.message.reply_text.await_args
    envelope = s.context.user_data[c.UD_FEEDBACK]['body']
    assert envelope in preview_args.args[0]
    assert preview_args.kwargs['parse_mode'] is None and preview_args.kwargs['protect_content']
    callback(s)
    assert await handlers.confirm_feedback(s.update, s.context) is State.CHOOSING
    assert len(deliveries(s)) == 1
    sent = deliveries(s)[0].kwargs
    assert sent['text'] == envelope and body in envelope
    assert sent['chat_id'] == settings.NOTIFY_USER_ID
    assert sent['parse_mode'] is None and sent['protect_content'] and sent['disable_web_page_preview']
    assert sent['reply_markup'].inline_keyboard[0][0].url == 'tg://user?id=2222'
    assert_main_menu(s)


@pytest.mark.asyncio
@pytest.mark.parametrize('text', ['', '   ', None, 'a' * 2001, '😀' * 1001])
async def test_empty_nontext_and_oversized_messages_never_reach_confirmation(scene, text):
    s = scene
    await handlers.start_feedback(s.update, s.context)
    incoming(s, text)
    assert await handlers.receive_feedback(s.update, s.context) is State.FEEDBACK_INPUT
    assert 'body' not in s.context.user_data[c.UD_FEEDBACK]
    assert not deliveries(s)


@pytest.mark.asyncio
async def test_emoji_limit_has_room_for_envelope_and_no_username_is_supported(scene):
    s = scene
    s.update.effective_user.username = None
    await preview(s, '😀' * 1000)
    assert len(s.message.reply_text.await_args.args[0].encode('utf-16-le')) // 2 < 4096
    assert 'username не указан' in s.context.user_data[c.UD_FEEDBACK]['body']


@pytest.mark.asyncio
async def test_simultaneous_duplicate_confirmation_sends_once(scene):
    s = scene
    await preview(s)
    callback(s)
    await asyncio.gather(handlers.confirm_feedback(s.update, s.context), handlers.confirm_feedback(s.update, s.context))
    assert len(deliveries(s)) == 1
    assert c.UD_FEEDBACK not in s.context.user_data


@pytest.mark.asyncio
@pytest.mark.parametrize('action', ['cancel', 'edit'])
async def test_cancel_or_edit_invalidates_previous_send_button(scene, action):
    s = scene
    old_token = await preview(s)
    callback(s, action)
    expected = State.FEEDBACK_INPUT if action == 'edit' else State.CHOOSING
    assert await handlers.confirm_feedback(s.update, s.context) is expected
    callback(s, token=old_token)
    assert await handlers.confirm_feedback(s.update, s.context) is expected
    assert not deliveries(s)
    if action == 'edit':
        assert 'body' not in s.context.user_data[c.UD_FEEDBACK]
    else:
        assert_main_menu(s)


@pytest.mark.asyncio
async def test_replacement_text_invalidates_old_token_but_keeps_new_preview(scene):
    s = scene
    old = await preview(s, 'Старый текст')
    incoming(s, 'Новый текст')
    await handlers.receive_feedback(s.update, s.context)
    current = s.context.user_data[c.UD_FEEDBACK]['token']
    assert old != current
    callback(s, token=old)
    assert await handlers.confirm_feedback(s.update, s.context) is State.FEEDBACK_CONFIRM
    assert not deliveries(s) and s.context.user_data[c.UD_FEEDBACK]['token'] == current
    callback(s, token=current)
    await handlers.confirm_feedback(s.update, s.context)
    assert 'Новый текст' in deliveries(s)[0].kwargs['text']
    assert 'Старый текст' not in deliveries(s)[0].kwargs['text']


@pytest.mark.asyncio
@pytest.mark.parametrize('data', ['feedback:send:00000000', 'feedback:send:🦊', 'feedback:delete:12345678',
                                  'feedback:send:', 'feedback:send:12345678:extra', object()])
async def test_forged_buttons_are_rejected_without_discarding_current_preview(scene, data):
    s = scene
    await preview(s)
    callback(s, data=data)
    assert await handlers.confirm_feedback(s.update, s.context) is State.FEEDBACK_CONFIRM
    assert not deliveries(s) and s.context.user_data[c.UD_FEEDBACK]['body']


@pytest.mark.asyncio
@pytest.mark.parametrize('reason', ['timeout', 'restart', 'other_user'])
async def test_expired_lost_or_foreign_drafts_cannot_send(scene, reason):
    s = scene
    token = await preview(s)
    if reason == 'timeout':
        s.clock['now'] += handlers.DRAFT_TTL
    elif reason == 'restart':
        s.context.user_data.clear()
    else:
        s.context.user_data[c.UD_FEEDBACK]['sender'] = 9999
    callback(s, token=token)
    assert await handlers.confirm_feedback(s.update, s.context) is State.CHOOSING
    assert not deliveries(s)
    assert_main_menu(s)


@pytest.mark.asyncio
@pytest.mark.parametrize('handler', ['show_contact_menu', 'start_feedback', 'receive_feedback', 'confirm_feedback'])
async def test_group_cannot_access_feedback_or_erase_private_draft(scene, handler):
    s = scene
    await preview(s)
    if handler == 'confirm_feedback':
        callback(s)
    saved = dict(s.context.user_data[c.UD_FEEDBACK])
    s.update.effective_chat = SimpleNamespace(id=-100, type='supergroup')
    assert await getattr(handlers, handler)(s.update, s.context) is None
    assert not deliveries(s) and s.context.user_data[c.UD_FEEDBACK] == saved


@pytest.mark.asyncio
@pytest.mark.parametrize('error_type', [TimedOut, Forbidden, BadRequest])
async def test_failed_delivery_is_not_reported_as_success_or_retried_and_content_is_not_logged(scene, error_type, caplog):
    s = scene
    token = await preview(s, 'PRIVATE-FEEDBACK')
    async def send(**kwargs):
        if kwargs.get('chat_id') == settings.NOTIFY_USER_ID:
            raise error_type('PRIVATE-EXCEPTION')
    s.context.bot.send_message.side_effect = send
    callback(s)
    await handlers.confirm_feedback(s.update, s.context)
    assert s.context.bot.send_message.await_args.kwargs['text'] == handlers.UNCERTAIN
    callback(s, token=token)
    await handlers.confirm_feedback(s.update, s.context)
    assert len(deliveries(s)) == 1
    assert 'PRIVATE-FEEDBACK' not in caplog.text and 'PRIVATE-EXCEPTION' not in caplog.text
    assert_main_menu(s)


@pytest.mark.asyncio
async def test_cooldown_survives_menu_and_start_but_expires(scene):
    s = scene
    await preview(s)
    callback(s)
    await handlers.confirm_feedback(s.update, s.context)
    common_utils.clear_user_conversation_data(s.context, full_clear=True)
    incoming(s, '/feedback')
    assert await handlers.start_feedback(s.update, s.context) is State.CHOOSING
    s.clock['now'] += handlers.COOLDOWN
    assert await handlers.start_feedback(s.update, s.context) is State.FEEDBACK_INPUT


@pytest.mark.asyncio
async def test_recipient_must_remain_the_same_authorized_admin(scene, monkeypatch):
    s = scene
    await preview(s)
    monkeypatch.setattr(settings, 'NOTIFY_USER_ID', 98765)
    callback(s)
    assert await handlers.confirm_feedback(s.update, s.context) is State.CHOOSING
    assert not deliveries(s)
    assert s.context.bot.send_message.await_args.kwargs['text'] == handlers.UNAVAILABLE
    incoming(s, '/feedback')
    assert await handlers.start_feedback(s.update, s.context) is State.CHOOSING
    assert c.UD_FEEDBACK not in s.context.user_data


@pytest.mark.asyncio
async def test_old_callback_answer_or_keyboard_edit_failure_does_not_duplicate_delivery(scene):
    s = scene
    await preview(s)
    query = callback(s)
    query.answer.side_effect = BadRequest('expired callback')
    query.edit_message_reply_markup.side_effect = BadRequest('expired message')
    await handlers.confirm_feedback(s.update, s.context)
    assert len(deliveries(s)) == 1
    assert_main_menu(s)


@pytest.mark.asyncio
async def test_preview_failure_discards_draft_without_delivery_or_private_logs(scene, caplog):
    s = scene
    await handlers.start_feedback(s.update, s.context)
    incoming(s, 'PRIVATE-DRAFT')
    s.message.reply_text.side_effect = TimedOut('PRIVATE-ERROR')
    assert await handlers.receive_feedback(s.update, s.context) is State.CHOOSING
    assert not deliveries(s)
    assert_main_menu(s)
    assert 'PRIVATE-DRAFT' not in caplog.text and 'PRIVATE-ERROR' not in caplog.text


def message_update(bot, text, user_id=2222):
    message = {'message_id': 1, 'date': 1, 'text': text,
               'chat': {'id': user_id, 'type': 'private'},
               'from': {'id': user_id, 'is_bot': False, 'first_name': 'Анна'}}
    if text.startswith('/'):
        message['entities'] = [{'type': 'bot_command', 'offset': 0, 'length': len(text)}]
    return Update.de_json({'update_id': 1, 'message': message}, bot)


def test_feedback_and_contact_entries_recover_from_every_state():
    conversation = build_conversation_handler()
    bot = SimpleNamespace(username='unit_test_bot')
    for state in (None, *State):
        conversation._conversations[(2222, 2222)] = state
        for label, expected in [('/feedback', handlers.start_feedback), (texts.FEEDBACK_TEXT, handlers.start_feedback),
                                (texts.LEGACY_FEEDBACK_TEXT, handlers.start_feedback),
                                (texts.CONTACT_MENU_TEXT, therapist_handlers.show_therapist_contact_menu),
                                (texts.CONTACT_DETAILS_TEXT, handlers.show_contact_menu),
                                (texts.LEGACY_CONTACT_MENU_TEXT, handlers.show_contact_menu),
                                (texts.BOT_CONTACT_BUTTON_TEXT_FINAL, handlers.show_contact_menu)]:
            assert conversation.check_update(message_update(bot, label))[2].callback is expected


@pytest.mark.asyncio
@pytest.mark.parametrize('exit_action', ['send', 'cancel', 'restart', 'back'])
@pytest.mark.parametrize('user_id', [2222, settings.ADMIN_IDS[0]])
async def test_real_conversation_feedback_roundtrip_and_stale_confirmation(exit_action, user_id):
    bot = SimpleNamespace(username='unit_test_bot', send_message=AsyncMock(),
                          answer_callback_query=AsyncMock(), edit_message_reply_markup=AsyncMock())
    app = SimpleNamespace(bot=bot)
    context = SimpleNamespace(bot=bot, user_data={c.UD_NAME: 'Анна'}, application=app)
    conversation = build_conversation_handler()
    async def drive(text=None, data=None):
        if data is None:
            update = message_update(bot, text, user_id)
        else:
            user = {'id': user_id, 'first_name': 'Анна', 'is_bot': False}
            update = Update.de_json({'update_id': 1, 'callback_query': {
                'id': 'test', 'from': user, 'chat_instance': 'test', 'data': data,
                'message': {'message_id': 2, 'date': 1, 'chat': {'id': user_id, 'type': 'private'}}}}, bot)
        check = conversation.check_update(update)
        assert check is not None
        await conversation.handle_update(update, app, check, context)
    await drive(text=texts.CONTACT_MENU_TEXT)
    assert conversation._conversations[(user_id, user_id)] is State.THERAPIST_CONTACT_MENU
    await drive(text=texts.CONTACT_DETAILS_TEXT)
    assert conversation._conversations[(user_id, user_id)] is State.CONTACT_MENU
    await drive(text=texts.FEEDBACK_TEXT)
    await drive(text='Моё пожелание')
    token = context.user_data[c.UD_FEEDBACK]['token']
    if exit_action == 'restart':
        await drive(text='/start')
    elif exit_action == 'back':
        await drive(text=texts.BACK_BUTTON_TEXT)
        assert conversation._conversations[(user_id, user_id)] is State.CONTACT_MENU
        await drive(text=texts.BACK_BUTTON_TEXT)
        assert conversation._conversations[(user_id, user_id)] is State.THERAPIST_CONTACT_MENU
        await drive(text=texts.BACK_BUTTON_TEXT)
    else:
        await drive(data=f'feedback:{exit_action}:{token}')
    await drive(data=f'feedback:send:{token}')
    sent = [call for call in bot.send_message.await_args_list
            if call.kwargs.get('text', '').startswith('✉️ Обратная связь от клиента')]
    assert len(sent) == (1 if exit_action == 'send' else 0)
    assert conversation._conversations[(user_id, user_id)] is State.CHOOSING
    assert c.UD_FEEDBACK not in context.user_data
    assert bot.send_message.await_args.kwargs['reply_markup'] == bot_keyboards.main_menu_keyboard(user_id)


@pytest.mark.asyncio
@pytest.mark.parametrize('kind', ['command', 'confirmation'])
async def test_real_application_access_guard_blocks_feedback(scene, tmp_path, mocker, kind):
    db = Database(f"sqlite:///{(tmp_path / 'feedback.sqlite3').as_posix()}")
    db.migrate()
    try:
        with db.get_session() as session:
            UserAccessRepository(session).set_blocked(2222, True, expected=False, actor=settings.ADMIN_IDS[0])
        app = Application.builder().token('123:unit-test-token').job_queue(None).build()
        app._initialized = True
        app.bot._bot_user = User(123, 'Бот', is_bot=True, username='unit_test_bot')
        send = mocker.patch.object(type(app.bot), 'send_message', new_callable=AsyncMock)
        answer = mocker.patch.object(type(app.bot), 'answer_callback_query', new_callable=AsyncMock)
        app.add_handler(build_access_handler(db), group=-100)
        app.add_handler(build_conversation_handler())
        if kind == 'command':
            for text in ('/feedback', texts.FEEDBACK_TEXT):
                await app.process_update(message_update(app.bot, text))
        else:
            # A once-valid draft must not bypass a block imposed before confirmation.
            await preview(scene)
            app.user_data[2222].update(scene.context.user_data)
            token = app.user_data[2222][c.UD_FEEDBACK]['token']
            user = {'id': 2222, 'first_name': 'Анна', 'is_bot': False}
            update = Update.de_json({'update_id': 1, 'callback_query': {
                'id': 'test', 'from': user, 'chat_instance': 'test', 'data': f'feedback:send:{token}',
                'message': {'message_id': 2, 'date': 1, 'chat': {'id': 2222, 'type': 'private'}}}}, app.bot)
            await app.process_update(update)
            answer.assert_awaited_once()
            send.assert_not_awaited()
        assert c.UD_FEEDBACK not in app.user_data[2222]
        assert all(call.kwargs['chat_id'] == 2222 for call in send.await_args_list)
        assert all('ограничен' in call.kwargs['text'] for call in send.await_args_list)
    finally:
        db.engine.dispose()
