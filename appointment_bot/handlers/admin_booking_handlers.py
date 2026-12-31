"""Private-admin, token-bound booking for a selected client, never the actor."""

from ..config import SCHEDULE_LABEL
import hmac
import logging
import re
import secrets
import time
from copy import deepcopy
from datetime import date, datetime

from sqlalchemy.exc import SQLAlchemyError
from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler, MessageHandler, filters

from .. import google_calendar_services as calendar
from ..admin_booking import AdminBookingRejected, RegularSelection, regular_rule
from ..booking_presentation import booking_timezone_label, date_button_label, format_booking_date
from ..bot_keyboards import DATE_PAGE_SIZE, date_page_index
from ..config import DEFAULT_TIMEZONE
from ..client_admin import ClientDeletionBusyError
from ..repositories import DatabaseOperationError
from ..recurrence import FREQUENCIES, format_schedule, rule_from_snapshot, schedule_signature
from ..scheduler_recurring import RecurringRuleChangedError
from ..rescheduling import interval
from ..services import BookingLimitReachedError
from . import admin_clients_handlers as clients, admin_panel_handlers as panel, common_utils, constants as c
from .states import State

logger = logging.getLogger(__name__)
CALLBACK_PATTERN = r"^admin_book:"
PREVIEW_TTL = 600
TIME_PAGE_SIZE = 12


def _valid(data, token):
    return bool(isinstance(token, str) and re.fullmatch(r"[0-9a-f]{16}", token)
                and isinstance(data, dict) and isinstance(data.get("token"), str)
                and hmac.compare_digest(data["token"], token)
                and data.get("expires", 0) > time.monotonic())


def _identity(client):
    return f"{clients._short_field(client['name'], 80, 'Без имени')}\nID: {client['chat_id']}"


def _label(event):
    start, end = interval(event)
    return f"{format_booking_date(start.date().isoformat())} · {start:%H:%M}–{end:%H:%M}"


