# Файл: appointment_bot/handlers/subscription_handlers.py

import datetime
import logging
from copy import deepcopy
from dependency_injector.wiring import inject, Provide
from sqlalchemy.exc import SQLAlchemyError

from telegram import ReplyKeyboardRemove, Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from .. import google_calendar_services as gc_services
from .. import booking_policy, meeting_history, texts
from .. import bot_keyboards as keyboards
from ..booking_presentation import booking_timezone_label, format_booking_date, slot_choice_hint, schedule_timezone_phrase
from ..client_timezones import format_booking_moment, format_slot_time, read_context_timezone
from ..config import (
    DEFAULT_TIMEZONE,
    MAX_ACTIVE_BOOKINGS,
    MAX_MANUAL_BOOKING_DAYS_AHEAD,
)
from ..containers import Container
from ..database import Database
from ..repositories import DatabaseOperationError, RecurringBookingRepository
from ..recurrence import format_schedule, rule_from_snapshot, rule_snapshot, schedule_from_selection, schedule_signature
from ..scheduler_recurring import (
    RecurringBookingScheduler,
    RecurringRuleDeletionResult,
    RecurringRuleReplacementResult,
    RecurringRuleChangedError,
)
from ..services import BookingLimitReachedError, BookingService
from . import constants as c
from . import common_utils
from .states import State

logger = logging.getLogger(__name__)


def _recurring_timezone_note(client_timezone=None):
    note = booking_timezone_label(client_timezone)
    if client_timezone and client_timezone != DEFAULT_TIMEZONE.zone:
        note += (f"\nРасписание закреплено {schedule_timezone_phrase()}; ваше местное время может меняться "
                 "при переходе на летнее/зимнее время.")
    return note


def _subscription_moment(date_str, time_str, client_timezone=None):
    if not client_timezone or client_timezone == DEFAULT_TIMEZONE.zone:
        return (f"{format_booking_date(date_str, relative=False)} · "
                + format_slot_time(date_str, time_str, client_timezone or DEFAULT_TIMEZONE.zone))
    return format_booking_moment(date_str, time_str, client_timezone)


def _has_recurring_subscription(db: Database, chat_id: int) -> bool:
    return bool(_subscription_snapshot(db, chat_id))


def _subscription_snapshot(db: Database, chat_id: int) -> tuple:
    """Отсутствующее правило — пустой кортеж; снимок проверяется под блокировкой."""
    session = db.get_session()
    try:
        rule = RecurringBookingRepository(session).get_by_chat_id(chat_id)
        return rule_snapshot(rule)
    finally:
        session.close()


def _callback_value(data: str, expected_action: str) -> str | None:
    try:
        action, value = data.split(':', 1)
    except (AttributeError, ValueError):
        return None
    return value if action == expected_action else None


def _schedule_recurring_refresh(
        context: ContextTypes.DEFAULT_TYPE,
        chat_id: int,
) -> None:
    """Запускает заполнение следующих недель сразу после создания правила."""
    job_queue = getattr(context, "job_queue", None)
    bot_data = getattr(context, "bot_data", None) or {}
    scheduler_service = bot_data.get("scheduler_service")
    if job_queue is None or scheduler_service is None:
        return
    job_queue.run_once(
        scheduler_service.process_recurring_bookings,
        when=2,
        name=f"recurring_booking_refresh_{chat_id}",
    )


async def _delete_recurring_subscription(
        context: ContextTypes.DEFAULT_TYPE,
        db: Database,
        booking_service: BookingService,
        chat_id: int,
        cancel_future_appointments: bool,
) -> RecurringRuleDeletionResult:
    """Координирует удаление с планировщиком, если он доступен."""
    bot_data = getattr(context, "bot_data", None) or {}
    scheduler_service = bot_data.get("scheduler_service")
    delete_scheduled_rule = getattr(
        scheduler_service,
        "delete_recurring_booking",
        None,
    )
    if delete_scheduled_rule is not None:
        return await delete_scheduled_rule(
            chat_id,
            cancel_future_appointments=cancel_future_appointments,
        )

    return await RecurringBookingScheduler(db, booking_service).delete_subscription(
        chat_id,
        cancel_future_appointments=cancel_future_appointments,
    )


@inject
async def handle_subscription_menu(
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        db: Database = Provide[Container.db]
) -> State:
    """Отображает меню управления регулярной записью и информацию о текущей подписке."""
    chat_id = update.effective_chat.id
    try:
        client_timezone = read_context_timezone(context, chat_id)
        with db.get_session() as session:
            subscription = RecurringBookingRepository(session).get_by_chat_id(chat_id)
        if not subscription and not await meeting_history.completed_session(db, chat_id):
            if context.user_data.get(c.UD_SUBSCRIPTION_RETURN_TO) == "settings":
                return await _finish_sub_flow(update, context, booking_policy.FIRST_SESSION_REQUIRED)
            common_utils.clear_user_conversation_data(context)
            await update.message.reply_text(
                booking_policy.FIRST_SESSION_REQUIRED, reply_markup=keyboards.booking_menu_keyboard(),
            )
            return State.BOOKING_MENU
    except (SQLAlchemyError, DatabaseOperationError) as error:
        logger.warning("subscription_menu_read_failed error_type=%s", type(error).__name__)
        return await _finish_sub_flow(update, context, texts.MSG_SUB_READ_ERROR)

    sections = [texts.MSG_MANAGE_SUBSCRIPTION_MENU]
    if subscription:
        sections.extend([format_schedule(subscription), _recurring_timezone_note(client_timezone)])
        pauses = getattr((getattr(context, "bot_data", None) or {}).get("scheduler_service"), "pauses", None)
        if pauses is not None:
            from .subscription_pause_handlers import pause_status_text
            status = pauses.status(chat_id)
            if status:
                sections.append(pause_status_text(status))
    else:
        sections.append(texts.MSG_NO_SUBSCRIPTION)

    text = "\n\n".join(sections)
    await update.message.reply_text(
        text, entities=common_utils.heading_entities(text),
        reply_markup=keyboards.subscription_management_keyboard(has_subscription=bool(subscription)),
    )
    return State.MANAGE_SUBSCRIPTION


