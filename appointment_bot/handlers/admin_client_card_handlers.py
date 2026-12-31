"""Private-admin client cards with single-use, snapshot-bound appointment actions."""

from ..config import SCHEDULE_LABEL
from copy import deepcopy
import hmac
import re
import secrets
import time

from sqlalchemy.exc import SQLAlchemyError
from telegram import InlineKeyboardButton as Button, InlineKeyboardMarkup
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler, MessageHandler, filters

from .. import client_card, client_messages, google_calendar_services as calendar
from ..admin_booking import AdminBookingRejected
from ..booking_presentation import format_booking_date
from ..client_admin import ClientDeletionBusyError
from ..repositories import DatabaseOperationError
from ..recurring_cancellation import RecurringCancellationPending
from ..operation_review import OperationReviewRejected
from ..rescheduling import RescheduleRejected
from ..therapy_goals import GoalRejected
from . import admin_clients_handlers as clients, admin_panel_handlers as panel, common_utils, constants as c
from . import admin_client_message_handlers as messages
from . import admin_client_reminder_handlers as reminders
from .states import State

TTL = 600
CALLBACK_PATTERN = r"^admin_card:"


def _valid(data, token):
    return bool(isinstance(token, str) and re.fullmatch(r"[0-9a-f]{16}", token)
                and isinstance(data, dict) and isinstance(data.get("token"), str)
                and hmac.compare_digest(data["token"], token) and data.get("expires", 0) > time.monotonic())


async def _display(update, text, keyboard):
    if not update.callback_query:
        await update.effective_message.reply_text(text, reply_markup=keyboard, parse_mode=None,
                                                  protect_content=True, disable_web_page_preview=True)
        return
    try:
        await clients._edit_list(update.callback_query, text, keyboard)
    except TelegramError:
        await update.effective_message.reply_text(text, reply_markup=keyboard, parse_mode=None,
                                                  protect_content=True, disable_web_page_preview=True)


