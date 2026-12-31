"""Private admin controls for reversible user blocking."""

import hmac
import re
import secrets
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from ..access_control import UserAccessRepository, AccessChangedError
from ..client_admin import ClientDeletionBusyError
from ..config import settings
from ..repositories import ClientRepository, DatabaseOperationError
from . import common_utils
from .admin_clients_handlers import _edit_list, _load_page, _short_field
from .constants import UD_ADMIN_ACCESS, UD_ADMIN_CLIENTS_VIEW
from .states import State

CALLBACK_PATTERN = r"^admin_access:(?:(?:block|unblock):[1-9][0-9]{0,18}|page:[0-9]{1,9}|(?:confirm|cancel):[0-9a-f]{16})$"


async def _show(update, text, buttons):
    keyboard = InlineKeyboardMarkup(buttons)
    if update.callback_query:
        await _edit_list(update.callback_query, text, keyboard)
    else:
        await update.message.reply_text(text, reply_markup=keyboard, parse_mode=None, protect_content=True)


async def _list(update, context, page=0):
    common_utils.clear_user_conversation_data(context)
    with context.bot_data["db"].get_session() as session:
        total, page, rows = UserAccessRepository(session).page(page)
    lines = [f"⛔ Заблокированные пользователи: {total}", ""]
    buttons = []
    for chat_id, name in rows:
        label = _short_field(name, 60, "Профиль отсутствует")
        lines.append(f"{label} · ID: {chat_id}")
        buttons.append([InlineKeyboardButton(
            f"🔓 {_short_field(name, 28, str(chat_id))}",
            callback_data=f"admin_access:unblock:{chat_id}",
        )])
    navigation = []
    if page:
        navigation.append(InlineKeyboardButton("⬅️ Предыдущие", callback_data=f"admin_access:page:{page - 1}"))
    if (page + 1) * 5 < total:
        navigation.append(InlineKeyboardButton("Следующие ➡️", callback_data=f"admin_access:page:{page + 1}"))
    if navigation:
        buttons.append(navigation)
    buttons.append([InlineKeyboardButton("⬅️ Клиентская база", callback_data="admin_panel:clients")])
    lines.extend(["", "Блокировка: в меню «Удаление и блокировка» или /block ID.",
                  "Разблокировка: кнопкой выше или /unblock ID."])
    await _show(update, "\n".join(lines), buttons)


async def _preview(update, context, target, blocked):
    if not 0 < target < 2**63 or target in settings.ADMIN_IDS:
        raise ValueError("Администратора или некорректный ID блокировать нельзя.")
    view = context.user_data.get(UD_ADMIN_CLIENTS_VIEW, {})
    return_page = view.get("page") if str(target) in view.get("clients", {}) else None
    return_query = view.get("name_query") if return_page is not None else None
    common_utils.clear_user_conversation_data(context)
    with context.bot_data["db"].get_session() as session:
        expected = UserAccessRepository(session).is_blocked(target)
        client = ClientRepository(session).get_by_id(target)
        name = _short_field(client.name if client else None, 80, "Без профиля")
    if expected == blocked:
        raise ValueError("Пользователь уже заблокирован." if blocked else "Пользователь не заблокирован.")
    token = secrets.token_hex(8)
    context.user_data[UD_ADMIN_ACCESS] = {
        "token": token, "expires": time.monotonic() + 300,
        "target": target, "blocked": blocked, "expected": expected, "return_page": return_page,
        "return_query": return_query,
    }
    title = "Заблокировать пользователя?" if blocked else "Разблокировать пользователя?"
    details = (
        "Доступ к боту, автопродление и сообщения приостановятся. Профиль и встречи сохранятся; "
        "для отмены клиент должен написать вам. Удаление профиля не снимает блокировку."
        if blocked else
        "Доступ к боту восстановится. Сохранённые регулярные правила и напоминания "
        "снова начнут работать; автопродление сможет создавать новые встречи."
    )
    await _show(update, f"{title}\n\n{name}\nID: {target}\n\n{details}", [
        [InlineKeyboardButton("Нет, вернуться", callback_data=f"admin_access:cancel:{token}")],
        [InlineKeyboardButton("⛔ Заблокировать" if blocked else "🔓 Разблокировать",
                              callback_data=f"admin_access:confirm:{token}")],
    ])