@inject
async def initiate_subscription_creation(
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        db: Database = Provide[Container.db],
        booking_service: BookingService = Provide[Container.booking_service],
) -> State:
    """Enter (or resume after registration) before choosing a recurring schedule."""
    from .profile_registration_handlers import ensure_booking_profile

    parent = context.user_data.get(c.UD_SUBSCRIPTION_RETURN_TO)
    common_utils.clear_user_conversation_data(context)
    if parent == "settings":
        context.user_data[c.UD_SUBSCRIPTION_RETURN_TO] = parent
    chat_id = update.effective_chat.id
    try:
        if not await meeting_history.completed_session(db, chat_id):
            return await _finish_sub_flow(update, context, booking_policy.FIRST_SESSION_REQUIRED)
    except (SQLAlchemyError, DatabaseOperationError):
        return await _finish_sub_flow(update, context, texts.MSG_SUB_READ_ERROR)
    registration_state = await ensure_booking_profile(update, context, action=c.ACTION_SUBSCRIPTION)
    if registration_state is not None:
        return registration_state
    try:
        has_subscription = _has_recurring_subscription(db, chat_id)
        if not has_subscription and await booking_service.check_booking_limit(chat_id):
            return await _finish_sub_flow(update, context,
                texts.MSG_BOOKING_LIMIT_REACHED.format(limit=MAX_ACTIVE_BOOKINGS))
    except (SQLAlchemyError, DatabaseOperationError, gc_services.CalendarServiceError):
        logger.exception("Не удалось проверить регулярное правило пользователя %s.", chat_id)
        return await _finish_sub_flow(update, context, texts.MSG_SUB_READ_ERROR)
    return await _prompt_sub_frequency(update, context)


@inject
async def handle_manage_subscription_choice(
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        db: Database = Provide[Container.db],
        booking_service: BookingService = Provide[Container.booking_service],
) -> State:
    """Начинает создание подписки только по реальным свободным слотам."""
    text = update.message.text
    chat_id = update.effective_chat.id

    if text in (texts.CREATE_SUBSCRIPTION_TEXT, texts.EDIT_SUBSCRIPTION_TEXT,
                texts.LEGACY_CREATE_SUBSCRIPTION_TEXT):
        return await initiate_subscription_creation(update, context, db=db, booking_service=booking_service)

    elif text in (texts.DELETE_SUBSCRIPTION_TEXT, texts.LEGACY_DELETE_SUBSCRIPTION_TEXT):
        session = db.get_session()
        try:
            subscription = RecurringBookingRepository(session).get_by_chat_id(chat_id)
        finally:
            session.close()

        if subscription is None:
            await update.message.reply_text(
                texts.MSG_NO_SUBSCRIPTION,
                reply_markup=keyboards.subscription_management_keyboard(
                    has_subscription=False,
                ),
            )
            return State.MANAGE_SUBSCRIPTION

        action_token = common_utils.issue_action_token(
            context,
            c.UD_SUBSCRIPTION_DELETE_TOKEN,
        )
        await update.message.reply_text(
            texts.MSG_CONFIRM_SUB_DELETE,
            reply_markup=keyboards.subscription_delete_confirmation_keyboard(
                action_token,
            ),
        )
        return State.CONFIRMING_SUBSCRIPTION_DELETE

    elif text == texts.BACK_BUTTON_TEXT:
        if context.user_data.get(c.UD_SUBSCRIPTION_RETURN_TO) == "settings":
            from .profile_edit_handlers import show_settings
            return await show_settings(update, context)
        from .start_handlers import show_booking_menu
        return await show_booking_menu(update, context)

    return State.MANAGE_SUBSCRIPTION


