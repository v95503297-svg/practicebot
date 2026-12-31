"""Private, confirmation-based administration of a client's session link."""

from copy import deepcopy
import hmac
import re
import secrets
import time

from sqlalchemy.exc import SQLAlchemyError
from telegram import InlineKeyboardButton as Button, InlineKeyboardMarkup
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler, MessageHandler, filters

from ..admin_booking import AdminBookingRejected
from ..repositories import DatabaseOperationError
from ..session_links import SessionLinkRejected
from . import admin_panel_handlers as panel, common_utils, constants as c
from .states import State

CALLBACK_PATTERN = r"^admin_link:"
TTL = 600
_SAFE_ERROR = "Не удалось выполнить действие. Обновите сведения о клиенте и проверьте ссылку."
_REUSE_WARNING = ("Не используйте сессию, которую уже отправляли другому клиенту: "
                  "удаление ссылки в боте её не отзывает.")


def _live(data, admin_id):
    return (isinstance(data, dict) and data.get("admin_id") == admin_id
            and data.get("expires", 0) > time.monotonic())


def _valid(data, token, admin_id):
    return bool(_live(data, admin_id) and isinstance(token, str)
                and re.fullmatch(r"[0-9a-f]{16}", token)
                and isinstance(data.get("token"), str)
                and hmac.compare_digest(token, data["token"]))


def _name(view):
    return " ".join(str(view.get("name") or view.get("client", {}).get("name") or "Клиент").split())[:100]


async def _display(update, context, text, markup):
    query = update.callback_query
    try:
        # Editing a previously unprotected notification cannot enable protection.
        if query and query.message and query.message.has_protected_content:
            await query.edit_message_text(text, reply_markup=markup, parse_mode=None,
                                          disable_web_page_preview=True)
        else:
            await context.bot.send_message(chat_id=update.effective_user.id, text=text,
                reply_markup=markup, parse_mode=None, protect_content=True, disable_web_page_preview=True)
        return True
    except TelegramError:
        # Telegram errors may contain the URL. Never pass their text to logs or UI.
        return False


async def _render(update, context, stage, text, controls, *, preview=None):
    data = context.user_data[c.UD_ADMIN_SESSION_LINK]
    token = secrets.token_hex(8)
    data.update(stage=stage, token=token, expires=time.monotonic() + TTL,
                actions={action for action, _ in controls}, preview=deepcopy(preview))
    keyboard = InlineKeyboardMarkup([[Button(label, callback_data=f"admin_link:{action}:{token}")]
                                     for action, label in controls])
    if not await _display(update, context, text, keyboard):
        data.pop("token", None)
        data.pop("preview", None)
    return State.ADMIN_SESSION_LINK


async def _show(update, context, *, notice="", prompt_if_empty=False):
    data = context.user_data[c.UD_ADMIN_SESSION_LINK]
    view = context.bot_data["session_link_service"].view_admin(update.effective_user.id, data["client_id"])
    if prompt_if_empty and not view.get("url"):
        return await _ask_url(update, context, view=view)
    text = f"🎥 Ссылка на сессию\n\nКлиент: {_name(view)}\n\n"
    text += ("Текущая ссылка:\n" + view["url"] if view.get("url") else "Ссылка пока не назначена.")
    text += ("\n\nПри разрешённом доступе к боту клиент сможет открыть её в разделе «Мой профиль», "
             "даже если ближайшая встреча ещё не назначена.")
    if notice:
        text += "\n\n" + notice
    controls = [("set", "✏️ Заменить ссылку" if view.get("url") else "➕ Добавить ссылку")]
    if view.get("url"):
        text += "\n\n" + _REUSE_WARNING
        controls.append(("remove", "🗑 Удалить ссылку из бота"))
    controls.append(("card", "⬅️ К карточке клиента"))
    return await _render(update, context, "view", text, controls)


async def _failure(update, context):
    if c.UD_ADMIN_SESSION_LINK in context.user_data:
        return await _render(update, context, "error", _SAFE_ERROR,
                             [("view", "🔄 Повторить загрузку"), ("card", "⬅️ К карточке клиента")])
    await _display(update, context, _SAFE_ERROR, None)
    return await panel.open_menu(update, context, "clients")


async def begin_for_client(update, context, client_id, *, return_page=0, return_query=None, prompt_if_empty=False,
                           return_archived=False, return_schedule=None):
    """Trusted internal entry: authorizes and resolves the current profile again."""
    if not await panel.authorize(update):
        return None
    if prompt_if_empty:
        # Notification shortcuts can be opened while a client/parent keyboard
        # is still displayed. Replace it before showing the inline editor.
        await panel.prepare_workspace(update, context, "clients", title="Ссылка на сессию")
    common_utils.clear_user_conversation_data(context)
    context.user_data[c.UD_ADMIN_SESSION_LINK] = {
        "admin_id": update.effective_user.id, "client_id": client_id,
        "return_page": return_page, "return_query": return_query, "return_archived": return_archived,
        "return_schedule": return_schedule,
    }
    context.user_data[c.UD_ADMIN_SECTION] = "clients"
    try:
        return await _show(update, context, prompt_if_empty=prompt_if_empty)
    except (SessionLinkRejected, AdminBookingRejected, SQLAlchemyError, DatabaseOperationError):
        return await _failure(update, context)


