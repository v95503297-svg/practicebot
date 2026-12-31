"""Date-scoped mailings: explicit audience review, fresh confirmation, no Calendar writes."""

from ..config import SCHEDULE_LABEL
import datetime as dt
import hmac
import re
import secrets
import time

from sqlalchemy.exc import SQLAlchemyError
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler, MessageHandler, filters

from ..broadcast_audience import BroadcastAudienceService, BroadcastAudienceRejected
from ..config import DEFAULT_TIMEZONE
from ..google_calendar_client import CalendarServiceError
from ..repositories import DatabaseOperationError
from . import admin_clients_handlers as clients, admin_panel_handlers as panel, common_utils, constants as c
from .admin_absence_handlers import parse_date
from .states import State

CALLBACK_PATTERN = r"^target_broadcast:"
PAGE_SIZE = 8
MAX_TEXT = 3000
ERRORS = (BroadcastAudienceRejected, DatabaseOperationError, CalendarServiceError, SQLAlchemyError)


def _service(context):
    return BroadcastAudienceService(context.bot_data["db"])


def _period(draft):
    first, last = draft["from_on"], draft["through_on"]
    return f"{first:%d.%m.%Y}" if first == last else f"{first:%d.%m.%Y} — {last:%d.%m.%Y}"


async def _render(update, context, text, actions, *, stage, **values):
    token = secrets.token_hex(8)
    context.user_data[c.UD_ADMIN_TARGET_BROADCAST] = {
        **values, "stage": stage, "token": token, "expires": time.monotonic() + 600,
        "actions": frozenset(action for action, _ in actions),
    }
    context.user_data[c.UD_ADMIN_SECTION] = "broadcast"
    rows = [[InlineKeyboardButton(label, callback_data=f"target_broadcast:{action}:{token}")]
            for action, label in actions]
    rows.append([InlineKeyboardButton("⬅️ К рассылке", callback_data="admin_panel:broadcast")])
    markup = InlineKeyboardMarkup(rows)
    if update.callback_query:
        await clients._edit_list(update.callback_query, text, markup)
    else:
        await update.effective_message.reply_text(text, reply_markup=markup, parse_mode=None, protect_content=True)
    return State.ADMIN_TARGET_BROADCAST


def _values(draft):
    return {key: draft[key] for key in ("from_on", "through_on", "audience", "message") if key in draft}


async def start(update, context):
    if not await panel.authorize(update):
        return None
    common_utils.clear_user_conversation_data(context)
    await panel.prepare_workspace(update, context, "broadcast", title=panel.TARGET_BROADCAST)
    return await _dates(update, context)


async def _dates(update, context):
    return await _render(update, context,
        "📅 Кому отправить сообщение?\n\nДата: ДД.ММ.ГГГГ. Период: 11.09.2030 — 14.09.2030, до 31 дня.\n\n"
        f"Выберу клиентов с началом встречи через бота в эти даты по {SCHEDULE_LABEL}. Alter не включается. "
        "Далее — проверка получателей, без отправки.",
        [("today", "Сегодня"), ("tomorrow", "Завтра")], stage="dates")


async def _recipients(update, context, draft, *, page=0, notice=""):
    audience = draft["audience"]
    total = len(audience.recipients)
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(max(page, 0), pages - 1)
    lines = ["👥 Получатели рассылки", _period(draft), f"Клиентов: {total}"]
    if notice:
        lines.extend(["", notice])
    if total:
        lines.extend(["", f"Страница {page + 1} из {pages}"])
        for recipient in audience.recipients[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]:
            lines.append("• " + clients._short_field(recipient.name, 100, "Без имени"))
    else:
        lines.extend(["", "Подходящих получателей нет. Выберите другие даты."])
    actions = []
    for target, label in ((page - 1, "⬅️ Предыдущие"), (page + 1, "Следующие ➡️")):
        if 0 <= target < pages:
            actions.append((f"page_{target}", label))
    if total:
        actions.append(("write", "✍️ Написать сообщение"))
    actions.append(("dates", "📅 Другие даты"))
    return await _render(update, context, "\n".join(lines), actions, stage="recipients", **_values(draft))


async def _preview(update, context, first, last):
    working = {"from_on": first, "through_on": last, "stage": "checking"}
    context.user_data[c.UD_ADMIN_TARGET_BROADCAST] = working
    try:
        audience = await _service(context).preview(update.effective_user.id, first, last)
    except ERRORS:
        if context.user_data.get(c.UD_ADMIN_TARGET_BROADCAST) is not working:
            return None
        return await _failure(update, context, working)
    if context.user_data.get(c.UD_ADMIN_TARGET_BROADCAST) is not working:
        return None
    working["audience"] = audience
    return await _recipients(update, context, working)


async def _failure(update, context, draft):
    # A read error never becomes an empty list or a broadcast to everyone.
    values = {key: draft[key] for key in ("from_on", "through_on")}
    return await _render(update, context,
        "Не удалось проверить получателей. Сообщения не отправлены. Попробуйте загрузить список ещё раз.",
        [("retry", "Повторить загрузку"), ("dates", "Другие даты")], stage="error", **values)


async def _message(update, context, draft):
    return await _render(update, context,
        f"✍️ Сообщение клиентам\n{_period(draft)}\nПолучателей: {len(draft['audience'].recipients)}\n\n"
        f"Введите обычный текст — до {MAX_TEXT} знаков (эмодзи могут занимать два). "
        "После этого будет предпросмотр. Файлы и форматирование не пересылаются.",
        [("recipients", "⬅️ Получатели")], stage="message", **_values(draft))