@inject
async def handle_subscription_delete_confirmation(
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        db: Database = Provide[Container.db],
        booking_service: BookingService = Provide[Container.booking_service],
) -> State:
    """Отключает правило, сохраняя или отменяя его будущие автозаписи."""
    query = update.callback_query
    if not (query and query.data and query.message):
        return State.CONFIRMING_SUBSCRIPTION_DELETE

    callback_parts = query.data.split(":", 2)
    if (
        len(callback_parts) != 3
        or callback_parts[0] != "subscription_delete"
        or not common_utils.consume_action_token(
        context,
        c.UD_SUBSCRIPTION_DELETE_TOKEN,
        callback_parts[2],
        )
    ):
        from .start_handlers import recover_expired_action
        return await recover_expired_action(update, context)

    action = callback_parts[1]
    if action not in {"confirm", "keep", "cancel_automatic", "cancel"}:
        from .start_handlers import recover_expired_action
        return await recover_expired_action(update, context)
    await common_utils.answer_callback_safely(query)
    if action == "cancel":
        await query.edit_message_text(texts.MSG_ACTION_CANCELED)
        await context.bot.send_message(
            update.effective_chat.id,
            texts.MSG_MANAGE_SUBSCRIPTION_MENU,
            reply_markup=keyboards.subscription_management_keyboard(
                has_subscription=True,
            ),
        )
        return State.MANAGE_SUBSCRIPTION

    if action not in {"confirm", "keep", "cancel_automatic"}:
        return State.CONFIRMING_SUBSCRIPTION_DELETE

    chat_id = update.effective_chat.id
    cancel_future_appointments = action == "cancel_automatic"
    try:
        deletion_result = await _delete_recurring_subscription(
            context,
            db,
            booking_service,
            chat_id,
            cancel_future_appointments,
        )
    except gc_services.CalendarServiceError:
        logger.exception(
            "Не удалось получить автоматические записи пользователя %s перед удалением.",
            chat_id,
        )
        await query.edit_message_text(texts.MSG_CALENDAR_UNAVAILABLE)
        await context.bot.send_message(
            chat_id,
            texts.MSG_MANAGE_SUBSCRIPTION_MENU,
            reply_markup=keyboards.subscription_management_keyboard(
                has_subscription=True,
            ),
        )
        return State.MANAGE_SUBSCRIPTION
    except DatabaseOperationError:
        logger.exception(
            "Не удалось отключить регулярную запись пользователя %s.",
            chat_id,
        )
        await query.edit_message_text(texts.MSG_SUB_DELETE_ERROR)
        await context.bot.send_message(
            chat_id,
            texts.MSG_MANAGE_SUBSCRIPTION_MENU,
            reply_markup=keyboards.subscription_management_keyboard(
                has_subscription=True,
            ),
        )
        return State.MANAGE_SUBSCRIPTION

    was_deleted = bool(deletion_result)
    if not was_deleted:
        result_text = texts.MSG_NO_SUBSCRIPTION
    elif cancel_future_appointments and isinstance(
        deletion_result,
        RecurringRuleDeletionResult,
    ):
        if deletion_result.failed:
            result_text = texts.MSG_SUB_DELETED_AUTOMATIC_CANCEL_PARTIAL.format(
                cancelled=deletion_result.cancelled,
                requested=deletion_result.requested,
                failed=deletion_result.failed,
            )
        else:
            result_text = texts.MSG_SUB_DELETED_AND_AUTOMATIC_CANCELLED.format(
                cancelled=deletion_result.cancelled,
            )

        if deletion_result.cancelled:
            user_name = context.user_data.get(c.UD_NAME, "Неизвестный")
            await booking_service.notify_admin_of_cancellation(
                context.bot,
                chat_id,
                user_name,
                "автоматические записи удалённого регулярного правила "
                f"({deletion_result.cancelled})",
            )
    else:
        result_text = texts.MSG_SUB_DELETED

    return await _finish_sub_flow(update, context, result_text)


async def handle_sub_date_selection(update: Update, context: ContextTypes.DEFAULT_TYPE) -> State:
    """Обрабатывает выбор одной из реально доступных дат."""
    query = update.callback_query
    if not (query and query.data and query.message):
        return State.CHOOSING_SUB_DATE
    await common_utils.answer_callback_safely(query)

    if query.data == "sub_date_back":
        first = context.user_data.pop(c.UD_SUBSCRIPTION_FIRST_SELECTION, None)
        if first:
            return await _show_sub_times(update, context, first["date"])
        return await _prompt_sub_frequency(update, context)

    if query.data == "cancel_to_main_menu":
        return await _finish_sub_flow(update, context, texts.MSG_ACTION_CANCELED)

    try:
        action, value = query.data.split(":", 1)
    except ValueError:
        return State.CHOOSING_SUB_DATE

    available_dates = context.user_data.get(c.UD_SUBSCRIPTION_AVAILABLE_DATES, [])
    if action == "sub_select_date" and value in available_dates:
        # _show_sub_times reads the current zone once, before loading the slots.
        return await _show_sub_times(update, context, value)
    try:
        client_timezone = read_context_timezone(context, update.effective_chat.id)
    except (SQLAlchemyError, DatabaseOperationError):
        return await _finish_sub_flow(update, context, texts.MSG_SUB_READ_ERROR)
    try:
        page = int(value) if action == "sub_date_page" else 0
    except ValueError:
        page = 0
    keyboard = keyboards.subscription_date_keyboard(available_dates, page=page, back=True)
    if keyboard is None:
        return await _refresh_sub_dates(update, context)
    prompt = _sub_date_prompt(context, client_timezone)
    await query.edit_message_text(prompt, entities=common_utils.heading_entities(prompt), reply_markup=keyboard)
    return State.CHOOSING_SUB_DATE


def _clear_sub_preview(context: ContextTypes.DEFAULT_TYPE) -> None:
    context.user_data.pop(c.UD_SUBSCRIPTION_PREVIEW, None)
    context.user_data.pop(c.UD_SUBSCRIPTION_CONFIRM_TOKEN, None)