async def _return_to_clients(update, context, page, notice, *, name_query=None):
    try:
        text, keyboard = _load_page(context.bot_data["db"], page, context, manage=True, name_query=name_query)
    except DatabaseOperationError:
        # Доступ уже мог измениться: не теряем результат из-за сбоя обновления списка.
        await _show(update, notice + "\n\nНе удалось обновить список клиентов. Повторите позже.", [
            [InlineKeyboardButton("🔎 Повторить поиск" if name_query is not None else "🔄 Повторить загрузку",
                                  callback_data="admin_clients:search" if name_query is not None
                                  else f"admin_clients:manage:{page}")],
            [InlineKeyboardButton("⬅️ Клиентская база", callback_data="admin_panel:clients")],
        ])
        return
    await _show(update, f"{notice}\n\n{text}", keyboard.inline_keyboard)


async def manage_access(update, context):
    from .admin_panel_handlers import authorize

    if not await authorize(update):
        return None
    query = update.callback_query
    try:
        if query:
            if not query.message or not re.fullmatch(CALLBACK_PATTERN, query.data or ""):
                await query.answer("Откройте /blocked заново.", show_alert=True)
                return State.ADMIN_PANEL
            await common_utils.answer_callback_safely(query)
            _, action, value = query.data.split(":")
        else:
            action = (update.message.text.split()[0].split("@")[0].lstrip("/")
                      if update.message.text.startswith("/") else "blocked")
            args = context.args or []
            if action == "blocked":
                await _list(update, context)
                return State.ADMIN_PANEL
            if len(args) != 1 or not re.fullmatch(r"[1-9][0-9]{0,18}", args[0]):
                raise ValueError("Использование: /block ID или /unblock ID.")
            value = args[0]
        if action == "page":
            await _list(update, context, int(value))
        elif action in {"block", "unblock"}:
            await _preview(update, context, int(value), action == "block")
        elif action in {"confirm", "cancel"}:
            pending = context.user_data.get(UD_ADMIN_ACCESS)
            if (not isinstance(pending, dict) or not isinstance(pending.get("token"), str)
                    or not hmac.compare_digest(pending["token"], value)
                    or pending.get("expires", 0) <= time.monotonic()):
                raise AccessChangedError("Подтверждение устарело. Откройте /blocked или /clients заново.")
            context.user_data.pop(UD_ADMIN_ACCESS, None)
            if action == "cancel":
                if pending.get("return_page") is not None:
                    await _return_to_clients(update, context, pending["return_page"], "Действие отменено.",
                                             name_query=pending.get("return_query"))
                else:
                    await _list(update, context)
                return State.ADMIN_PANEL
            scheduler = context.bot_data.get("scheduler_service")
            if scheduler is None:
                raise ClientDeletionBusyError("Планировщик недоступен. Повторите позже.")
            await scheduler.set_user_blocked(
                pending["target"], pending["blocked"], expected=pending["expected"],
                actor=update.effective_user.id,
                broadcast_service=context.bot_data.get("broadcast_service"),
            )
            # Invalidate old booking previews even if the client never tried a
            # command while blocked. Conversation fallbacks will rebuild the menu.
            target_data = context.application.user_data.get(pending["target"])
            if target_data is not None:
                target_data.clear()
            result = "заблокирован" if pending["blocked"] else "разблокирован"
            notice = f"Пользователь {pending['target']} {result}. Существующие встречи не изменены."
            if pending.get("return_page") is not None:
                await _return_to_clients(update, context, pending["return_page"], notice,
                                         name_query=pending.get("return_query"))
                return State.ADMIN_PANEL
            await _show(update, notice, [
                [InlineKeyboardButton("⬅️ К блокировкам", callback_data="admin_access:page:0")],
            ])
    except (ValueError, DatabaseOperationError) as error:
        context.user_data.pop(UD_ADMIN_ACCESS, None)
        await _show(update, str(error), [
            [InlineKeyboardButton("⬅️ Клиентская база", callback_data="admin_panel:clients")],
        ])
    return State.ADMIN_PANEL
