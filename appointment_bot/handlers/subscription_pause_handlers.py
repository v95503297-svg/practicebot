"""Confirm a bounded recurring pause; recovery reads the durable operation."""

import datetime as dt
import hmac
import re
import secrets
import time

from sqlalchemy.exc import SQLAlchemyError
from telegram import InlineKeyboardButton as Button, InlineKeyboardMarkup as Markup
from telegram.error import BadRequest
from telegram.ext import CallbackQueryHandler, CommandHandler, MessageHandler, filters

from .. import bot_keyboards as keyboards, texts
from ..booking_presentation import booking_timezone_label
from ..config import DEFAULT_TIMEZONE
from ..database_models import Client
from ..google_calendar_client import CalendarServiceError
from ..recurring_pauses import PauseRejected
from . import common_utils, constants as c
from .states import State

EXPIRED = "Подтверждение устарело. Откройте /pause заново; эта кнопка ничего не изменила."


def entry_handlers():
    return [CommandHandler("pause", open_pause),
            MessageHandler(filters.Text([texts.PAUSE_SUBSCRIPTION_TEXT]), open_pause),
            CallbackQueryHandler(handle_callback, pattern=r"^recurring_pause:")]


def state_handlers():
    return {State.RECURRING_PAUSE_CONFIG: [MessageHandler(filters.TEXT & ~filters.COMMAND, receive_date)]}


def _service(context):
    return context.bot_data.get("scheduler_service")


async def _ready(update, context):
    user, chat = update.effective_user, update.effective_chat
    problem = None
    if not user or not chat or chat.type != "private" or chat.id != user.id:
        problem = "Настройка перерыва доступна только в личном чате с ботом: /pause."
    elif getattr(_service(context), "pauses", None) is None:
        problem = "Настройка перерыва временно недоступна. Попробуйте позже."
    else:
        try:
            with context.bot_data["db"].get_session() as session:
                client = session.get(Client, user.id)
                if client is None:
                    problem = "Профиль не найден. Нажмите /start, чтобы представиться боту."
                else:
                    context.user_data[c.UD_NAME] = client.name
                    context.user_data[c.UD_TELEGRAM_CONTACT] = client.telegram_contact
        except SQLAlchemyError:
            problem = "Не удалось проверить профиль. Попробуйте позже."
    if problem:
        context.user_data.pop(c.UD_PAUSE_DRAFT, None)
        if update.callback_query:
            await update.callback_query.answer(problem, show_alert=True)
        else:
            await update.effective_message.reply_text(problem)
    return problem is None


async def _display(update, text, rows):
    if update.callback_query:
        try:
            await update.callback_query.edit_message_text(text, reply_markup=Markup(rows))
        except BadRequest as error:
            if "message is not modified" not in str(error).lower():
                raise
    else:
        await update.effective_message.reply_text(text, reply_markup=Markup(rows))


def _period(status):
    resume = dt.date.fromisoformat(status["resume_on"])
    start = dt.date.fromisoformat(status["from_on"])
    return f"с {start:%d.%m.%Y} по {resume - dt.timedelta(days=1):%d.%m.%Y} включительно", resume


def pause_status_text(status):
    period, resume = _period(status)
    active = status.get("is_active", dt.datetime.now(DEFAULT_TIMEZONE).date() < resume)
    title = "⏸ Пауза включена" if active else "Перерыв завершён"
    return (f"{title}: {period}.\nПланирование встреч — с {resume:%d.%m.%Y}.\n"
            f"Отменено автозаписей: {status['cancelled']}; уже отсутствуют: {status['already_absent']}.\n"
            f"Ещё проверяются: {status['remaining']}; требуют проверки терапевтом: {status['review_count']}.")