async def _prompt_sub_frequency(update, context, notice=None):
    _clear_sub_preview(context)
    for key in (c.UD_SUBSCRIPTION_FIRST_SELECTION, c.UD_SUBSCRIPTION_DATE,
                c.UD_SUBSCRIPTION_SLOTS, c.UD_SUBSCRIPTION_AVAILABLE_DATES, c.UD_SUBSCRIPTION_FREQUENCY):
        context.user_data.pop(key, None)
    token = common_utils.issue_action_token(context, c.UD_SUBSCRIPTION_FREQUENCY_TOKEN)
    message = ("🔄 Регулярная запись\n\nКак часто вы хотите встречаться?\n"
               "Для двух встреч в неделю выберите два разных дня и время для каждого. "
               "При встречах раз в две недели отсчёт идёт от первой выбранной даты.")
    if notice:
        message = notice + "\n\n" + message
    if not update.callback_query:
        await update.message.reply_text(texts.MANAGE_SUBSCRIPTION_TEXT, reply_markup=ReplyKeyboardRemove())
    sender = update.callback_query.edit_message_text if update.callback_query else update.message.reply_text
    await sender(message, entities=common_utils.heading_entities(message),
                 reply_markup=keyboards.subscription_frequency_keyboard(token))
    return State.CHOOSING_SUB_FREQUENCY


async def handle_sub_frequency_selection(update, context):
    query = update.callback_query
    parts = query.data.split(":") if query and isinstance(query.data, str) else []
    if (len(parts) != 3 or parts[0] != "sub_frequency"
            or parts[1] not in ("weekly", "twice", "fortnightly", "cancel")
            or not common_utils.consume_action_token(context, c.UD_SUBSCRIPTION_FREQUENCY_TOKEN, parts[2])):
        from .start_handlers import recover_expired_action
        return await recover_expired_action(update, context, message=texts.MSG_SUB_CONFIRM_EXPIRED)
    await common_utils.answer_callback_safely(query)
    if parts[1] == "cancel":
        return await _finish_sub_flow(update, context, "Настройка отменена. Расписание не изменено.")
    context.user_data[c.UD_SUBSCRIPTION_FREQUENCY] = parts[1]
    return await _refresh_sub_dates(update, context)


def _sub_date_prompt(context, client_timezone=None):
    first = context.user_data.get(c.UD_SUBSCRIPTION_FIRST_SELECTION)
    if first:
        return ("🔄 Два раза в неделю · вторая встреча\n\n"
                f"Первая:\n{_subscription_moment(first['date'], first['time'], client_timezone)}\n\n"
                f"Выберите вторую дату {schedule_timezone_phrase()} в ближайшие 6 дней после первой встречи. "
                f"Далее оба дня и времени {schedule_timezone_phrase()} будут повторяться каждую неделю.\n\n"
                + _recurring_timezone_note(client_timezone))
    frequency = context.user_data.get(c.UD_SUBSCRIPTION_FREQUENCY, "weekly")
    label = {"weekly": "Раз в неделю", "twice": "Два раза в неделю", "fortnightly": "Раз в две недели"}[frequency]
    return (f"🔄 {label}\n\nВыберите дату первой встречи {schedule_timezone_phrase()}. "
            "Здесь только даты со свободным временем:\n\n" + booking_timezone_label(client_timezone))


def _sub_date_range(context):
    today = datetime.datetime.now(DEFAULT_TIMEZONE).date()
    end = today + datetime.timedelta(days=MAX_MANUAL_BOOKING_DAYS_AHEAD - 1)
    first = context.user_data.get(c.UD_SUBSCRIPTION_FIRST_SELECTION)
    if first:
        day = datetime.date.fromisoformat(first["date"])
        return max(today, day + datetime.timedelta(days=1)), min(end, day + datetime.timedelta(days=6))
    return today, end


async def _finish_sub_flow(update, context, message: str) -> State:
    parent = context.user_data.get(c.UD_SUBSCRIPTION_RETURN_TO)
    common_utils.clear_user_conversation_data(context)
    if update.callback_query:
        delivered = False
        query_message = getattr(update.callback_query, "message", None)
        if ((query_message is not None and getattr(query_message, "is_accessible", True))
                or getattr(update.callback_query, "inline_message_id", None)):
            try:
                await update.callback_query.edit_message_text(message)
                delivered = True
            except TelegramError as error:
                logger.warning("subscription_exit_edit_failed error_type=%s", type(error).__name__)
        if not delivered:
            # A deleted/inaccessible old screen must not prevent returning to
            # its parent. Do not catch TypeError: unexpected programming errors
            # are different from the explicit inaccessible-message case above.
            await context.bot.send_message(chat_id=update.effective_chat.id, text=message)
    else:
        await update.effective_message.reply_text(message)
    if parent == "settings":
        from .profile_edit_handlers import show_settings
        return await show_settings(update, context)
    await context.bot.send_message(
        update.effective_chat.id,
        texts.MSG_CHOOSE_ACTION,
        reply_markup=keyboards.main_menu_keyboard(update.effective_chat.id),
    )
    return State.CHOOSING