async def _render(update, context, stage, options, prompt, *, page=0):
    data = context.user_data[c.UD_ADMIN_BOOKING]
    token = secrets.token_hex(8)
    size = TIME_PAGE_SIZE if stage == "time" else DATE_PAGE_SIZE
    pages = max(1, (len(options) + size - 1) // size)
    page = min(max(0, page), pages - 1)
    data.update(token=token, expires=time.monotonic() + PREVIEW_TTL, stage=stage,
                options=options, prompt=prompt, page=page)
    actions, rows = {}, []
    columns = {"date": 2, "time": 3}.get(stage, 1)
    today = datetime.now(DEFAULT_TIMEZONE).date() if stage == "date" else None
    previous_group = None
    for offset in range(page * size, min(len(options), (page + 1) * size)):
        label, value = options[offset]
        action = f"pick_{offset}"
        actions[action] = value
        if stage == "date":
            label = date_button_label(value, today)
        group = bool(stage == "time" and value.get("recommended"))
        if not rows or len(rows[-1]) == columns or group != previous_group:
            rows.append([])
        rows[-1].append(InlineKeyboardButton(label, callback_data=f"admin_book:{action}:{token}"))
        previous_group = group
    navigation = []
    for target, label in ((page - 1, "⬅️ Предыдущие"), (page + 1, "Следующие ➡️")):
        if 0 <= target < pages:
            action = f"page_{target}"
            actions[action] = target
            navigation.append(InlineKeyboardButton(label, callback_data=f"admin_book:{action}:{token}"))
    if navigation:
        rows.append(navigation)
    controls = []
    if stage == "confirm":
        confirm = "✅ Сохранить расписание" if data.get("recurring") else "✅ Записать клиента"
        controls.extend([("confirm", confirm), ("times", "✏️ Изменить выбор")])
    if stage == "date" and data.get("recurring"):
        if data.get("first_slot"):
            controls.append(("first", "⬅️ Изменить первую встречу"))
        controls.append(("frequency", "⬅️ К периодичности"))
    if stage == "time":
        controls.append(("dates", "📅 Другая дата"))
    controls.append(("list", "Не записывать" if stage == "confirm" else (
        "⬅️ К карточке клиента" if data.get("return_card") else "⬅️ К списку клиентов")))
    for action, label in controls:
        actions[action] = None
        rows.append([InlineKeyboardButton(label, callback_data=f"admin_book:{action}:{token}")])
    data["actions"] = actions
    if pages > 1:
        prompt += f"\n\nСтраница {page + 1} из {pages}"
    await clients._edit_list(update.callback_query, prompt, InlineKeyboardMarkup(rows))
    return State.ADMIN_BOOKING


async def _refresh(update, context, *, selected_date=None):
    data = context.user_data[c.UD_ADMIN_BOOKING]
    extra = {}
    if data.get("recurring"):
        extra["recurring"] = data["recurring"]
        if data.get("first_slot"):
            extra["second_after"] = data["first_date"]
    return await context.bot_data["scheduler_service"].admin_booking_options(
        update.effective_user.id, data["client"]["chat_id"], expected_client=data["client"],
        **({"selected_date": selected_date} if selected_date is not None else {}),
        **extra,
    )


async def _dates(update, context, found=None):
    data = context.user_data[c.UD_ADMIN_BOOKING]
    found = found if found is not None else await _refresh(update, context)
    if context.user_data.get(c.UD_ADMIN_BOOKING) is not data:
        return None
    recurring = data.get("recurring")
    if recurring:
        lines = ["🔁 " + FREQUENCIES[recurring.frequency], _identity(data["client"]), "", booking_timezone_label()]
        if data.get("first_slot"):
            lines.extend(["", "Первая встреча: " + _slot_label(data["first_slot"]),
                          "Выберите второй день в течение шести дней после первой встречи."])
        else:
            lines.extend(["", "Выберите дату первой встречи. Доступно и ближайшее время."])
    else:
        lines = ["📅 Запись клиента на сессию", "", _identity(data["client"]), "",
                 booking_timezone_label(), "",
                 "Разовая встреча на ближайший 31 день. Можно записать менее чем за 14 часов до начала.",
                 "Регулярное расписание не изменится."]
    appointments = sorted(found["appointments"], key=lambda event: interval(event)[0])
    if appointments:
        lines.extend(["", "Уже записан:", *["• " + _label(event) for event in appointments[:4]]])
    days = sorted(day for day, slots in found["slots_by_date"].items() if slots)
    if found.get("limit_reached"):
        lines.extend(["", "Достигнут лимит активных записей клиента. Новую встречу пока добавить нельзя."])
        days = []
    else:
        lines.extend(["", "Выберите дату:" if days else "Подходящих свободных дат сейчас нет."])
    return await _render(update, context, "date", [(day, day) for day in days], "\n".join(lines),
                         page=date_page_index(days, data.get("date")))


async def _times(update, context):
    data = context.user_data[c.UD_ADMIN_BOOKING]
    found = await _refresh(update, context, selected_date=date.fromisoformat(data["date"]))
    if context.user_data.get(c.UD_ADMIN_BOOKING) is not data:
        return None
    slots = [] if found.get("limit_reached") else found["slots_by_date"].get(data["date"], [])
    slots = sorted(slots, key=lambda slot: (not slot.get("recommended", False), slot["time_str"]))
    prompt = (f"📅 {_identity(data['client'])}\n\n{format_booking_date(data['date'])}\n"
              f"{booking_timezone_label()}\n\n")
    if not slots:
        prompt += "На этот день свободного времени уже нет. Выберите другую дату."
    elif slots[0].get("recommended"):
        prompt += "⭐ Время рядом с другими встречами. Можно выбрать любой вариант."
    else:
        prompt += "Выберите время для клиента."
    selected = data.get("slot", {}).get("event_id")
    index = next((i for i, slot in enumerate(slots) if selected and slot.get("event_id") == selected), 0)
    return await _render(update, context, "time", [
        (("⭐ " if slot.get("recommended") else "") + slot["time_str"], deepcopy(slot)) for slot in slots
    ], prompt, page=index // TIME_PAGE_SIZE)


async def _return_list(update, context):
    data = context.user_data[c.UD_ADMIN_BOOKING]
    if data.get("return_card"):
        from .admin_client_card_handlers import begin_for_client
        return await begin_for_client(update, context, data["client"], return_page=data["return_page"],
                                       return_schedule=data.get("return_schedule"),
                                       return_query=data.get("return_query"),
                                       **({"return_archived": True} if data.get("return_archived") else {}))
    text, keyboard = clients._load_page(
        context.bot_data["db"], data["return_page"], context, name_query=data.get("return_query"),
        **({"archived": True} if data.get("return_archived") else {}),
    )
    context.user_data[c.UD_ADMIN_SECTION] = "clients"
    await clients._edit_list(update.callback_query, text, keyboard)
    return State.ADMIN_PANEL


def _slot_label(slot):
    return _label({"start": slot["start_obj"], "end": slot["end_obj"]})


async def _frequency(update, context):
    data = context.user_data[c.UD_ADMIN_BOOKING]
    data.pop("first_slot", None)
    data.pop("recurring", None)
    previous = regular_rule(context.bot_data["db"], update.effective_user.id, data["client"]["chat_id"],
                            data["client"], data.get("generation"))
    data["previous_rule"] = previous
    prompt = "🔁 Регулярная запись\n" + _identity(data["client"]) + "\n\n"
    if previous:
        prompt += "Сейчас: " + format_schedule(rule_from_snapshot(previous)) + f" ({SCHEDULE_LABEL}).\n\n"
    return await _render(update, context, "frequency", [(label, key) for key, label in FREQUENCIES.items()],
                         prompt + "Как часто будут проходить встречи?")


async def _regular_preview(update, context):
    data = context.user_data[c.UD_ADMIN_BOOKING]
    recurring = data["recurring"]
    first = data.get("first_slot", data["slot"])
    second = data["slot"] if data.get("first_slot") else None
    rule = recurring.schedule(first, second)
    lines = ["🔁 Подтвердить регулярную запись?", _identity(data["client"]), "",
             format_schedule(rule) + f" ({SCHEDULE_LABEL})", "Первая встреча: " + _slot_label(first)]
    if second:
        lines.append("Второй день начинается с " + _slot_label(second) + ".")
    if recurring.previous_rule and recurring.previous_rule[1:] != schedule_signature(rule):
        lines.extend(["", "Прежнее расписание: " + format_schedule(rule_from_snapshot(recurring.previous_rule)) + ".",
            "После закрепления первой встречи бот отменит будущие автозаписи прежнего расписания. Разовые встречи сохранятся. "
            "Паузы и пропущенные даты прежнего правила сбросятся."])
    lines.extend(["", "Первая встреча будет записана сразу. Следующие добавятся при наличии свободных слотов. "
                  "Клиент получит расписание в боте."])
    return await _render(update, context, "confirm", [], "\n".join(lines))


async def _save_regular(update, context, data):
    from .subscription_handlers import _schedule_recurring_refresh
    first = data.get("first_slot", data["slot"])
    second = data["slot"] if data.get("first_slot") else None
    result = await context.bot_data["scheduler_service"].admin_book_recurring(update.effective_user.id,
        data["client"]["chat_id"], data["client"], data["recurring"], first, second)
    if result.status == "success":
        try:
            _schedule_recurring_refresh(context, data["client"]["chat_id"])
        except Exception:
            # The rule is committed. The periodic job will still fill its upcoming dates.
            logger.warning("Immediate recurring refresh could not be scheduled after admin booking.")
        rule = data["recurring"].schedule(first, second)
        text = (f"✅ Регулярная запись сохранена\n{_identity(data['client'])}\n\n"
                f"{format_schedule(rule)} ({SCHEDULE_LABEL})\nПервая встреча: {_slot_label(first)}.")
        if result.cancelled_old_appointments:
            text += f"\nОтменено встреч прежнего расписания: {result.cancelled_old_appointments}."
    else:
        text = {"unchanged": "Новое время стало недоступно. Расписание сохранено в прежнем виде.",
                "pending": "Бот проверяет результат. Дождитесь завершения проверки перед новой записью.",
                "review": "Календарь изменился. Откройте карточку клиента и проверьте изменение записи."}[result.status]
    if context.user_data.get(c.UD_ADMIN_BOOKING) is not data:
        return None
    try:
        return await _render(update, context, "done", [], text)
    except TelegramError:
        await update.effective_message.reply_text(text, parse_mode=None, protect_content=True)
        return State.ADMIN_BOOKING


async def begin_for_client(update, context, client, *, return_page=0, return_query=None, return_card=False,
                           return_archived=False, return_schedule=None, regular=False, generation=None):
    """Internal authorized entry; the scheduler validates the client snapshot again."""
    if not await panel.authorize(update):
        return None
    common_utils.clear_user_conversation_data(context)
    context.user_data[c.UD_ADMIN_BOOKING] = {
        "client": deepcopy(client), "return_page": return_page, "return_query": return_query, "return_card": return_card,
        "return_archived": return_archived, "return_schedule": return_schedule,
    }
    context.user_data[c.UD_ADMIN_SECTION] = "clients"
    try:
        if regular:
            context.user_data[c.UD_ADMIN_BOOKING]["generation"] = generation
            return await _frequency(update, context)
        return await _dates(update, context)
    except (AdminBookingRejected, BookingLimitReachedError, ClientDeletionBusyError) as error:
        message = str(error)
    except calendar.CalendarServiceError:
        message = "Календарь временно недоступен. Попробуйте немного позже."
    except (SQLAlchemyError, DatabaseOperationError):
        message = "Не удалось проверить данные клиента. Откройте карточку заново."
    return await _render(update, context, "done", [], message)


async def handle_booking(update, context):
    if not await panel.authorize(update):
        return None
    query = update.callback_query
    if not query.message:
        await query.answer("Откройте клиентскую базу заново: /clients.", show_alert=True)
        return None
    parts = (query.data or "").split(":")
    pick = len(parts) == 4 and parts[:2] == ["admin_book", "pick"]
    if pick:
        view = context.user_data.get(c.UD_ADMIN_BOOKING_VIEW)
        if (not _valid(view, parts[2]) or not re.fullmatch(r"-?[0-9]{1,19}", parts[3])
                or parts[3] not in view.get("clients", {})):
            await query.answer("Список устарел. Откройте клиентскую базу заново: /clients.", show_alert=True)
            return None
        selected = deepcopy(view["clients"][parts[3]])
        common_utils.clear_user_conversation_data(context)
        context.user_data[c.UD_ADMIN_BOOKING] = {
            "client": selected, "return_page": view["page"], "return_query": view.get("name_query"),
            "return_archived": view.get("archived", False),
        }
        context.user_data[c.UD_ADMIN_SECTION] = "clients"
        action, value = "dates", None
    else:
        data = context.user_data.get(c.UD_ADMIN_BOOKING)
        if (len(parts) != 3 or not _valid(data, parts[2]) or parts[1] not in data.get("actions", {})):
            await query.answer("Кнопка устарела. Откройте клиентскую базу заново: /clients.", show_alert=True)
            return None
        action, value = parts[1], data["actions"][parts[1]]
        data.pop("token")  # Consume before the first await, especially before Calendar writes.
    data = context.user_data[c.UD_ADMIN_BOOKING]
    await common_utils.answer_callback_safely(query)
    try:
        if context.user_data.get(c.UD_ADMIN_BOOKING) is not data:
            return None
        if action == "list":
            return await _return_list(update, context)
        if action == "dates":
            return await _dates(update, context)
        if action == "frequency":
            return await _frequency(update, context)
        if action == "first":
            data.pop("first_slot", None)
            return await _dates(update, context)
        if action == "times":
            return await _times(update, context)
        if action.startswith("page_"):
            return await _render(update, context, data["stage"], data["options"], data["prompt"], page=value)
        if action.startswith("pick_"):
            if data["stage"] == "frequency":
                data["recurring"] = RegularSelection(value, data["generation"], data["previous_rule"])
                return await _dates(update, context)
            if data["stage"] == "date":
                data["date"] = value
                return await _times(update, context)
            if data["stage"] == "time":
                data["slot"] = value
                recurring = data.get("recurring")
                if recurring:
                    if recurring.frequency == "twice" and not data.get("first_slot"):
                        data.update(first_slot=value, first_date=date.fromisoformat(data["date"]))
                        return await _dates(update, context)
                    return await _regular_preview(update, context)
                return await _render(update, context, "confirm", [],
                    f"Записать клиента?\n\n{_identity(data['client'])}\n\n"
                    f"{_label({'start': value['start_obj'], 'end': value['end_obj']})}\n"
                    f"{booking_timezone_label()}\n\n"
                    "Создастся одна разовая встреча. Другие записи и регулярное расписание сохранятся.\n"
                    "Клиенту придёт уведомление от бота.")
        if action == "confirm" and data["stage"] == "confirm":
            if data.get("recurring"):
                return await _save_regular(update, context, data)
            result = await context.bot_data["scheduler_service"].admin_book_appointment(
                update.effective_user.id, data["client"]["chat_id"], data["client"], data["slot"],
            )
            if not result.get("booked"):
                raise calendar.CalendarWriteUncertainError("Booking result needs review")
            # Delivery belongs to the client. Never acknowledge it on the admin's behalf.
            slot = result["slot"]
            text = (f"✅ Клиент записан\n\n{_identity(result['client'])}\n\n"
                    f"{_label({'start': slot['start_obj'], 'end': slot['end_obj']})}\n"
                    f"{booking_timezone_label()}\n\n" + (
                        "Уведомление клиенту поставлено в очередь доставки." if result.get("client_notification_key")
                        else "Не удалось поставить уведомление в очередь. Сообщите клиенту о встрече самостоятельно."
                    ))
            try:
                return await _render(update, context, "done", [], text)
            except TelegramError:
                logger.warning("Admin booking succeeded; confirmation delivery failed.")
                await update.effective_message.reply_text(text, parse_mode=None, protect_content=True)
                return State.ADMIN_BOOKING
    except (AdminBookingRejected, BookingLimitReachedError, ClientDeletionBusyError) as error:
        message = str(error)
    except RecurringRuleChangedError:
        message = "Регулярное расписание клиента изменилось. Откройте карточку заново."
    except calendar.CalendarWriteUncertainError:
        message = ("Результат записи пока не подтверждён. Не повторяйте действие сразу: "
                   "проверьте расписание клиента и календарь, чтобы не создать дубль.")
    except calendar.CalendarConflictError:
        message = "Слот уже изменился или занят. Откройте список заново и выберите другое время."
    except calendar.CalendarServiceError:
        message = "Календарь временно недоступен. Откройте список заново немного позже."
    except (SQLAlchemyError, DatabaseOperationError):
        logger.error("Admin booking interrupted by a database error.")
        message = ("Не удалось завершить проверку записи. Перед повтором проверьте расписание клиента: "
                   "встреча могла сохраниться в календаре.")
    else:
        return State.ADMIN_BOOKING
    return await _render(update, context, "done", [], message)


def entry_handlers():
    return [CallbackQueryHandler(handle_booking, pattern=CALLBACK_PATTERN)]


def state_handlers():
    return {State.ADMIN_BOOKING: [
        CommandHandler("cancel", panel.return_to_section),
        MessageHandler(filters.TEXT & ~filters.COMMAND, panel.return_to_section),
    ]}
