"""Обработчики сценария создания записи."""

import logging
import datetime
from copy import deepcopy
from typing import Union
from dependency_injector.wiring import inject, Provide

from telegram import ReplyKeyboardRemove, Update
from telegram.ext import ContextTypes
from telegram.error import BadRequest, TelegramError
from sqlalchemy.exc import SQLAlchemyError

from ..containers import Container
from ..config import (DEFAULT_TIMEZONE, BOOKING_LEAD_TIME_HOURS,
                      MAX_MANUAL_BOOKING_DAYS_AHEAD,
                      MAX_ACTIVE_BOOKINGS)
from ..booking_presentation import booking_timezone_label, format_booking_date, slot_choice_hint
from .. import google_calendar_services as gc_services
from .. import booking_policy, texts
from ..services import BookingLimitReachedError, BookingService
from ..repositories import DatabaseOperationError
from ..client_timezones import read_context_timezone, format_slot_time
from .states import State
from . import common_utils
from . import constants as c
from .. import bot_keyboards as keyboards
logger = logging.getLogger(__name__)


def _clear_booking_confirmation(context):
    context.user_data.pop(c.UD_BOOKING_SLOT, None)
    context.user_data.pop(c.UD_BOOKING_CONFIRM_TOKEN, None)


def _time_prompt(date_str: str, slots: list[dict], client_timezone=None) -> str:
    hint = slot_choice_hint(slots)
    return texts.MSG_BOOKING_CHOOSE_TIME.format(
        date=format_booking_date(date_str, relative=False),
        timezone=booking_timezone_label(client_timezone),
    ) + "\n\n" + hint


def _date_prompt():
    return texts.MSG_CHOOSE_DATE_PROMPT + "\n\n" + booking_timezone_label()


async def _finish_with_notice(update, context, notice):
    """Заменяем индикатор ожидания итогом и обязательно возвращаем нижнюю клавиатуру."""
    try:
        await update.callback_query.edit_message_text(notice)
    except TelegramError:
        return await common_utils.show_main_menu(update, context, notice)
    return await common_utils.show_main_menu(update, context)


async def _timezone_error(update, context):
    return await _finish_with_notice(
        update, context, "Не удалось прочитать часовой пояс. Проверьте его в «Мой профиль» → «Мои настройки».",
    )


def _display_timezone(context, chat_id):
    """No cached profile: returning from settings immediately uses the new zone."""
    return read_context_timezone(context, chat_id)


def _display_time(date_str, time_str, client_timezone):
    # Preserve the existing compact Moscow-only confirmation for the default.
    return (format_slot_time(date_str, time_str, client_timezone)
            if client_timezone != DEFAULT_TIMEZONE.zone else time_str)


def _booking_date_range():
    """One inclusive calendar horizon for the picker, typed dates and confirmation."""
    today = datetime.datetime.now(DEFAULT_TIMEZONE).date()
    return today, today + datetime.timedelta(days=MAX_MANUAL_BOOKING_DAYS_AHEAD - 1)


async def _load_booking_dates(context):
    today, last_date = _booking_date_range()
    slots_by_date = await gc_services.get_free_slots_for_date_range(
        today, last_date, **common_utils.calendar_availability_options(context),
    )
    available_dates = sorted(date for date, slots in slots_by_date.items() if slots)
    context.user_data[c.UD_AVAILABLE_DATES] = available_dates
    return available_dates


async def _return_to_booking_dates(query, context) -> State:
    _clear_booking_confirmation(context)
    anchor = context.user_data.pop(c.UD_SELECTED_DATE, None)
    context.user_data.pop(c.UD_SLOTS, None)
    available_dates = await _load_booking_dates(context)
    keyboard = keyboards.create_date_inline_keyboard(available_dates, keyboards.date_page_index(available_dates, anchor))
    if keyboard is None:
        await query.edit_message_text(texts.MSG_NO_DATES_FOR_BOOKING_LEAD_TIME,
                                      reply_markup=keyboards.waitlist_entry_keyboard())
        await context.bot.send_message(
            query.message.chat.id, texts.MSG_CHOOSE_ACTION,
            reply_markup=keyboards.main_menu_keyboard(query.message.chat.id),
        )
        return State.CHOOSING
    prompt = _date_prompt()
    await query.edit_message_text(prompt, entities=common_utils.heading_entities(prompt), reply_markup=keyboard)
    return State.DATE