async def _refresh_sub_dates(update, context) -> State:
    _clear_sub_preview(context)
    anchor = context.user_data.pop(c.UD_SUBSCRIPTION_DATE, None)
    context.user_data.pop(c.UD_SUBSCRIPTION_SLOTS, None)
    start, end = _sub_date_range(context)
    try:
        client_timezone = read_context_timezone(context, update.effective_chat.id)
        slots_by_date = await gc_services.get_free_slots_for_date_range(
            start, end, **common_utils.calendar_availability_options(context),
        ) if start <= end else {}
    except gc_services.CalendarServiceError:
        return await _finish_sub_flow(update, context, texts.MSG_CALENDAR_UNAVAILABLE)
    except (SQLAlchemyError, DatabaseOperationError):
        return await _finish_sub_flow(update, context, texts.MSG_SUB_READ_ERROR)
    dates = sorted(date for date, slots in slots_by_date.items() if slots and start.isoformat() <= date <= end.isoformat())
    context.user_data[c.UD_SUBSCRIPTION_AVAILABLE_DATES] = dates
    keyboard = keyboards.subscription_date_keyboard(dates, page=keyboards.date_page_index(dates, anchor), back=True)
    if keyboard is None:
        first = context.user_data.pop(c.UD_SUBSCRIPTION_FIRST_SELECTION, None)
        if first:
            return await _prompt_sub_frequency(update, context,
                "Для второй встречи в ближайшие 6 дней нет свободных дат. "
                "Выберите периодичность и первую дату заново. Ничего не сохранено.",
            )
        return await _finish_sub_flow(update, context, texts.MSG_NO_SUB_DATES)
    prompt = _sub_date_prompt(context, client_timezone)
    await update.callback_query.edit_message_text(
        prompt, entities=common_utils.heading_entities(prompt), reply_markup=keyboard,
    )
    return State.CHOOSING_SUB_DATE


async def _show_sub_times(update, context, value: str) -> State:
    _clear_sub_preview(context)
    query = update.callback_query
    available_dates = context.user_data.get(c.UD_SUBSCRIPTION_AVAILABLE_DATES, [])
    try:
        client_timezone = read_context_timezone(context, update.effective_chat.id)
        selected_date = datetime.datetime.strptime(value, "%Y-%m-%d").date()
        slots = await gc_services.get_free_slots(value, **common_utils.calendar_availability_options(context))
    except ValueError:
        return State.CHOOSING_SUB_DATE
    except gc_services.CalendarServiceError:
        return await _finish_sub_flow(update, context, texts.MSG_CALENDAR_UNAVAILABLE)
    except (SQLAlchemyError, DatabaseOperationError):
        return await _finish_sub_flow(update, context, texts.MSG_SUB_READ_ERROR)

    time_keyboard = keyboards.subscription_time_keyboard(
        slots, twice=bool(context.user_data.get(c.UD_SUBSCRIPTION_FIRST_SELECTION)),
        date_str=value, client_timezone=client_timezone,
    )
    if time_keyboard is None:
        remaining_dates = [date for date in available_dates if date != value]
        context.user_data[c.UD_SUBSCRIPTION_AVAILABLE_DATES] = remaining_dates
        remaining_keyboard = keyboards.subscription_date_keyboard(
            remaining_dates, page=keyboards.date_page_index(remaining_dates, value), back=True,
        )
        if remaining_keyboard is None:
            return await _finish_sub_flow(update, context, texts.MSG_NO_SUB_DATES)
        await query.edit_message_text(
            "На этот день свободного времени уже нет. Выберите другую дату.", reply_markup=remaining_keyboard,
        )
        return State.CHOOSING_SUB_DATE

    context.user_data[c.UD_SUBSCRIPTION_DATE] = value
    context.user_data[c.UD_SUBSCRIPTION_SLOTS] = slots
    prompt = texts.MSG_CHOOSE_SUB_TIME.format(
        date=format_booking_date(selected_date.isoformat(), relative=False),
    ) + "\n\n" + _recurring_timezone_note(client_timezone) + "\n\n" + slot_choice_hint(slots)
    await query.edit_message_text(prompt, entities=common_utils.heading_entities(prompt), reply_markup=time_keyboard)
    return State.CHOOSING_SUB_TIME