async def _show_status(update, context, status):
    from_settings = _clear_pause_draft(context)
    rows = []
    if status["remaining"] or status["phase"] == "releasing":
        rows.append([Button("Проверить завершение", callback_data="recurring_pause:status")])
    if status["remaining"] and (status["is_active"] or status["phase"] == "releasing"):
        label = "Повторить оставшиеся отмены" if status["is_active"] else "Проверить незавершённую операцию"
        rows.append([Button(label, callback_data=f"recurring_pause:retry:{status['operation']}")])
    if not status["is_active"] and status["phase"] != "releasing":
        rows.append([Button("Новый перерыв", callback_data="recurring_pause:new")])
    rows.append([Button("⬅️ К настройкам" if from_settings else "🏠 Главное меню",
                        callback_data="recurring_pause:back")])
    if from_settings:
        await update.effective_message.reply_text(
            "⏸ Перерыв в регулярной записи", reply_markup=keyboards.info_menu_keyboard())
    else:
        await common_utils.replace_reply_keyboard(update, "⏸ Перерыв в регулярной записи", main_menu=True)
    await _display(update, pause_status_text(status) + "\n\n" + booking_timezone_label()
                   + "\nПравило сохранено. После перерыва бот использует только свободные слоты; чужие записи не отменяются."
                   + ("\nЕсли нужна проверка, свяжитесь с терапевтом." if status["review_count"] else ""), rows)
    return State.EDIT_INFO_MENU if from_settings else State.CHOOSING


def _clear_pause_draft(context):
    """Preserve the parent only within this flow, never on global menu exits."""
    from_settings = context.user_data.get(c.UD_SUBSCRIPTION_RETURN_TO) == "settings"
    common_utils.clear_user_conversation_data(context)
    if from_settings:
        context.user_data[c.UD_SUBSCRIPTION_RETURN_TO] = "settings"
    return from_settings


async def _return_to_parent(update, context, message=None):
    if context.user_data.get(c.UD_SUBSCRIPTION_RETURN_TO) == "settings":
        from .profile_edit_handlers import show_settings
        if message:
            await update.effective_message.reply_text(message)
        return await show_settings(update, context)
    return await common_utils.show_main_menu(update, context, message or texts.MSG_CHOOSE_ACTION)


async def _failed(update, context):
    _clear_pause_draft(context)
    try:
        status = _service(context).pauses.status(update.effective_user.id)
    except SQLAlchemyError:
        status = None
    if status is not None:
        return await _show_status(update, context, status)
    return await _return_to_parent(
        update, context, "Не удалось подтвердить результат. Не повторяйте старую кнопку: проверьте «Мои записи» и откройте /pause заново.",
    )


async def _start_date(update, context):
    _clear_pause_draft(context)
    context.user_data[c.UD_PAUSE_DRAFT] = {"owner": update.effective_user.id, "phase": "date",
                                         "expires": time.monotonic() + 600}
    await common_utils.replace_reply_keyboard(update, "⏸ Перерыв в регулярной записи")
    await _display(update,
        "⏸ Перерыв в регулярной записи\n\nС какой даты снова планировать встречи?\n"
        "Введите ДД.ММ.ГГГГ: от завтра до 365 дней вперёд.\n"
        "Пауза начнётся сегодня и закончится накануне выбранной даты.\n"
        + booking_timezone_label() + "\nДо подтверждения ничего не меняется.",
        [[Button("Не менять расписание", callback_data="recurring_pause:back")]])
    return State.RECURRING_PAUSE_CONFIG


async def open_pause(update, context):
    if not await _ready(update, context):
        return None
    if update.callback_query:
        await common_utils.answer_callback_safely(update.callback_query)
    try:
        status = _service(context).pauses.status(update.effective_user.id)
        return await _show_status(update, context, status) if status else await _start_date(update, context)
    except SQLAlchemyError:
        return await _failed(update, context)


def _draft(update, context):
    draft = context.user_data.get(c.UD_PAUSE_DRAFT)
    return draft if (isinstance(draft, dict) and draft.get("owner") == update.effective_user.id
                     and draft.get("expires", 0) > time.monotonic()) else None


def _label(target):
    start = dt.datetime.fromisoformat(target["start"]).astimezone(DEFAULT_TIMEZONE)
    end = dt.datetime.fromisoformat(target["end"]).astimezone(DEFAULT_TIMEZONE)
    return f"• {start:%d.%m.%Y %H:%M} — {end:%d.%m.%Y %H:%M}"