async def _return_to_booking_times(query, context) -> State:
    _clear_booking_confirmation(context)
    date_str = context.user_data.get(c.UD_SELECTED_DATE)
    if not date_str:
        return await _return_to_booking_dates(query, context)
    slots = await gc_services.get_free_slots(date_str, **common_utils.calendar_availability_options(context))
    if not slots:
        await context.bot.send_message(
            query.message.chat.id,
            texts.MSG_NO_SLOTS_FOR_DATE.format(
                date=format_booking_date(date_str), lead_time=BOOKING_LEAD_TIME_HOURS,
            ),
        )
        return await _return_to_booking_dates(query, context)
    context.user_data[c.UD_SLOTS] = slots
    client_timezone = _display_timezone(context, query.message.chat.id)
    prompt = _time_prompt(date_str, slots, client_timezone)
    await query.edit_message_text(
        prompt, entities=common_utils.heading_entities(prompt), reply_markup=keyboards.create_time_inline_keyboard(
            slots, date_str=date_str, client_timezone=client_timezone,
        ),
    )
    return State.TIME


def _parse_booking_date(text, today, last_date):
    """Короткая дата относится к следующему году только на стыке лет в окне записи."""
    normalized = text.replace("-", ".") if "." not in text else text
    short = normalized.count(".") == 1
    try:
        parsed = datetime.datetime.strptime(
            f"{normalized}.{today.year}" if short else normalized, "%d.%m.%Y",
        ).date()
        if short and parsed < today and last_date.year > today.year:
            candidate = parsed.replace(year=last_date.year)
            if candidate <= last_date:
                return candidate
        return parsed
    except ValueError:
        return None


async def handle_manual_date_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> State:
    """Обрабатывает ручной ввод даты пользователем."""
    if not (update.message and update.message.text):
        return State.DATE

    date_text = update.message.text.strip()
    if date_text in (texts.BACK_BUTTON_TEXT, texts.CANCEL_ACTION_TEXT):
        common_utils.clear_user_conversation_data(context)
        await update.message.reply_text(
            texts.MSG_BOOKING_NOT_CREATED, reply_markup=keyboards.main_menu_keyboard(update.effective_chat.id),
        )
        return State.CHOOSING
    today, max_date = _booking_date_range()
    parsed_date = _parse_booking_date(date_text, today, max_date)
    if parsed_date is None:
        await update.message.reply_text(texts.MSG_INVALID_DATE_FORMAT)
        return State.DATE

    if parsed_date < today:
        await update.message.reply_text(texts.MSG_INVALID_DATE_PAST)
        return State.DATE

    if parsed_date > max_date:
        await update.message.reply_text(texts.MSG_INVALID_DATE_TOO_FAR)
        return State.DATE

    date_str = parsed_date.strftime("%Y-%m-%d")
    try:
        client_timezone = _display_timezone(context, update.effective_chat.id)
        slots_data = await gc_services.get_free_slots(date_str, **common_utils.calendar_availability_options(context))
    except (SQLAlchemyError, DatabaseOperationError):
        await update.message.reply_text("Не удалось прочитать часовой пояс. Попробуйте выбрать дату ещё раз.")
        return State.DATE
    except gc_services.CalendarServiceError:
        await update.message.reply_text(texts.MSG_CALENDAR_UNAVAILABLE)
        return State.DATE

    if not slots_data:
        formatted_date_for_msg = parsed_date.strftime("%d-%m-%Y")
        await update.message.reply_text(
            texts.MSG_NO_SLOTS_FOR_DATE.format(date=formatted_date_for_msg, lead_time=BOOKING_LEAD_TIME_HOURS))
        return State.DATE

    _clear_booking_confirmation(context)
    context.user_data[c.UD_SELECTED_DATE] = date_str
    context.user_data[c.UD_SLOTS] = slots_data
    time_keyboard = keyboards.create_time_inline_keyboard(slots_data, date_str=date_str, client_timezone=client_timezone)
    prompt = _time_prompt(date_str, slots_data, client_timezone)
    await update.message.reply_text(
        text=prompt, entities=common_utils.heading_entities(prompt),
        reply_markup=time_keyboard
    )
    return State.TIME