@inject
async def handle_sub_time_selection(
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        db: Database = Provide[Container.db],
) -> State:
    """Показывает предварительное расписание без изменений в календаре и БД."""
    query = update.callback_query
    if not (query and query.data and query.message and update.effective_chat):
        return State.CHOOSING_SUB_TIME
    await common_utils.answer_callback_safely(query)

    chat_id = update.effective_chat.id
    action = _callback_value(query.data, "sub_time")
    if action is None:
        return State.CHOOSING_SUB_TIME

    if action == "back":
        return await _refresh_sub_dates(update, context)

    if action == "restart":
        context.user_data.pop(c.UD_SUBSCRIPTION_FIRST_SELECTION, None)
        return await _refresh_sub_dates(update, context)

    if action == "cancel":
        return await _finish_sub_flow(update, context, texts.MSG_ACTION_CANCELED)

    selected_time = action
    try:
        client_timezone = read_context_timezone(context, chat_id)
    except (SQLAlchemyError, DatabaseOperationError):
        return await _finish_sub_flow(update, context, texts.MSG_SUB_READ_ERROR)
    selected_date_str = context.user_data.get(c.UD_SUBSCRIPTION_DATE)
    selected_slots = context.user_data.get(c.UD_SUBSCRIPTION_SLOTS, [])
    selected_slot = next(
        (slot for slot in selected_slots if slot.get("time_str") == selected_time),
        None,
    )
    if selected_date_str and selected_slot is None:
        try:
            formatted_date = format_booking_date(selected_date_str, relative=False)
        except ValueError:
            formatted_date = selected_date_str
        await query.edit_message_text(
            texts.MSG_CHOOSE_SUB_TIME.format(date=formatted_date)
            + "\n\n" + _recurring_timezone_note(client_timezone) + "\n\n" + slot_choice_hint(selected_slots),
            reply_markup=keyboards.subscription_time_keyboard(
                selected_slots, twice=bool(context.user_data.get(c.UD_SUBSCRIPTION_FIRST_SELECTION)),
                date_str=selected_date_str, client_timezone=client_timezone,
            ),
        )
        return State.CHOOSING_SUB_TIME

    if not selected_date_str:
        return await _finish_sub_flow(update, context, texts.MSG_ERROR_SESSION_INFO_NOT_FOUND)

    try:
        selected_date = datetime.datetime.strptime(
            selected_date_str,
            "%Y-%m-%d",
        ).date()
    except ValueError:
        return await _finish_sub_flow(update, context, texts.MSG_ERROR_SESSION_INFO_NOT_FOUND)

    frequency = context.user_data.get(c.UD_SUBSCRIPTION_FREQUENCY, "weekly")
    selection = {"date": selected_date_str, "time": selected_time, "slot": deepcopy(selected_slot)}
    first = context.user_data.get(c.UD_SUBSCRIPTION_FIRST_SELECTION)
    if frequency == "twice" and not first:
        context.user_data[c.UD_SUBSCRIPTION_FIRST_SELECTION] = selection
        return await _refresh_sub_dates(update, context)
    if frequency == "twice":
        first_date = datetime.date.fromisoformat(first["date"])
        if not 1 <= (selected_date - first_date).days <= 6:
            return await _refresh_sub_dates(update, context)

    try:
        current_rule = _subscription_snapshot(db, chat_id)
    except DatabaseOperationError:
        logger.exception("Не удалось прочитать правило для подтверждения %s.", chat_id)
        return await _finish_sub_flow(update, context, texts.MSG_SUB_READ_ERROR)

    preview = {**(first if frequency == "twice" else selection),
               "previous_rule": current_rule, "frequency": frequency}
    if frequency == "twice":
        preview["second"] = selection
    schedule = _schedule_from_preview(preview)
    context.user_data[c.UD_SUBSCRIPTION_PREVIEW] = preview
    token = common_utils.issue_action_token(context, c.UD_SUBSCRIPTION_CONFIRM_TOKEN)
    lines = [
        "🔄 Регулярная запись · подтверждение", "", "Проверьте расписание",
        "📅 Первая встреча:", _subscription_moment(preview['date'], preview['time'], client_timezone),
        "", f"Расписание {schedule_timezone_phrase()}: " + format_schedule(schedule),
        "", _recurring_timezone_note(client_timezone), "",
    ]
    if frequency == "twice":
        lines.extend(["Вторая встреча по расписанию:\n"
                      + _subscription_moment(selection['date'], selection['time'], client_timezone),
                      "Сразу создаётся первая встреча. О создании остальных сообщу отдельно.", ""])
    if current_rule and current_rule[1:] != schedule_signature(schedule):
        lines.extend([
            f"Прежнее расписание {schedule_timezone_phrase()}: {format_schedule(rule_from_snapshot(current_rule))}.",
            "Будущие автозаписи прежнего расписания отменятся. Обычные записи сохранятся, "
            "включая первую, если она создана вручную.", "",
        ])
    lines.extend([
        f"Общий лимит — {MAX_ACTIVE_BOOKINGS} будущих записей, включая обычные. "
        "Следующие встречи добавляются по мере освобождения лимита.",
        "Следующие встречи создаются при наличии свободных слотов. "
        "Список подтверждённых встреч — в разделе «Мои записи».",
        "Пока вы не подтвердили, записи и расписание не меняются.",
    ])
    await query.edit_message_text(
        "\n".join(lines), reply_markup=keyboards.subscription_confirmation_keyboard(token, twice=frequency == "twice"),
    )
    return State.CONFIRMING_SUBSCRIPTION


def _schedule_from_preview(preview):
    second = preview["second"] if preview.get("frequency") == "twice" else {}
    return schedule_from_selection(preview.get("frequency", "weekly"), preview["date"], preview["time"],
                                   second_date=second.get("date"), second_time=second.get("time"))


def _valid_sub_preview(preview: object) -> bool:
    """Не допускает изменения календаря по неполному снимку подтверждения."""
    if not isinstance(preview, dict):
        return False
    try:
        selected_date = datetime.date.fromisoformat(preview["date"])
        selected_time = datetime.time.fromisoformat(preview["time"])
    except (KeyError, TypeError, ValueError):
        return False
    if selected_date.isoformat() != preview["date"] or selected_time.strftime("%H:%M") != preview["time"]:
        return False
    slot, rule = preview.get("slot"), preview.get("previous_rule")
    try:
        _schedule_from_preview(preview)
        if rule:
            rule_from_snapshot(rule)
        if preview.get("frequency") == "twice":
            second = preview["second"]
            if not _valid_sub_preview({**second, "previous_rule": (), "frequency": "weekly"}):
                return False
    except (KeyError, TypeError, ValueError):
        return False
    return (
        isinstance(slot, dict)
        and all(isinstance(slot.get(key), str) and slot[key] for key in ("event_id", "etag", "time_str"))
        and slot["time_str"] == preview["time"]
        and all(
            isinstance(slot.get(key), dict)
            and isinstance(slot[key].get("dateTime"), str) and slot[key]["dateTime"]
            for key in ("start_obj", "end_obj")
        )
        and isinstance(rule, tuple)
        and (not rule or (
            len(rule) in (3, 7) and type(rule[0]) is int and rule[0] > 0
            and type(rule[1]) is int and 0 <= rule[1] <= 6 and isinstance(rule[2], str) and bool(rule[2])
        ))
    )