async def _ask_url(update, context, *, view=None):
    data = context.user_data[c.UD_ADMIN_SESSION_LINK]
    if view is None:
        view = context.bot_data["session_link_service"].view_admin(update.effective_user.id, data["client_id"])
    return await _render(update, context, "input",
        f"🎥 Ссылка для клиента: {_name(view)}\n\nПришлите клиентскую HTTPS-ссылку remotEMDR или Zoom "
        "одним сообщением. Для Zoom — ссылку-приглашение вида /j/номер, вместе с кодом доступа, если он есть. "
        "Не отправляйте ссылку организатора или входа в кабинет.\n\n"
        "Пока ничего не меняется: сначала вы увидите подтверждение.\n\n" + _REUSE_WARNING,
        [("view", "Не менять ссылку"), ("card", "⬅️ К карточке клиента")])


async def handle_link(update, context):
    if not await panel.authorize(update):
        return None
    query = update.callback_query
    if not query or not query.message:
        return None
    parts = (query.data or "").split(":")
    if len(parts) == 3 and parts[:2] == ["admin_link", "first"]:
        if not re.fullmatch(r"[0-9a-f]{32}", parts[2]):
            await query.answer("Кнопка недоступна. Откройте карточку клиента.", show_alert=True)
            return None
        await common_utils.answer_callback_safely(query)
        try:
            client_id = context.bot_data["session_link_service"].resolve_first_booking(update.effective_user.id, parts[2])
        except (SessionLinkRejected, SQLAlchemyError, DatabaseOperationError):
            return await _failure(update, context)
        return await begin_for_client(update, context, client_id, prompt_if_empty=True)
    data = context.user_data.get(c.UD_ADMIN_SESSION_LINK)
    if (len(parts) != 3 or not _valid(data, parts[2], update.effective_user.id)
            or parts[1] not in data.get("actions", ())):
        await query.answer("Кнопка устарела. Откройте карточку клиента заново.", show_alert=True)
        return None
    action = parts[1]
    data.pop("token")  # Consume before the first await and before any write.
    await common_utils.answer_callback_safely(query)
    service = context.bot_data["session_link_service"]
    try:
        if action == "card":
            from . import admin_client_card_handlers as cards
            return await cards.begin_for_client(update, context, {"chat_id": data["client_id"]},
                return_page=data["return_page"], return_query=data["return_query"],
                return_schedule=data.get("return_schedule"),
                **({"return_archived": True} if data.get("return_archived") else {}))
        if action == "view":
            return await _show(update, context)
        if action == "set":
            return await _ask_url(update, context)
        if action == "remove":
            preview = service.preview_remove(update.effective_user.id, data["client_id"])
            return await _render(update, context, "remove_confirm",
                f"Удалить ссылку из бота для клиента: {_name(preview)}?\n\n"
                "Клиент больше не сможет получить её через бота. Удаление не отзывает доступ "
                "в сервисе видеосвязи — измените его там при необходимости. Встречи и расписание сохранятся.",
                [("confirm_remove", "🗑 Да, удалить из бота"), ("view", "Не удалять")], preview=preview)
        if action == "confirm_save" and data["stage"] == "save_confirm":
            preview = data.pop("preview")
            await service.save(update.effective_user.id, preview)
            return await _show(update, context, notice="✅ Ссылка сохранена и доступна клиенту в меню.")
        if action == "confirm_remove" and data["stage"] == "remove_confirm":
            preview = data.pop("preview")
            await service.remove(update.effective_user.id, preview)
            return await _show(update, context, notice="✅ Ссылка удалена из бота. Встречи не изменены.")
        raise SessionLinkRejected("Stale action")
    except (SessionLinkRejected, AdminBookingRejected, SQLAlchemyError, DatabaseOperationError):
        return await _failure(update, context)


async def receive_link_text(update, context):
    if update.message is None:
        return None  # Edited messages must not change the draft or conversation.
    if not await panel.authorize(update):
        return None
    data = context.user_data.get(c.UD_ADMIN_SESSION_LINK)
    if not _live(data, update.effective_user.id):
        return await _failure(update, context)
    if data.get("stage") != "input":
        return await _render(update, context, "error", "Сначала нажмите «Добавить» или «Заменить ссылку».",
                             [("view", "⬅️ К ссылке"), ("card", "⬅️ К карточке клиента")])
    try:
        preview = context.bot_data["session_link_service"].preview(
            update.effective_user.id, data["client_id"], update.message.text or "",
        )
    except SessionLinkRejected as error:
        message = ("Эта сессия уже закреплена за другим клиентом. Пришлите личную ссылку выбранного клиента."
                   if error.code == "already_assigned" else
                   "Пришлите клиентскую HTTPS-ссылку remotEMDR или Zoom (/j/номер), без другого текста.")
        return await _render(update, context, "input", message, [("view", "Не менять ссылку")])
    except (SQLAlchemyError, DatabaseOperationError):
        return await _failure(update, context)
    return await _render(update, context, "save_confirm",
        f"Сохранить ссылку для клиента: {_name(preview)}?\n\n{preview['url']}\n\n"
        "Проверьте, что это ссылка именно этого клиента. Встречи и календарь не изменятся.\n\n" + _REUSE_WARNING,
        [("confirm_save", "✅ Сохранить ссылку"), ("set", "✏️ Ввести другую"), ("view", "Не сохранять")], preview=preview)


def entry_handlers():
    return [CallbackQueryHandler(handle_link, pattern=CALLBACK_PATTERN)]


def state_handlers():
    return {State.ADMIN_SESSION_LINK: [CommandHandler("cancel", panel.return_to_section),
        MessageHandler(filters.TEXT & ~filters.COMMAND, receive_link_text)]}
