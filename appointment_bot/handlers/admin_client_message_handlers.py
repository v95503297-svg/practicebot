"""Private-admin text composer embedded in the versioned client card."""

import secrets

from sqlalchemy.exc import SQLAlchemyError

from .. import client_card, client_messages, texts
from ..admin_booking import AdminBookingRejected
from ..repositories import DatabaseOperationError
from . import admin_panel_handlers as panel, constants as c
from .states import State

DB_ERRORS = (SQLAlchemyError, DatabaseOperationError)


def status_text(result):
    if not result:
        return "Отправка пока не подтверждена."
    status = result["status"]
    if status == "sent":
        return "✅ Сообщение отправлено в Telegram. Это не отметка о прочтении."
    if status in ("pending", "sending"):
        return "⏳ Сообщение в очереди доставки. Бот продолжит отправку автоматически; заново отправлять его не нужно."
    if status == "suppressed":
        return "Дальнейшая отправка прекращена: клиент удалён, заблокирован или отправка отменена."
    if result.get("error_category") == "forbidden":
        return "Не удалось отправить: клиент мог заблокировать бота или его аккаунт недоступен."
    return "⚠️ Отправку не удалось подтвердить. Свяжитесь с клиентом другим способом; автоматические попытки завершены."


async def _render(update, context, phase, text, controls):
    from . import admin_client_card_handlers as cards
    return await cards._render(update, context, phase, text, controls)


async def _error(update, context, text):
    return await _render(update, context, "message_error", text, [("card", "⬅️ К карточке")])


def _current(update, context):
    data = context.user_data[c.UD_ADMIN_CLIENT_CARD]
    found = client_card.check_access(context.bot_data["db"], update.effective_user.id,
                                     data["client"]["chat_id"], data["client"])
    if found["blocked"]:
        raise AdminBookingRejected("Клиент заблокирован. Отправка через бота недоступна.")
    return data


async def _input(update, context):
    data = _current(update, context)
    data.pop("message_key", None)
    data.pop("message_draft_token", None)
    data.pop("message_raw", None)
    name = client_card.short(data["client"]["name"], 80)
    return await _render(update, context, "message_input",
        f"✉️ Написать через бота\n\nКому: {name}\nID: {data['client']['chat_id']}\n\n"
        "Отправьте текст сообщения (до 3000 символов; эмодзи могут занимать два).\n"
        "Затем появится предпросмотр и кнопка подтверждения.\n\n"
        "Клиент получит сообщение от бота с подписью терапевта, а не в личной переписке.",
        [("card", "⬅️ К карточке")])


async def _result(update, context):
    data = context.user_data[c.UD_ADMIN_CLIENT_CARD]
    key = data.get("message_key") or data.get("last_message_key")
    result = client_messages.status(context.bot_data["db"], update.effective_user.id,
                                     data["client"]["chat_id"], key)
    controls = []
    if not result:
        text = "⚠️ Не удалось подтвердить постановку сообщения в очередь. Проверка не отправляет новое сообщение."
        if data.get("message_raw") is not None and data.get("message_draft_token"):
            controls.append(("message_retry", "Повторить постановку в очередь"))
    else:
        text = status_text(result)
        # The durable outbox now owns the message; remove its transient duplicate.
        data.pop("message_raw", None)
        data.pop("message_draft_token", None)
    if not result or result["status"] in ("pending", "sending"):
        controls.append(("message_status", "Проверить отправку"))
    controls.append(("card", "⬅️ К карточке"))
    return await _render(update, context, "message_result", text, controls)