async def _render(update, context, phase, text, controls, *, options=(), page=0, groups=()):
    data = context.user_data[c.UD_ADMIN_CLIENT_CARD]
    token = secrets.token_hex(8)
    pages = max(1, (len(options) + 7) // 8)
    page = max(0, min(page, pages - 1))
    data.update(token=token, expires=time.monotonic() + TTL, phase=phase,
                text=text, options=options, controls=controls, page=page)
    actions, rows = {}, []
    for index in range(page * 8, min(len(options), (page + 1) * 8)):
        label, value = options[index]
        action = f"pick_{index}"
        actions[action] = value
        rows.append([Button(label, callback_data=f"admin_card:{action}:{token}")])
    navigation = []
    for target, label in ((page - 1, "⬅️ Предыдущие"), (page + 1, "Следующие ➡️")):
        if 0 <= target < pages:
            action = f"page_{target}"
            actions[action] = target
            navigation.append(Button(label, callback_data=f"admin_card:{action}:{token}"))
    if navigation:
        rows.append(navigation)
    buttons = {}
    for action, label in controls:
        actions[action] = None
        buttons[action] = Button(label, callback_data=f"admin_card:{action}:{token}")
    if phase == "card":
        buttons["contact"] = Button("💬 Открыть Telegram", url=client_messages.profile_url(data["client"]))
        for group in (("review",), ("book", "regular"), ("move", "cancel"), ("link",), ("contact",),
                      ("message",), ("message_status",), ("goals", "practices"), ("reminders",),
                      ("history", "archive", "restore"), ("attendance",), ("card",), ("list",)):
            row = [buttons[action] for action in group if action in buttons]
            if row:
                rows.append(row)
    else:
        grouped = {action: group for group in groups for action in group}
        for action, _ in controls:
            group = grouped.get(action, (action,))
            if action == group[0]:
                rows.append([buttons[item] for item in group])
    data["actions"] = actions
    if pages > 1:
        text += f"\n\nСтраница {page + 1} из {pages}"
    await _display(update, text, InlineKeyboardMarkup(rows))
    return State.ADMIN_CLIENT_CARD


async def _show_card(update, context, *, refresh_client=False):
    data = context.user_data[c.UD_ADMIN_CLIENT_CARD]
    loaded = await client_card.load(context.bot_data["db"], update.effective_user.id,
                                    data["client"]["chat_id"], expected_client=None if refresh_client else data["client"])
    if context.user_data.get(c.UD_ADMIN_CLIENT_CARD) is not data or not await panel.authorize(update):
        return None
    return await _show_loaded_card(update, context, loaded)


async def _show_loaded_card(update, context, loaded):
    data = context.user_data[c.UD_ADMIN_CLIENT_CARD]
    data.update(loaded)
    for key in ("message_raw", "message_draft_token", "message_key", "last_message_key"):
        data.pop(key, None)
    last_message = client_messages.latest_status(context.bot_data["db"], update.effective_user.id,
                                                loaded["client"]["chat_id"])
    text = client_card.render(loaded)
    if last_message:
        data["last_message_key"] = last_message["key"]
        text += "\n\nПоследнее ваше сообщение через бота:\n" + messages.status_text(last_message)
    controls = []
    if loaded.get("needs_review"):
        controls.append(("review", "⚠️ Проверить изменение записи"))
    elif not loaded["blocked"]:
        controls.extend([("book", "📅 Разовая запись"), ("regular", "🔁 Регулярная запись")])
        if loaded["appointments"]:
            controls.extend([("move", "↪️ Перенести"), ("cancel", "❌ Отменить")])
    controls.extend([("link", "🎥 Ссылка на сессию"), ("history", "🕘 История встреч")])
    from ..therapy_goals import therapist_allowed
    if therapist_allowed(update.effective_user.id):
        controls.append(("goals", "🎯 Цели терапии"))
        controls.append(("practices", "🌱 Практики"))
    controls.append(("reminders", "🔔 Напоминания клиента"))
    if not loaded["blocked"]:
        controls.append(("message", "✉️ Написать через бота"))
    if last_message and last_message["status"] in ("pending", "sending"):
        controls.append(("message_status", "Проверить отправку"))
    controls.append(("restore", "↩️ Из архива") if loaded.get("archived") else ("archive", "📁 В архив"))
    if loaded.get("calendar_unavailable"):
        controls.append(("card", "🔄 Повторить загрузку"))
    if data.get("return_schedule"):
        controls.append(("attendance", "📅 Встреча и отметка пропуска"))
    controls.append(("list", "⬅️ К встречам дня" if data.get("return_schedule") else "⬅️ К списку клиентов"))
    return await _render(update, context, "card", text, controls)


async def begin_for_client(update, context, client, *, return_page=0, return_query=None, return_archived=False,
                           return_schedule=None, reminder_generation=None):
    """Trusted internal entry after an authorized card/booking; no forged callbacks."""
    if not await panel.authorize(update):
        return None
    common_utils.clear_user_conversation_data(context)
    data = {
        "client": deepcopy(client), "return_page": return_page, "return_query": return_query,
        "return_archived": return_archived, "return_schedule": deepcopy(return_schedule),
    }
    context.user_data[c.UD_ADMIN_CLIENT_CARD] = data
    try:
        if reminder_generation is not None:
            data["generation"] = reminder_generation
            context.user_data[c.UD_ADMIN_SECTION] = "clients"
            return await reminders.show(update, context)
        loaded = await client_card.load(context.bot_data["db"], update.effective_user.id, client["chat_id"])
        if context.user_data.get(c.UD_ADMIN_CLIENT_CARD) is not data or not await panel.authorize(update):
            return None
        context.user_data[c.UD_ADMIN_SECTION] = "clients"
        return await _show_loaded_card(update, context, loaded)
    except (AdminBookingRejected, DatabaseOperationError, SQLAlchemyError):
        if context.user_data.get(c.UD_ADMIN_CLIENT_CARD) is not data or not await panel.authorize(update):
            return None
        return await _render(update, context, "error", "Карточка временно недоступна либо профиль изменился. Повторите загрузку.",
            [("card", "Повторить загрузку"), ("list", "⬅️ К встречам дня" if return_schedule else "⬅️ К списку клиентов")])


async def _move_options(update, context, *, selected_date=None):
    data = context.user_data[c.UD_ADMIN_CLIENT_CARD]
    return await client_card.move_options(
        context.bot_data["db"], update.effective_user.id, data["client"]["chat_id"], data["client"], data["source"],
        absence_service=context.bot_data.get("absence_service"),
        selected_date=selected_date,
    )


async def _move_dates(update, context):
    found = await _move_options(update, context)
    days = sorted(day for day, slots in found.items() if slots)
    text = f"↪️ Перенос одной встречи · {SCHEDULE_LABEL}\n\nВыберите новую дату. Старая встреча сохраняется до успешного переноса."
    if not days:
        text += "\n\nПодходящих свободных дат сейчас нет."
    return await _render(update, context, "move_dates", text, [("card", "⬅️ К карточке")],
                         options=[(format_booking_date(day), day) for day in days])


async def _move_times(update, context):
    data = context.user_data[c.UD_ADMIN_CLIENT_CARD]
    found = await _move_options(update, context, selected_date=data["date"])
    slots = sorted(found.get(data["date"], []), key=lambda slot: (not slot.get("recommended", False), slot["time_str"]))
    return await _render(update, context, "move_times",
                         f"↪️ {format_booking_date(data['date'])} · {SCHEDULE_LABEL}\n\n" + (
                             "Выберите новое время. Все показанные слоты доступны; ⭐ — предпочтительное время."
                             if slots else "Подходящих слотов больше нет. Выберите другую дату."),
                         [("dates", "📅 Другая дата"), ("card", "⬅️ К карточке")], options=[
                             (("⭐ " if slot.get("recommended") else "") + slot["time_str"], slot) for slot in slots])


async def _return_list(update, context):
    data = context.user_data[c.UD_ADMIN_CLIENT_CARD]
    if data.get("return_schedule"):
        from .admin_week_handlers import show_day
        route = data["return_schedule"]
        return await show_day(update, context, route["day"], page=route["page"], direct=route["direct"])
    text, keyboard = clients._load_page(context.bot_data["db"], data["return_page"], context,
                                         name_query=data.get("return_query"),
                                         **({"archived": True} if data.get("return_archived") else {}))
    context.user_data[c.UD_ADMIN_SECTION] = "clients"
    await _display(update, text, keyboard)
    return State.ADMIN_PANEL


async def _review_operation(update, context):
    data = context.user_data[c.UD_ADMIN_CLIENT_CARD]
    found = await context.bot_data["scheduler_service"].review_client_operation(
        update.effective_user.id, data["client"]["chat_id"], data["client"])
    data["review"] = {key: found[key] for key in ("fingerprint", "operation", "kind")}
    chunks, current = [], ""
    for line in found["lines"]:
        if len(current) + len(line) > 2500:
            chunks.append(current)
            current = ""
        current += line + "\n"
    if current:
        chunks.append(current)
    for chunk in chunks:
        await update.effective_message.reply_text(f"Проверка встреч · {SCHEDULE_LABEL}\n\n" + chunk,
            parse_mode=None, protect_content=True, disable_web_page_preview=True)
    text = ("⚠️ Принять текущее состояние?\n\n"
            f"Сохраняемых встреч среди проверенных: {found['retained']}.\n"
            f"Регулярное расписание останется:\n{found['schedule']}\n\n"
            "Снимется только блокировка операции. Календарь не изменится; блокировка клиента останется. "
            "Исходные даты отменённых и перенесённых встреч не восстановятся при продлении.\n\n"
            "Нужно исправить встречи? Сначала измените их в Google Календаре, затем откройте проверку заново.")
    return await _render(update, context, "review_confirm", text,
        [("confirm_review", "✅ Принять текущее состояние"), ("card", "Не подтверждать, к карточке")])


async def review_own_operation(update, context):
    """A sole therapist can reconcile their own test booking while pending."""
    if not await panel.authorize(update):
        return None
    try:
        await common_utils.replace_reply_keyboard(update, "⚠️ Проверка собственной записи")
        return await begin_for_client(update, context, {"chat_id": update.effective_user.id})
    except (AdminBookingRejected, DatabaseOperationError, SQLAlchemyError):
        await update.effective_message.reply_text("Откройте карточку клиента через /clients. Ваш собственный профиль не найден или временно недоступен.")
        return None


async def handle_card(update, context):
    if not await panel.authorize(update):
        return None
    query = update.callback_query
    if not query or not query.message:
        return None
    parts = (query.data or "").split(":")
    entry = len(parts) == 4 and parts[:2] == ["admin_card", "open"]
    if entry:
        view = context.user_data.get(c.UD_ADMIN_CLIENT_CARD_VIEW)
        if not _valid(view, parts[2]) or parts[3] not in view.get("clients", {}):
            await query.answer("Список устарел. Откройте /clients заново.", show_alert=True)
            return None
        client = deepcopy(view["clients"][parts[3]])
        common_utils.clear_user_conversation_data(context)
        context.user_data[c.UD_ADMIN_CLIENT_CARD] = {
            "client": client, "return_page": view["page"], "return_query": view.get("name_query"),
            "return_archived": view.get("archived", False),
        }
        context.user_data[c.UD_ADMIN_SECTION] = "clients"
        action, value = "card", None
    else:
        data = context.user_data.get(c.UD_ADMIN_CLIENT_CARD)
        if len(parts) != 3 or not _valid(data, parts[2]) or parts[1] not in data.get("actions", {}):
            await query.answer("Кнопка устарела. Откройте карточку заново.", show_alert=True)
            return None
        action, value = parts[1], data["actions"][parts[1]]
        data.pop("token")
    data = context.user_data[c.UD_ADMIN_CLIENT_CARD]
    await common_utils.answer_callback_safely(query)
    if context.user_data.get(c.UD_ADMIN_CLIENT_CARD) is not data:
        return None
    try:
        if action == "card":
            return await _show_card(update, context, refresh_client=not entry)
        if action == "list":
            return await _return_list(update, context)
        if action == "attendance" and data.get("return_schedule"):
            from .admin_attendance_handlers import begin_for_event
            route = data["return_schedule"]
            return await begin_for_event(update, context, route["event_id"], return_day=route["day"],
                return_page=route["page"], direct=route["direct"], return_client=data["client"])
        if action == "reminders" or action.startswith(("rem_", "next_")):
            return await reminders.handle(update, context, action)
        if action == "history":
            from .meeting_history_handlers import begin_admin
            return await begin_admin(update, context, data["client"], return_page=data["return_page"],
                                     return_query=data.get("return_query"),
                                     return_archived=data.get("return_archived", False), return_schedule=data.get("return_schedule"))
        if action in ("goals", "practices"):
            from .therapy_goal_handlers import begin_admin
            return await begin_admin(update, context, data["client"]["chat_id"], kind=action, return_page=data["return_page"],
                                     return_query=data.get("return_query"), return_archived=data.get("return_archived", False),
                                     return_schedule=data.get("return_schedule"))
        if action == "message" or action.startswith("message_"):
            return await messages.callback_action(update, context, action)
        current = client_card.check_access(context.bot_data["db"], update.effective_user.id, data["client"]["chat_id"], data["client"])
        if action == "review":
            return await _review_operation(update, context)
        if action == "confirm_review" and data["phase"] == "review_confirm":
            confirmation = data.pop("review", None)
            if not isinstance(confirmation, dict):
                raise OperationReviewRejected("Подтверждение устарело. Откройте проверку заново.")
            result = await context.bot_data["scheduler_service"].review_client_operation(
                update.effective_user.id, data["client"]["chat_id"], data["client"], confirmation=confirmation)
            return await _render(update, context, "done", result["message"], [("card", "⬅️ К карточке")])
        if action in {"archive", "restore"}:
            from .admin_archive_handlers import begin_for_client as begin_archive
            return await begin_archive(update, context, data["client"], archived=action == "archive",
                                       expected_version=data.get("archive_version"),
                                       return_page=data["return_page"], return_query=data.get("return_query"),
                                       return_archived=data.get("return_archived", False), return_schedule=data.get("return_schedule"))
        if action == "link":
            from .admin_session_link_handlers import begin_for_client as begin_link
            return await begin_link(update, context, data["client"]["chat_id"],
                                   return_page=data["return_page"], return_query=data.get("return_query"),
                                   return_schedule=data.get("return_schedule"),
                                   **({"return_archived": True} if data.get("return_archived") else {}))
        if current["blocked"]:
            return await _show_card(update, context)
        if action in ("book", "regular"):
            from .admin_booking_handlers import begin_for_client as begin_booking
            return await begin_booking(update, context, data["client"], return_page=data["return_page"],
                                       return_query=data.get("return_query"), return_card=True,
                                       return_schedule=data.get("return_schedule"),
                                       **({"regular": True, "generation": data.get("generation")} if action == "regular" else {}),
                                       **({"return_archived": True} if data.get("return_archived") else {}))
        if action in {"move", "cancel"}:
            return await _render(update, context, action + "_select", "Выберите встречу клиента:\n" + client_card.short(data["client"]["name"], 80),
                                 [("card", "⬅️ К карточке")], options=[(client_card.event_label(event), deepcopy(event)) for event in data["appointments"]])
        if action.startswith("page_"):
            return await _render(update, context, data["phase"], data["text"], data["controls"], options=data["options"], page=value)
        if action == "dates":
            return await _move_dates(update, context)
        if action == "times":
            return await _move_times(update, context)
        if action.startswith("pick_"):
            if data["phase"] in {"move_select", "cancel_select"}:
                data["source"] = deepcopy(value)
                if data["phase"] == "move_select":
                    return await _move_dates(update, context)
                return await _render(update, context, "cancel_confirm",
                    f"Отменить одну встречу?\n\n{client_card.short(data['client']['name'], 80)}\n{client_card.event_label(value)} · {SCHEDULE_LABEL}\n\n"
                    "Регулярное расписание не изменится. Клиент получит уведомление.",
                    [("confirm_cancel", "Да, отменить встречу"), ("card", "Нет, к карточке")])
            if data["phase"] == "move_dates":
                data["date"] = value
                return await _move_times(update, context)
            if data["phase"] == "move_times":
                data["slot"] = deepcopy(value)
                target = {"start": value["start_obj"], "end": value["end_obj"]}
                return await _render(update, context, "move_confirm",
                    f"Подтвердить перенос?\n\n{client_card.short(data['client']['name'], 80)}\n"
                    f"Было: {client_card.event_label(data['source'])}\nБудет: {client_card.event_label(target)} · {SCHEDULE_LABEL}\n\n"
                    "Старая встреча сохраняется до закрепления нового времени. Переносится только эта встреча; регулярное расписание не меняется.",
                    [("confirm_move", "Да, перенести"), ("times", "✏️ Изменить выбор"), ("card", "Не менять запись")])
        scheduler = context.bot_data["scheduler_service"]
        args = (update.effective_user.id, data["client"]["chat_id"], data["client"], data.get("source"))
        if action == "confirm_cancel" and data["phase"] == "cancel_confirm":
            result = await scheduler.admin_cancel_appointment(*args)
            text = "✅ Встреча отменена. Регулярное расписание сохранено." if result["cancelled"] else "Встреча не отменена. Обновите карточку."
            success = result["cancelled"]
        elif action == "confirm_move" and data["phase"] == "move_confirm":
            result = await scheduler.admin_reschedule_appointment(*args, data["slot"])
            text, success = result["message"], result["status"] == "success"
        else:
            raise AdminBookingRejected("Кнопка устарела. Откройте карточку заново.")
        if success:
            text += ("\n\nУведомление клиенту поставлено в очередь доставки." if result.get("client_notification_key")
                     else "\n\nНе удалось поставить уведомление в очередь. Сообщите клиенту самостоятельно.")
        return await _render(update, context, "done", text, [("card", "⬅️ К карточке")])
    except (AdminBookingRejected, RescheduleRejected, ClientDeletionBusyError, OperationReviewRejected, GoalRejected) as error:
        message = str(error)
    except RecurringCancellationPending as error:
        message = str(error)
    except calendar.CalendarWriteUncertainError:
        message = "Результат пока не подтверждён. Не повторяйте действие: проверьте календарь и дождитесь завершения проверки."
    except calendar.CalendarConflictError:
        message = "Встреча или слот уже изменились. Обновите карточку перед новым действием."
    except calendar.CalendarServiceError:
        message = "Календарь временно недоступен. Проверьте карточку немного позже."
    except (SQLAlchemyError, DatabaseOperationError):
        message = "Не удалось завершить проверку. Перед повтором проверьте карточку и календарь."
    if context.user_data.get(c.UD_ADMIN_CLIENT_CARD) is not data or not await panel.authorize(update):
        return None
    return await _render(update, context, "error", message, [("card", "👤 Открыть карточку"),
        ("list", "⬅️ К встречам дня" if data.get("return_schedule") else "⬅️ К списку")])


def entry_handlers():
    return [CommandHandler("review", review_own_operation), CallbackQueryHandler(handle_card, pattern=CALLBACK_PATTERN)]


def state_handlers():
    return {State.ADMIN_CLIENT_CARD: [CommandHandler("cancel", messages.cancel),
        MessageHandler(filters.ALL & ~filters.COMMAND, messages.receive)]}