async def _confirm(update, context, draft):
    return await _render(update, context,
        f"📣 Проверка перед отправкой\n{_period(draft)}\nПолучателей: {len(draft['audience'].recipients)}\n\n"
        + draft["message"] + "\n\nОтправить именно этим клиентам?",
        [("send", "✅ Отправить"), ("edit", "✏️ Изменить текст"), ("recipients", "👥 Получатели")],
        stage="confirm", **_values(draft))


async def receive(update, context):
    if not await panel.authorize(update):
        return None
    draft = context.user_data.get(c.UD_ADMIN_TARGET_BROADCAST)
    if not isinstance(draft, dict) or draft.get("expires", 0) < time.monotonic():
        context.user_data.pop(c.UD_ADMIN_TARGET_BROADCAST, None)
        await update.effective_message.reply_text("Черновик устарел. Начните рассылку заново.")
        return await panel.open_menu(update, context, "broadcast")
    if update.message is None:
        return State.ADMIN_TARGET_BROADCAST
    raw = update.message.text
    if draft["stage"] == "dates":
        try:
            pieces = re.split(r"\s*[—–;]\s*|\s+-\s+", (raw or "").strip())
            if not 1 <= len(pieces) <= 2:
                raise ValueError
            first, last = parse_date(pieces[0]), parse_date(pieces[-1])
            if not 0 <= (last - first).days < 31:
                raise ValueError
        except (ValueError, TypeError):
            await update.effective_message.reply_text("Введите дату или период до 31 дня: 11.09.2030 — 14.09.2030.")
            return State.ADMIN_TARGET_BROADCAST
        return await _preview(update, context, first, last)
    if draft["stage"] == "message":
        if not raw or not raw.strip() or len(raw.encode("utf-16-le")) // 2 > MAX_TEXT:
            await update.effective_message.reply_text(f"Нужен обычный непустой текст до {MAX_TEXT} знаков.")
            return State.ADMIN_TARGET_BROADCAST
        return await _confirm(update, context, {**draft, "message": raw})
    await update.effective_message.reply_text("Используйте кнопки под текущим сообщением. Отправка требует подтверждения.")
    return State.ADMIN_TARGET_BROADCAST


async def callback(update, context):
    if not await panel.authorize(update):
        return None
    query = update.callback_query
    match = re.fullmatch(r"target_broadcast:([a-z_0-9]+):([0-9a-f]{16})", query.data or "")
    draft = context.user_data.get(c.UD_ADMIN_TARGET_BROADCAST)
    if (not match or not isinstance(draft, dict) or not isinstance(draft.get("token"), str)
            or not hmac.compare_digest(draft["token"], match[2])
            or draft.get("expires", 0) < time.monotonic() or match[1] not in draft.get("actions", ())):
        await query.answer("Кнопка устарела. Откройте рассылку заново.", show_alert=True)
        return None
    await common_utils.answer_callback_safely(query)
    action = match[1]
    if action == "dates":
        return await _dates(update, context)
    if action in ("today", "tomorrow"):
        day = dt.datetime.now(DEFAULT_TIMEZONE).date() + dt.timedelta(days=int(action == "tomorrow"))
        return await _preview(update, context, day, day)
    if action == "retry":
        return await _preview(update, context, draft["from_on"], draft["through_on"])
    if action == "recipients" or action.startswith("page_"):
        return await _recipients(update, context, draft, page=int(action[5:]) if action.startswith("page_") else 0)
    if action in ("write", "edit"):
        return await _message(update, context, draft)
    if action == "send":
        # Consume BEFORE Calendar yields. Another click/menu exit cannot reuse this confirmation.
        draft["token"], draft["stage"] = None, "checking"
        try:
            current = await _service(context).preview(update.effective_user.id, draft["from_on"], draft["through_on"])
        except ERRORS:
            if context.user_data.get(c.UD_ADMIN_TARGET_BROADCAST) is not draft:
                return None
            return await _failure(update, context, draft)
        if context.user_data.get(c.UD_ADMIN_TARGET_BROADCAST) is not draft:
            return None
        if current != draft["audience"] or not current.recipient_ids:
            return await _recipients(update, context, {**draft, "audience": current},
                                     notice="Список изменился. Проверьте получателей и подтвердите сообщение заново.")
        service = context.bot_data["broadcast_service"]
        try:
            progress = service.create(update.effective_user.id, draft["message"], recipient_ids=current.recipient_ids)
        except ERRORS:
            context.user_data.pop(c.UD_ADMIN_TARGET_BROADCAST, None)
            await update.effective_message.reply_text(
                "Не удалось подтвердить создание рассылки. Проверьте «Статус рассылки» "
                "перед новой попыткой, чтобы не отправить сообщение повторно.",
            )
            return await panel.open_menu(update, context, "broadcast")
        # Persisted before any UI response; restart resumes the existing job, never recreates it.
        context.user_data.pop(c.UD_ADMIN_TARGET_BROADCAST, None)
        if progress.pending_count:
            context.application.create_task(service.run(progress.id, context.bot), update=update,
                                            name=f"broadcast-{progress.id}")
        try:
            await query.edit_message_text(
                f"Рассылка #{progress.id} создана. Получателей: {progress.total_count}. "
                "Результат доставки будет отдельным сообщением.", parse_mode=None,
            )
        except TelegramError:
            pass  # A presentation failure does not authorize a second broadcast.
        return await panel.open_menu(update, context, "broadcast")
    return State.ADMIN_TARGET_BROADCAST


def entry_handlers():
    return [CallbackQueryHandler(callback, pattern=CALLBACK_PATTERN)]


def state_handlers():
    return {State.ADMIN_TARGET_BROADCAST: [CommandHandler("cancel", panel.return_to_section),
            MessageHandler(filters.ALL & ~filters.COMMAND, receive)]}