async def handle_date_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> Union[State, int]:
    query = update.callback_query
    if not query:
        return State.DATE
    await common_utils.answer_callback_safely(query)

    try:
        if not query.message or not query.data:
            return State.DATE
        chat_id = query.message.chat.id

        if query.data == "cancel_to_main_menu":
            await query.edit_message_text(texts.MSG_ACTION_CANCELED)
            await context.bot.send_message(chat_id, texts.MSG_RETURN_TO_MAIN_MENU,
                                           reply_markup=keyboards.main_menu_keyboard(update.effective_chat.id))
            common_utils.clear_user_conversation_data(context)
            return State.CHOOSING

        action, value = query.data.split(":", 1)

        if action == "date_page":
            page = int(value)
            available_dates = context.user_data.get(c.UD_AVAILABLE_DATES, [])
            new_keyboard = keyboards.create_date_inline_keyboard(available_dates, page=page)
            if new_keyboard:
                prompt = _date_prompt()
                await query.edit_message_text(
                    text=prompt, entities=common_utils.heading_entities(prompt), reply_markup=new_keyboard,
                )
            return State.DATE

        elif action == "select_date":
            date_str = value
            if date_str not in context.user_data.get(c.UD_AVAILABLE_DATES, []):
                return await _return_to_booking_dates(query, context)
            slots_data = await gc_services.get_free_slots(date_str, **common_utils.calendar_availability_options(context))
            if not slots_data:
                dates = [day for day in context.user_data[c.UD_AVAILABLE_DATES] if day != date_str]
                context.user_data[c.UD_AVAILABLE_DATES] = dates
                if not dates:
                    return await _return_to_booking_dates(query, context)
                prompt = texts.MSG_NO_SLOTS_FOR_DATE.format(
                    date=format_booking_date(date_str), lead_time=BOOKING_LEAD_TIME_HOURS,
                )
                await query.edit_message_text(
                    prompt, reply_markup=keyboards.create_date_inline_keyboard(
                        dates, keyboards.date_page_index(dates, date_str),
                    ),
                )
                return State.DATE

            _clear_booking_confirmation(context)
            context.user_data[c.UD_SELECTED_DATE] = date_str
            context.user_data[c.UD_SLOTS] = slots_data
            client_timezone = _display_timezone(context, chat_id)
            time_keyboard = keyboards.create_time_inline_keyboard(
                slots_data, date_str=date_str, client_timezone=client_timezone,
            )
            prompt = _time_prompt(date_str, slots_data, client_timezone)
            await query.edit_message_text(
                text=prompt, entities=common_utils.heading_entities(prompt),
                reply_markup=time_keyboard
            )
            return State.TIME

    except (SQLAlchemyError, DatabaseOperationError):
        return await _timezone_error(update, context)
    except gc_services.CalendarServiceError:
        return await _finish_with_notice(update, context, texts.MSG_CALENDAR_UNAVAILABLE)
    except Exception as e:
        if isinstance(e, BadRequest) and "Message is not modified" in str(e):
            logger.debug("Ignoring 'Message is not modified' error.")
        else:
            logger.error(f"Ошибка в handle_date_callback: {e}", exc_info=True)
        return State.DATE
    return State.DATE


async def handle_time_callback(
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
) -> Union[State, int]:
    """Выбор времени только показывает подтверждение, не изменяя календарь."""
    query = update.callback_query
    if not (query and query.message and query.data):
        return State.TIME
    await common_utils.answer_callback_safely(query)
    chat_id = query.message.chat.id
    try:
        if query.data == "cancel_to_main_menu":
            await query.edit_message_text(texts.MSG_BOOKING_NOT_CREATED)
            await context.bot.send_message(chat_id, texts.MSG_RETURN_TO_MAIN_MENU,
                                           reply_markup=keyboards.main_menu_keyboard(update.effective_chat.id))
            common_utils.clear_user_conversation_data(context)
            return State.CHOOSING

        if query.data == "booking_back_dates":
            return await _return_to_booking_dates(query, context)

        action, value = query.data.split(":", 1)
        if action == "select_time":
            user_name = context.user_data.get(c.UD_NAME)
            date_str = context.user_data.get(c.UD_SELECTED_DATE)
            slots_data = context.user_data.get(c.UD_SLOTS, [])
            slot_info = next((slot for slot in slots_data if slot['time_str'] == value), None)
            if not all([user_name, date_str, slot_info]):
                from .start_handlers import recover_expired_action
                return await recover_expired_action(
                    update, context, query_answered=True,
                    message=texts.MSG_BOOKING_CONFIRM_EXPIRED,
                )
            # Сохраняем именно показанный слот и его версию для финальной записи.
            client_timezone = _display_timezone(context, chat_id)
            context.user_data[c.UD_BOOKING_SLOT] = deepcopy(slot_info)
            token = common_utils.issue_action_token(context, c.UD_BOOKING_CONFIRM_TOKEN)
            prompt = texts.MSG_BOOKING_CONFIRM.format(
                date=format_booking_date(date_str, relative=False),
                time=_display_time(date_str, value, client_timezone),
                name=user_name, timezone=booking_timezone_label(client_timezone),
            )
            await query.edit_message_text(
                prompt, entities=common_utils.heading_entities(prompt),
                reply_markup=keyboards.booking_confirmation_keyboard(token),
            )
            return State.CONFIRMING_BOOKING
    except (SQLAlchemyError, DatabaseOperationError):
        return await _timezone_error(update, context)
    except gc_services.CalendarServiceError:
        return await _finish_with_notice(update, context, texts.MSG_CALENDAR_UNAVAILABLE)
    return State.TIME