async def _confirmed_sub_slot(preview: dict, context: ContextTypes.DEFAULT_TYPE) -> dict:
    """Повторно проверяет выбранный слот до отмены встреч прежнего расписания."""
    selected_slot = preview["slot"]
    fresh_slots = await gc_services.get_free_slots(preview["date"], **common_utils.calendar_availability_options(context))
    for slot in fresh_slots:
        if (
            slot.get("event_id") == selected_slot["event_id"]
            and slot.get("time_str") == preview["time"]
            and slot.get("etag") == selected_slot["etag"]
        ):
            return slot
    raise gc_services.CalendarConflictError("Выбранный слот уже недоступен.")


async def _create_confirmed_subscription(
        update: Update, context: ContextTypes.DEFAULT_TYPE,
        db: Database, booking_service: BookingService, preview: dict,
) -> tuple[RecurringRuleReplacementResult | None, dict]:
    """Применяет снимок через общий планировщик с проверкой старого правила под блокировкой."""
    chat_id = update.effective_chat.id
    if not await meeting_history.completed_session(db, chat_id):
        raise booking_policy.BookingRestricted(booking_policy.FIRST_SESSION_REQUIRED)
    fresh_slot = await _confirmed_sub_slot(preview, context)
    if not _has_recurring_subscription(db, chat_id) and await booking_service.check_booking_limit(chat_id):
        raise BookingLimitReachedError("Достигнут лимит активных записей.")

    try:
        await update.callback_query.edit_message_text("Идёт создание первой регулярной записи...")
    except TelegramError:
        logger.warning("Could not show recurring booking progress.")
    scheduler_service = (getattr(context, "bot_data", None) or {}).get("scheduler_service")
    replace = getattr(scheduler_service, "replace_recurring_booking", None)
    if replace is None:
        replace = RecurringBookingScheduler(db, booking_service).replace_subscription_and_book
    extra = {key: value for key, value in _schedule_from_preview(preview).items()
             if key not in ("day_of_week", "time")}
    if preview.get("frequency") == "twice":
        extra["second_slot_info"] = preview["second"]["slot"]
    result = await replace(
        chat_id=chat_id,
        day_of_week=datetime.date.fromisoformat(preview["date"]).weekday(),
        time=preview["time"],
        user_name=context.user_data[c.UD_NAME],
        telegram_contact=context.user_data.get(c.UD_TELEGRAM_CONTACT),
        slot_info=preview["slot"],
        expected_rule=preview["previous_rule"],
        **extra,
    )
    return result, fresh_slot


async def _report_sub_creation(
        update: Update, context: ContextTypes.DEFAULT_TYPE, booking_service: BookingService,
        preview: dict, replacement_result: RecurringRuleReplacementResult | None, fresh_slot: dict,
        client_timezone=None,
) -> State:
    """Сообщает о сохранённом расписании, не повторяя запись при ошибках доставки."""
    chat_id = update.effective_chat.id
    notifications = context.bot_data.get("notifications")
    notification_key = getattr(replacement_result, "notification_key", "")
    status = getattr(replacement_result, "status", "success")
    if status != "success":
        message = {
            "pending": "Изменение регулярного расписания ещё проверяется. Бот завершит его автоматически; "
                       "пока не создавайте повторную запись.",
            "review": "Изменение расписания требует проверки терапевтом. Не повторяйте действие: "
                      "бот сохранил сведения для проверки.",
            "unchanged": "Новое время стало недоступно. Прежнее расписание сохранено. Выберите другое время.",
        }.get(status, "Состояние изменения расписания ещё проверяется. Не повторяйте запись сразу.")
        state = await _finish_sub_flow(update, context, message)
        if notifications is not None and notification_key:
            from ..notifications import acknowledge_confirmation
            acknowledge_confirmation(notifications, notification_key)
        return state
    success_text = texts.MSG_SUB_CREATED.format(
        date=format_booking_date(preview["date"], relative=False),
        day=texts.DAYS_OF_WEEK_RU[datetime.date.fromisoformat(preview["date"]).weekday()],
        time=preview["time"],
    ) + "\n\n" + _recurring_timezone_note(client_timezone)
    if preview.get("frequency", "weekly") != "weekly":
        success_text = (
            "✅ Регулярная запись настроена\n\n"
            f"Первая встреча: {format_booking_date(preview['date'], relative=False)}, {preview['time']}.\n\n"
            + format_schedule(_schedule_from_preview(preview)) + "\n\n"
            "Следующие встречи добавятся при наличии свободного времени. Проверить — в «Моих записях».\n\n"
            + _recurring_timezone_note(client_timezone)
        )
    if client_timezone and client_timezone != DEFAULT_TIMEZONE.zone:
        success_text = (
            "✅ Регулярная запись настроена\n\nПервая встреча:\n"
            + format_booking_moment(preview["date"], preview["time"], client_timezone)
            + f"\n\nРасписание {schedule_timezone_phrase()}: " + format_schedule(_schedule_from_preview(preview))
            + "\n\n" + _recurring_timezone_note(client_timezone)
            + "\n\nСледующие встречи добавятся при наличии свободного времени. Проверить — в «Моих записях»."
        )
    parent = context.user_data.get(c.UD_SUBSCRIPTION_RETURN_TO)
    try:
        _schedule_recurring_refresh(context, chat_id)
        # The durable replacement service already queued its final notifications.
        # Keep the legacy fallback for integrations without an outbox.
        if not (notification_key and notifications is not None):
            if replacement_result is not None and replacement_result.cancelled_old_appointments:
                await booking_service.notify_admin_of_cancellation(
                    context.bot, chat_id, context.user_data[c.UD_NAME],
                    "автоматические записи прежнего регулярного правила "
                    f"({replacement_result.cancelled_old_appointments})",
                )
            await booking_service.notify_admin_of_new_booking(
                context.bot, chat_id, context.user_data[c.UD_NAME],
                context.user_data.get(c.UD_TELEGRAM_CONTACT), fresh_slot,
            )
        common_utils.clear_user_conversation_data(context)
        await context.bot.send_message(chat_id, success_text)
        if parent != "settings":
            await context.bot.send_message(
                chat_id, "Что вы хотите сделать дальше?",
                reply_markup=keyboards.main_menu_keyboard(chat_id),
            )
    except Exception:
        logger.exception("Расписание пользователя %s сохранено, но не удалось завершить уведомления.", chat_id)
        common_utils.clear_user_conversation_data(context)
        await context.bot.send_message(
            chat_id, success_text, reply_markup=keyboards.main_menu_keyboard(chat_id),
        )
    if notifications is not None:
        from ..notifications import acknowledge_confirmation
        acknowledge_confirmation(notifications, notification_key or BookingService.booking_client_notification_key(preview["slot"]))
    if parent == "settings":
        from .profile_edit_handlers import show_settings
        return await show_settings(update, context)
    return State.CHOOSING