async def receive_date(update, context):
    if not await _ready(update, context):
        return None
    if update.message.text in (texts.BACK_BUTTON_TEXT, texts.CANCEL_ACTION_TEXT):
        return await _return_to_parent(update, context)
    draft = _draft(update, context)
    if not draft or draft["phase"] != "date":
        await update.message.reply_text(EXPIRED if not draft else "Используйте кнопки подтверждения или выберите другую дату.")
        return State.RECURRING_PAUSE_CONFIG
    try:
        resume = dt.datetime.strptime(update.message.text.strip(), "%d.%m.%Y").date()
        if not 1 <= (resume - dt.datetime.now(DEFAULT_TIMEZONE).date()).days <= 365:
            raise ValueError
    except ValueError:
        await update.message.reply_text("Введите дату ДД.ММ.ГГГГ: не раньше завтра и не дальше 365 дней.")
        return State.RECURRING_PAUSE_CONFIG
    try:
        preview = await _service(context).preview_recurring_pause(update.effective_user.id, resume)
    except PauseRejected as error:
        return await _return_to_parent(update, context, str(error))
    except (CalendarServiceError, SQLAlchemyError):
        return await _failed(update, context)
    token = secrets.token_hex(4)
    draft.update(phase="confirm", preview=preview, token=token)
    period, resume = _period(preview)
    lines = [f"Проверьте перерыв: {period}.", f"Планирование возобновится с {resume:%d.%m.%Y}.",
             booking_timezone_label(), "", f"Будут отменены только автозаписи текущего правила ({len(preview['targets'])}):"]
    lines += [_label(target) for target in preview["targets"]] or ["Созданных автозаписей для отмены нет."]
    lines += ["", "Останутся обычные и отдельно перенесённые встречи (включая первую, если она создана вручную):"]
    lines += [_label(target) for target in preview["preserved"]] or ["Таких встреч в периоде нет."]
    lines += ["", "Время перерыва смогут занять другие клиенты. После него бот не отменяет чужие записи.",
              "Правило сохранится. До подтверждения ничего не меняется."]
    # Preserve every neutral date in large legacy schedules; don't truncate the
    # cancellation list or put a confirmation before its final message.
    chunks, current = [], ""
    for line in lines:
        if len(current) + len(line) + 1 > 3500:
            chunks.append(current)
            current = ""
        current += line + "\n"
    for chunk in chunks:
        await update.message.reply_text(chunk)
    await _display(update, current.rstrip(), [
        [Button(f"Подтвердить перерыв · отменить {len(preview['targets'])} автозаписей", callback_data=f"recurring_pause:confirm:{token}")],
        [Button("Другая дата", callback_data=f"recurring_pause:date:{token}")],
        [Button("Не менять расписание", callback_data="recurring_pause:back")],
    ])
    return State.RECURRING_PAUSE_CONFIG


async def handle_callback(update, context):
    if not await _ready(update, context):
        return None
    parts = (update.callback_query.data or "").split(":")
    if len(parts) == 2 and parts[1] in {"back", "status", "new"}:
        await common_utils.answer_callback_safely(update.callback_query)
        if parts[1] == "back":
            return await _return_to_parent(update, context)
        try:
            status = _service(context).pauses.status(update.effective_user.id)
            if status and (parts[1] != "new" or status["is_active"] or status["phase"] == "releasing"):
                return await _show_status(update, context, status)
            return await _start_date(update, context)
        except SQLAlchemyError:
            return await _failed(update, context)
    if len(parts) == 3 and parts[1] == "retry" and re.fullmatch(r"[0-9a-f]{32}", parts[2]):
        await common_utils.answer_callback_safely(update.callback_query)
        try:
            status = _service(context).pauses.status(update.effective_user.id)
            if not status or status["operation"] != parts[2]:
                return await _return_to_parent(update, context, EXPIRED)
            await _service(context).retry_recurring_pause(update.effective_user.id, parts[2])
            return await _show_status(update, context, _service(context).pauses.status(update.effective_user.id))
        except (PauseRejected, CalendarServiceError, SQLAlchemyError):
            return await _failed(update, context)
    draft = _draft(update, context)
    if (len(parts) != 3 or parts[1] not in {"confirm", "date"} or not draft or draft["phase"] != "confirm"
            or not isinstance(draft.get("token"), str) or not hmac.compare_digest(parts[2], draft["token"])):
        await update.callback_query.answer(EXPIRED, show_alert=True)
        return None
    draft.pop("token")
    await common_utils.answer_callback_safely(update.callback_query)
    if parts[1] == "date":
        return await _start_date(update, context)
    try:
        await _service(context).apply_recurring_pause(update.effective_user.id, draft["preview"])
        return await _show_status(update, context, _service(context).pauses.status(update.effective_user.id))
    except (PauseRejected, CalendarServiceError, SQLAlchemyError):
        return await _failed(update, context)
