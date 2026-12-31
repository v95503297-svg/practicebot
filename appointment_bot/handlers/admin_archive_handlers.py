"""Archive is a reversible list filter, never cancellation or loss of bot access."""

import hmac
import re
import secrets
import time

from sqlalchemy.exc import SQLAlchemyError
from telegram import InlineKeyboardButton as Button, InlineKeyboardMarkup
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler, MessageHandler, filters

from ..client_archive import ClientArchiveService, ArchiveRejected
from ..admin_booking import AdminBookingRejected
from ..google_calendar_client import CalendarServiceError
from ..repositories import DatabaseOperationError
from . import admin_clients_handlers as clients, admin_panel_handlers as panel, common_utils, constants as c
from .states import State

CALLBACK_PATTERN = r"^admin_archive:"
ERRORS = (ArchiveRejected, DatabaseOperationError, CalendarServiceError, SQLAlchemyError)


def _service(context):
    return ClientArchiveService(context.bot_data["db"])


async def _render(update, context, data, text, *, stage, actions=()):
    token = secrets.token_hex(8)
    actions = [*actions, ("card", "⬅️ К карточке клиента"),
               ("list", "⬅️ К встречам дня" if data.get("return_schedule") else "⬅️ К списку")]
    context.user_data[c.UD_ADMIN_CLIENT_ARCHIVE] = {
        **data, "token": token, "expires": time.monotonic() + 600,
        "stage": stage, "actions": frozenset(action for action, _ in actions),
    }
    rows = [[Button(label, callback_data=f"admin_archive:{action}:{token}")] for action, label in actions]
    markup = InlineKeyboardMarkup(rows)
    try:
        await clients._edit_list(update.callback_query, text, markup)
    except TelegramError:
        await update.effective_message.reply_text(text, reply_markup=markup, parse_mode=None, protect_content=True)
    return State.ADMIN_CLIENT_ARCHIVE


async def _confirm(update, context, data, preview, *, notice=""):
    if preview.snapshot.archived:
        return await _render(update, context, data, "Клиент уже находится в архиве.", stage="done")
    text = ("📁 Перенести клиента в архив?\n\n"
            + clients._short_field(preview.snapshot.name, 100, "Без имени")
            + f"\nВстреч через бота в ближайшие {preview.window_days} дней: {len(preview.meetings)}.\n"
            + ("⚠️ Есть регулярное расписание — архив его не отключает.\n" if preview.snapshot.rule is not None
               else "Регулярной записи нет.\n")
            + "\nАрхив скрывает профиль из активного списка и поиска. Встречи, напоминания, рассылки "
            "и доступ к боту не меняются. Клиент не получит уведомление. "
            "Возврат — вручную из архива или автоматически при новой записи.")
    if preview.meetings:
        text += "\n\n⚠️ Существующие встречи остаются в календаре."
    if notice:
        text += "\n\n" + notice
    return await _render(update, context, {**data, "preview": preview}, text,
                         stage="confirm", actions=[("confirm", "Да, перенести в архив")])


async def _read_error(update, context, data):
    return await _render(update, context, data,
        "Не удалось проверить клиента и встречи. Архивирование не выполнено. "
        "Недоступный календарь не означает отсутствия записей.",
        stage="error", actions=[("retry", "Повторить проверку")])


async def _load_preview(update, context, data, *, expected_client=None):
    working = {**data, "stage": "checking"}
    working.pop("token", None)
    context.user_data[c.UD_ADMIN_CLIENT_ARCHIVE] = working
    try:
        preview = await _service(context).preview(update.effective_user.id, data["client_id"])
    except ERRORS:
        if context.user_data.get(c.UD_ADMIN_CLIENT_ARCHIVE) is not working:
            return None
        return await _read_error(update, context, working)
    if context.user_data.get(c.UD_ADMIN_CLIENT_ARCHIVE) is not working:
        return None
    if expected_client is not None and tuple(expected_client.get(key) for key in (
            "chat_id", "name", "telegram_contact", "reminder_hours")) != preview.snapshot.profile[:4]:
        return await _render(update, context, working,
            "Профиль клиента изменился. Откройте карточку заново перед действием.", stage="error")
    return await _confirm(update, context, working, preview)