async def _send(update, context):
    data = _current(update, context)
    token, raw = data.get("message_draft_token"), data.get("message_raw")
    if not isinstance(token, str) or not isinstance(raw, str):
        raise client_messages.ClientMessageRejected("Черновик устарел. Откройте карточку заново.")
    client_id, admin_id = data["client"]["chat_id"], update.effective_user.id
    # Record the SAME idempotency key before committing; an uncertain commit must
    # not mint another key. Repeated callbacks have already lost their UI token.
    key = f"admin_message:{admin_id}:{client_id}:{token}"
    data.update(message_key=key, last_message_key=key, phase="message_sending")
    try:
        client_messages.enqueue(context.bot_data["db"], context.bot_data["notifications"],
                                 admin_id, client_id, data["client"], token, raw)
    except DB_ERRORS:
        return await _render(update, context, "message_result",
            "⚠️ Постановка в очередь пока не подтверждена. Сначала проверьте отправку; не создавайте другое сообщение с тем же текстом.",
            [("message_status", "Проверить отправку"), ("card", "⬅️ К карточке")])
    data.pop("message_raw", None)
    data.pop("message_draft_token", None)
    try:
        await context.bot_data["notifications"].deliver(context.bot, key=key)
    except Exception:
        # A DB/transport acknowledgement may be uncertain. Do not print the
        # exception/body, report failure, or recreate the persisted message.
        pass
    # A concurrent navigation must not reopen a discarded compose screen.
    if context.user_data.get(c.UD_ADMIN_CLIENT_CARD) is not data or data.get("message_key") != key:
        return None
    return await _result(update, context)


async def callback_action(update, context, action):
    """Called only after the card's private-admin and one-use token guards."""
    data = context.user_data[c.UD_ADMIN_CLIENT_CARD]
    try:
        if action == "message" or (action == "message_edit" and data["phase"] == "message_confirm"):
            return await _input(update, context)
        if action == "message_send" and data["phase"] == "message_confirm":
            return await _send(update, context)
        if action == "message_retry" and data["phase"] == "message_result":
            return await _send(update, context)
        if action == "message_status" and data["phase"] in ("message_result", "card"):
            return await _result(update, context)
        return await _error(update, context, "Кнопка устарела. Откройте карточку заново.")
    except (AdminBookingRejected, client_messages.ClientMessageRejected) as error:
        return await _error(update, context, str(error))
    except DB_ERRORS:
        return await _error(update, context,
            "Не удалось проверить состояние сообщения. Не повторяйте отправку; откройте карточку немного позже.")


async def receive(update, context):
    if not await panel.authorize(update):
        return None
    data = context.user_data.get(c.UD_ADMIN_CLIENT_CARD)
    if not isinstance(data, dict) or data.get("phase") != "message_input":
        return await panel.return_to_section(update, context)
    if update.message is None:
        return State.ADMIN_CLIENT_CARD
    from . import admin_client_card_handlers as cards
    if not cards._valid(data, data.get("token")):
        return await _error(update, context, "Время ввода истекло. Откройте карточку заново.")
    if update.message.text in (texts.BACK_BUTTON_TEXT, texts.CANCEL_ACTION_TEXT):
        return await cancel(update, context)
    try:
        _current(update, context)
        body = client_messages.format_message(update.message.text)
    except client_messages.ClientMessageRejected as error:
        await update.message.reply_text(str(error), parse_mode=None, protect_content=True)
        return State.ADMIN_CLIENT_CARD
    except (AdminBookingRejected, *DB_ERRORS):
        return await _error(update, context, "Карточка изменилась или временно недоступна. Сообщение не отправлено.")
    data.update(message_raw=update.message.text, message_draft_token=secrets.token_hex(16))
    return await _render(update, context, "message_confirm",
        f"✉️ Проверка сообщения\n\nКому: {client_card.short(data['client']['name'], 80)}\n"
        f"ID: {data['client']['chat_id']}\n\nКлиент получит:\n\n{body}",
        [("message_send", "✅ Отправить клиенту"), ("message_edit", "✏️ Изменить текст"),
         ("card", "⬅️ К карточке")])


async def cancel(update, context):
    if not await panel.authorize(update):
        return None
    data = context.user_data.get(c.UD_ADMIN_CLIENT_CARD)
    if not isinstance(data, dict) or not str(data.get("phase", "")).startswith("message_"):
        return await panel.return_to_section(update, context)
    from . import admin_client_card_handlers as cards
    try:
        return await cards._show_card(update, context, refresh_client=True)
    except (AdminBookingRejected, *DB_ERRORS):
        return await _error(update, context, "Не удалось открыть карточку. Вернитесь в клиентскую базу через /clients.")