@inject
async def handle_booking_confirmation(
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        booking_service: BookingService = Provide[Container.booking_service],
) -> State:
    query = update.callback_query
    if not (query and query.message and query.data):
        return State.CONFIRMING_BOOKING
    chat_id = query.message.chat.id
    action, separator, token = query.data.partition(":")
    slot_info = context.user_data.get(c.UD_BOOKING_SLOT)
    date_str = context.user_data.get(c.UD_SELECTED_DATE)
    user_name = context.user_data.get(c.UD_NAME)
    contact = context.user_data.get(c.UD_TELEGRAM_CONTACT)
    if (
        not separator
        or action not in {"booking_confirm", "booking_time", "booking_date", "booking_cancel"}
        or not all([slot_info, date_str, user_name])
        or not common_utils.consume_action_token(context, c.UD_BOOKING_CONFIRM_TOKEN, token)
    ):
        from .start_handlers import recover_expired_action
        return await recover_expired_action(
            update, context, message=texts.MSG_BOOKING_CONFIRM_EXPIRED,
        )

    # Одноразовый токен уже погашен до первого сетевого запроса.
    await common_utils.answer_callback_safely(query)
    booking_successful = False
    success_text = texts.MSG_BOOKING_SUCCESS.format(
        date=format_booking_date(date_str, relative=False), time=slot_info["time_str"],
    )
    try:
        if action == "booking_date":
            return await _return_to_booking_dates(query, context)
        if action == "booking_time":
            return await _return_to_booking_times(query, context)
        if action == "booking_cancel":
            common_utils.clear_user_conversation_data(context)
            await query.edit_message_text(texts.MSG_BOOKING_NOT_CREATED)
            await context.bot.send_message(
                chat_id, texts.MSG_CHOOSE_ACTION, reply_markup=keyboards.main_menu_keyboard(update.effective_chat.id),
            )
            return State.CHOOSING

        try:
            client_timezone = _display_timezone(context, chat_id)
        except (SQLAlchemyError, DatabaseOperationError):
            return await _timezone_error(update, context)
        success_text = texts.MSG_BOOKING_SUCCESS.format(
            date=format_booking_date(date_str, relative=False),
            time=_display_time(date_str, slot_info["time_str"], client_timezone),
        )

        try:
            await query.edit_message_text("Подтверждаю вашу запись…")
        except TelegramError:
            logger.warning("Could not show booking progress.")
        # За время чтения подтверждения слот мог исчезнуть или оказаться слишком
        # близко к началу. Версию слота не обновляем: запись проверит исходный etag.
        first_date, last_date = _booking_date_range()
        if not first_date.isoformat() <= date_str <= last_date.isoformat():
            raise gc_services.CalendarConflictError("Confirmed date is outside the booking horizon")
        available_slots = await gc_services.get_free_slots(date_str, **common_utils.calendar_availability_options(context))
        if not any(
            slot.get("event_id") == slot_info.get("event_id")
            and slot.get("etag") == slot_info.get("etag")
            for slot in available_slots
        ):
            raise gc_services.CalendarConflictError("Confirmed slot is no longer available")
        booking_successful = await booking_service.book_appointment(
            chat_id, user_name, contact, slot_info,
        )
        common_utils.clear_user_conversation_data(context)
        if booking_successful:
            await booking_service.notify_admin_of_new_booking(
                context.bot, chat_id, user_name, contact, slot_info,
            )
            await query.edit_message_text(success_text)
            notifications = (getattr(context, "bot_data", None) or {}).get("notifications")
            if notifications is not None:
                from ..notifications import acknowledge_confirmation
                acknowledge_confirmation(notifications, BookingService.booking_client_notification_key(slot_info))
        else:
            await query.edit_message_text(texts.MSG_BOOKING_ERROR_TRY_LATER)
        await context.bot.send_message(
            chat_id, texts.MSG_CHOOSE_ACTION, reply_markup=keyboards.main_menu_keyboard(update.effective_chat.id),
        )
        return State.CHOOSING
    except booking_policy.BookingRestricted as error:
        return await _finish_with_notice(update, context, str(error))
    except BookingLimitReachedError:
        return await _finish_with_notice(
            update, context, texts.MSG_BOOKING_LIMIT_REACHED.format(limit=MAX_ACTIVE_BOOKINGS),
        )
    except gc_services.CalendarWriteUncertainError:
        return await _finish_with_notice(update, context, texts.MSG_CALENDAR_WRITE_UNCERTAIN)
    except gc_services.CalendarConflictError:
        return await _finish_with_notice(update, context, texts.MSG_SLOT_NO_LONGER_AVAILABLE)
    except gc_services.CalendarServiceError:
        return await _finish_with_notice(update, context, texts.MSG_CALENDAR_UNAVAILABLE)
    except TelegramError:
        logger.exception("Не удалось обновить экран подтверждения записи.")
        common_utils.clear_user_conversation_data(context)
        # Календарь мог уже принять запись. Повторяем только доставку результата.
        await context.bot.send_message(
            chat_id,
            success_text if booking_successful else texts.MSG_BOOKING_UNEXPECTED_ERROR,
            reply_markup=keyboards.main_menu_keyboard(update.effective_chat.id),
        )
        notifications = (getattr(context, "bot_data", None) or {}).get("notifications")
        if booking_successful and notifications is not None:
            from ..notifications import acknowledge_confirmation
            acknowledge_confirmation(notifications,
                                     BookingService.booking_client_notification_key(slot_info))
        return State.CHOOSING
    except Exception as e:
        logger.error(f"Ошибка в handle_booking_confirmation: {e}", exc_info=True)
        return await _finish_with_notice(
            update, context, success_text if booking_successful else texts.MSG_BOOKING_UNEXPECTED_ERROR,
        )