async def begin_for_client(update, context, client, *, archived, expected_version=None, return_page=0,
                           return_query=None, return_archived=False, return_schedule=None):
    if not await panel.authorize(update):
        return None
    common_utils.clear_user_conversation_data(context)
    context.user_data[c.UD_ADMIN_SECTION] = "clients"
    data = {"client_id": client["chat_id"], "return_page": return_page,
            "return_query": return_query, "return_archived": return_archived, "return_schedule": return_schedule}
    if archived:
        return await _load_preview(update, context, data, expected_client=client)
    # Restore is one explicit click; no Calendar writes or appointment changes.
    try:
        if expected_version is None:
            raise ArchiveRejected("Откройте карточку заново.")
        service = _service(context)
        snapshot = service.snapshot(update.effective_user.id, client["chat_id"])
        # Bind the action to the archive version shown on the card, not a fresh
        # version that could belong to a re-archived or re-created profile.
        if not snapshot.archived or snapshot.version != expected_version:
            raise ArchiveRejected("Состояние архива изменилось.")
        if snapshot.profile[:4] != tuple(client.get(key) for key in (
                "chat_id", "name", "telegram_contact", "reminder_hours")):
            raise ArchiveRejected("Профиль изменился.")
        service.set_archived(update.effective_user.id, snapshot, False)
    except ArchiveRejected:
        return await _render(update, context, data,
            "Карточка устарела. Клиент не восстановлен. Откройте карточку заново и проверьте его статус.", stage="error")
    except ERRORS:
        return await _render(update, context, data,
            "Не удалось подтвердить восстановление. Проверьте карточку клиента перед новой попыткой.", stage="error")
    return await _render(update, context, data,
        "✅ Клиент в активном списке. Встречи, регулярное расписание и настройки сохранены.", stage="done")


async def callback(update, context):
    if not await panel.authorize(update):
        return None
    query = update.callback_query
    parts = (query.data or "").split(":") if query else []
    data = context.user_data.get(c.UD_ADMIN_CLIENT_ARCHIVE)
    if (not query or not query.message or len(parts) != 3 or parts[0] != "admin_archive" or not isinstance(data, dict)
            or not re.fullmatch(r"[0-9a-f]{16}", parts[2])
            or not isinstance(data.get("token"), str) or not hmac.compare_digest(data["token"], parts[2])
            or data.get("expires", 0) <= time.monotonic() or parts[1] not in data.get("actions", ())):
        if query:
            await query.answer("Кнопка устарела. Откройте карточку клиента заново.", show_alert=True)
        return None
    action = parts[1]
    data.pop("token")  # Consume before any await, including answering Telegram.
    await common_utils.answer_callback_safely(query)
    if context.user_data.get(c.UD_ADMIN_CLIENT_ARCHIVE) is not data:
        return None
    if action == "list":
        if data.get("return_schedule"):
            from .admin_week_handlers import show_day
            route = data["return_schedule"]
            return await show_day(update, context, route["day"], page=route["page"], direct=route["direct"])
        text, markup = clients._load_page(context.bot_data["db"], data["return_page"], context,
            name_query=data.get("return_query"), archived=data.get("return_archived", False))
        await clients._edit_list(query, text, markup)
        return State.ADMIN_PANEL
    if action == "card":
        from .admin_client_card_handlers import begin_for_client as begin_card
        try:
            return await begin_card(update, context, {"chat_id": data["client_id"]},
                return_page=data["return_page"], return_query=data.get("return_query"),
                return_archived=data.get("return_archived", False), return_schedule=data.get("return_schedule"))
        except (AdminBookingRejected, *ERRORS):
            return await _render(update, context, data,
                "Карточка недоступна: профиль мог быть удалён или изменён. Откройте клиентскую базу заново.", stage="error")
    if action == "retry":
        return await _load_preview(update, context, data)
    if action != "confirm" or data.get("stage") != "confirm":
        return None
    data["stage"] = "checking"
    try:
        service = _service(context)
        current = await service.preview(update.effective_user.id, data["client_id"])
    except ERRORS:
        if context.user_data.get(c.UD_ADMIN_CLIENT_ARCHIVE) is not data:
            return None
        return await _read_error(update, context, data)
    if context.user_data.get(c.UD_ADMIN_CLIENT_ARCHIVE) is not data:
        return None
    if current != data["preview"]:
        return await _confirm(update, context, data, current,
            notice="Данные изменились после просмотра. Проверьте новый состав встреч и подтвердите ещё раз.")
    try:
        service.set_archived(update.effective_user.id, current.snapshot, True)
    except ERRORS:
        return await _render(update, context, data,
            "Не удалось подтвердить архивирование. Откройте карточку и проверьте статус перед повтором.", stage="error")
    return await _render(update, context, data,
        "✅ Клиент перенесён в архив. Встречи и регулярное расписание сохранены. "
        "Клиент по-прежнему может пользоваться ботом.", stage="done")


def entry_handlers():
    return [CallbackQueryHandler(callback, pattern=CALLBACK_PATTERN)]


def state_handlers():
    return {State.ADMIN_CLIENT_ARCHIVE: [CommandHandler("cancel", panel.return_to_section),
        MessageHandler(filters.TEXT & ~filters.COMMAND, panel.return_to_section)]}