def _sub_creation_error_message(error: Exception, chat_id: int) -> str:
    """Отдельно сообщает о конфликтах, частичном сохранении и неопределённой записи."""
    if isinstance(error, (SQLAlchemyError, DatabaseOperationError)):
        logger.error("Recurring booking result check failed: error_type=%s", type(error).__name__)
        return "Не удалось проверить результат изменения расписания. Не повторяйте запись сразу: проверьте встречи позже или свяжитесь с терапевтом."
    if isinstance(error, RecurringRuleChangedError):
        return texts.MSG_SUB_RULE_CHANGED
    if isinstance(error, booking_policy.BookingRestricted):
        return str(error)
    if isinstance(error, BookingLimitReachedError):
        return texts.MSG_BOOKING_LIMIT_REACHED.format(limit=MAX_ACTIVE_BOOKINGS)
    if isinstance(error, gc_services.CalendarWriteUncertainError):
        return texts.MSG_CALENDAR_WRITE_UNCERTAIN
    if isinstance(error, gc_services.CalendarConflictError):
        return texts.MSG_SUB_TIME_NOT_AVAILABLE
    if isinstance(error, gc_services.CalendarServiceError):
        return texts.MSG_CALENDAR_UNAVAILABLE
    logger.exception("Не удалось подготовить или создать регулярную запись пользователя %s.", chat_id)
    return texts.MSG_BOOKING_UNEXPECTED_ERROR


@inject
async def handle_sub_booking_confirmation(
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        db: Database = Provide[Container.db],
        booking_service: BookingService = Provide[Container.booking_service],
) -> State:
    """Проверяет одноразовое подтверждение и направляет пользователя в нужный этап."""
    from .start_handlers import recover_expired_action

    query = update.callback_query
    if not (query and query.data and query.message and update.effective_chat):
        return State.CONFIRMING_SUBSCRIPTION
    parts = query.data.split(":")
    preview = context.user_data.get(c.UD_SUBSCRIPTION_PREVIEW)
    if (
        len(parts) != 3 or parts[0] != "sub_booking"
        or parts[1] not in {"confirm", "time", "date", "restart", "cancel"}
        or not _valid_sub_preview(preview)
        or not common_utils.consume_action_token(context, c.UD_SUBSCRIPTION_CONFIRM_TOKEN, parts[2])
    ):
        return await recover_expired_action(update, context, message=texts.MSG_SUB_CONFIRM_EXPIRED)
    _clear_sub_preview(context)
    await common_utils.answer_callback_safely(query)
    if parts[1] == "cancel":
        return await _finish_sub_flow(
            update, context, "Настройка отменена. Записи и расписание не изменены.",
        )
    if parts[1] == "date":
        return await _refresh_sub_dates(update, context)
    if parts[1] == "restart":
        context.user_data.pop(c.UD_SUBSCRIPTION_FIRST_SELECTION, None)
        return await _refresh_sub_dates(update, context)
    if parts[1] == "time":
        return await _show_sub_times(update, context, preview.get("second", preview)["date"])
    if not context.user_data.get(c.UD_NAME):
        return await _finish_sub_flow(update, context, texts.MSG_ERROR_SESSION_INFO_NOT_FOUND)

    try:
        # Resolve presentation before the write, so a preference read failure
        # cannot turn an already completed booking into an apparent failure.
        client_timezone = read_context_timezone(context, update.effective_chat.id)
        result, fresh_slot = await _create_confirmed_subscription(update, context, db, booking_service, preview)
    except Exception as error:
        return await _finish_sub_flow(update, context, _sub_creation_error_message(error, update.effective_chat.id))
    return await _report_sub_creation(update, context, booking_service, preview, result, fresh_slot, client_timezone)