@common_utils.load_user_data
@inject
async def initiate_date_selection_for_booking(
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        booking_service: BookingService = Provide[Container.booking_service]
) -> State:
    message = update.message or (update.callback_query.message if update.callback_query else None)
    if not (update.effective_chat and message):
        return State.CHOOSING
    chat_id = update.effective_chat.id

    from .profile_registration_handlers import ensure_booking_profile
    registration_state = await ensure_booking_profile(update, context)
    if registration_state is not None:
        return registration_state

    _clear_booking_confirmation(context)
    # Одно сообщение скрывает клавиатуру подменю и превращается в выбор даты.
    progress = await message.reply_text(texts.MSG_SEARCHING_DATES, reply_markup=ReplyKeyboardRemove())
    markup = None
    try:
        if await booking_service.check_booking_limit(chat_id):
            prompt = texts.MSG_BOOKING_LIMIT_REACHED.format(limit=MAX_ACTIVE_BOOKINGS)
            date_keyboard = None
        else:
            date_keyboard = keyboards.create_date_inline_keyboard(await _load_booking_dates(context))
            prompt = _date_prompt() if date_keyboard else texts.MSG_NO_DATES_FOR_BOOKING_LEAD_TIME
            markup = date_keyboard or keyboards.waitlist_entry_keyboard()
    except (SQLAlchemyError, DatabaseOperationError, gc_services.CalendarServiceError):
        prompt = texts.MSG_CALENDAR_UNAVAILABLE
        date_keyboard = None

    entities = common_utils.heading_entities(prompt) if date_keyboard else None
    try:
        await progress.edit_text(prompt, reply_markup=markup, entities=entities)
    except TelegramError:
        # Если сообщение удалили, повторяем только показ результата, не запрос к календарю.
        await message.reply_text(prompt, reply_markup=markup, entities=entities)
    if not date_keyboard:
        common_utils.clear_user_conversation_data(context)
        await message.reply_text(texts.MSG_CHOOSE_ACTION, reply_markup=keyboards.main_menu_keyboard(chat_id))
        return State.CHOOSING
    return State.DATE
