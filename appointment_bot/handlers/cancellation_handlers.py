"""Обработчики отмены записей."""

import logging
import datetime

from dependency_injector.wiring import Provide, inject
from sqlalchemy.exc import SQLAlchemyError
from telegram import Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from .. import bot_keyboards as keyboards
from .. import google_calendar_services as gc_services
from .. import texts
from ..booking_presentation import booking_timezone_label, format_booking_date
from ..config import DEFAULT_TIMEZONE
from ..containers import Container
from ..database import Database
from ..repositories import DatabaseOperationError, RecurringBookingRepository
from ..recurring_cancellation import RecurringCancellationPending
from ..scheduler_recurring import (
    RecurringSkipPersistenceError,
    record_recurring_skip,
)
from ..services import (
    AppointmentNotFoundError,
    AppointmentOwnershipError,
    BookingService,
    MAX_CANCELLATION_REASON_LENGTH,
    normalize_cancellation_reason,
)
from . import common_utils
from . import constants as c
from .states import State

logger = logging.getLogger(__name__)


def _appointment_label(selection: dict) -> str:
    try:
        start = datetime.datetime.fromisoformat(selection["start_iso"]).astimezone(DEFAULT_TIMEZONE)
        return f"{format_booking_date(start.date().isoformat(), relative=False)} · {start.strftime('%H:%M')}"
    except (KeyError, TypeError, ValueError):
        return selection["details"].split(" (")[0]


def _prepare_cancel_selections(appointments_data, event_map):
    """Заменяет длинные Google event id короткими ключами для Telegram callback."""
    short_appointments = []
    selections = {}

    for index, appointment in enumerate(appointments_data):
        callback_data = appointment.get("callback_data", "")
        prefix, separator, event_id = callback_data.partition(":")
        details = event_map.get(event_id)
        if prefix != "select_cancel" or not separator or details is None:
            logger.warning(
                "Пропущена некорректная запись при построении меню отмены: %s.",
                callback_data,
            )
            continue

        selection_key = format(index, "x")
        selections[selection_key] = {
            "event_id": event_id,
            "details": details,
            "start_iso": appointment.get("start_iso"),
            "etag": appointment.get("etag"),
            "booking_origin": appointment.get("booking_origin", ""),
        }
        icon = "🔄" if appointment.get("booking_origin") == "recurring" else "📅"
        short_appointments.append({
            **appointment,
            "text": f"{icon} {_appointment_label(selections[selection_key])}",
            "callback_data": f"select_cancel:{selection_key}",
        })

    return short_appointments, selections


async def _cancel_single_appointment(
        context: ContextTypes.DEFAULT_TYPE,
        db: Database,
        booking_service: BookingService,
        event_id: str,
        chat_id: int,
        *, expected_etag: str, cancellation_reason: str | None = None,
) -> bool:
    """Отменяет запись, координируясь с регулярным планировщиком."""
    bot_data = getattr(context, "bot_data", None) or {}
    scheduler_service = bot_data.get("scheduler_service")
    reason_kwargs = {"cancellation_reason": cancellation_reason} if cancellation_reason else {}
    coordinated_cancel = getattr(scheduler_service, "cancel_appointment", None)
    if coordinated_cancel is not None:
        return await coordinated_cancel(event_id, chat_id, expected_etag=expected_etag, **reason_kwargs)

    detailed_cancel = getattr(
        booking_service,
        "cancel_appointment_with_details",
        None,
    )
    if detailed_cancel is None:
        return await booking_service.cancel_appointment(event_id, chat_id, expected_etag=expected_etag, **reason_kwargs)

    result = await detailed_cancel(event_id, chat_id, expected_etag=expected_etag, **reason_kwargs)
    record_recurring_skip(db, chat_id, result)
    return bool(result)


async def _disable_recurring_booking(
        context: ContextTypes.DEFAULT_TYPE,
        db: Database,
        chat_id: int,
) -> bool:
    """Не позволяет планировщику заново создать массово отменённые записи."""
    bot_data = getattr(context, "bot_data", None) or {}
    scheduler_service = bot_data.get("scheduler_service")
    delete_scheduled_rule = getattr(
        scheduler_service,
        "delete_recurring_booking",
        None,
    )
    if delete_scheduled_rule is not None:
        return await delete_scheduled_rule(chat_id)

    session = db.get_session()
    try:
        return RecurringBookingRepository(session).delete_by_chat_id(chat_id)
    finally:
        session.close()


@common_utils.load_user_data
async def initiate_cancel_flow(update: Update, context: ContextTypes.DEFAULT_TYPE) -> State:
    if not update.effective_chat:
        return State.CHOOSING
    message = update.message or (update.callback_query.message if update.callback_query else None)
    if not message:
        return State.CHOOSING
    display = update.message.reply_text if update.message else update.callback_query.edit_message_text
    chat_id = update.effective_chat.id

    if not context.user_data.get(c.UD_NAME):
        await message.reply_text(texts.MSG_ENTER_NAME_FOR_CANCEL_PROMPT, reply_markup=keyboards.back_keyboard())
        context.user_data[c.UD_PENDING_DETAILS] = {c.PD_ACTION: c.ACTION_CANCELLATION}
        return State.NAME

    common_utils.clear_user_conversation_data(context)
    try:
        appointments_data, event_map = await gc_services.get_user_appointments(chat_id)
    except gc_services.CalendarServiceError:
        await message.reply_text(
            texts.MSG_CALENDAR_UNAVAILABLE,
            reply_markup=keyboards.main_menu_keyboard(update.effective_chat.id)
        )
        return State.CHOOSING

    appointments_data, selections = _prepare_cancel_selections(
        appointments_data,
        event_map,
    )
    if selections:
        context.user_data[c.UD_CANCELLATION_DETAILS] = selections
        action_token = common_utils.issue_action_token(
            context,
            c.UD_APPOINTMENT_CANCEL_TOKEN,
        )
        cancel_keyboard = keyboards.create_cancel_inline_keyboard(
            appointments_data,
            action_token=action_token,
        )
        await display(texts.MSG_CHOOSE_APPOINTMENT_TO_CANCEL, reply_markup=cancel_keyboard)
        return State.CANCEL_DATE
    else:
        await message.reply_text(texts.MSG_NO_APPOINTMENTS_TO_CANCEL,
                                        reply_markup=keyboards.main_menu_keyboard(update.effective_chat.id))
        return State.CHOOSING


async def request_cancel_all(
        update: Update, context: ContextTypes.DEFAULT_TYPE,
        *, refresh: bool = False, query_answered: bool = False,
) -> State:
    """Показывает подтверждение массовой отмены без изменения записей."""
    query = update.callback_query
    if not query_answered:
        await common_utils.answer_callback_safely(query)
    if refresh:
        try:
            appointments_data, event_map = await gc_services.get_user_appointments(update.effective_chat.id)
        except gc_services.CalendarServiceError:
            common_utils.clear_user_conversation_data(context)
            await query.edit_message_text(texts.MSG_CALENDAR_UNAVAILABLE)
            await context.bot.send_message(
                update.effective_chat.id, texts.MSG_CHOOSE_ACTION,
                reply_markup=keyboards.main_menu_keyboard(update.effective_chat.id),
            )
            return State.CHOOSING
        _, selections = _prepare_cancel_selections(appointments_data, event_map)
        context.user_data[c.UD_CANCELLATION_DETAILS] = selections
        common_utils.issue_action_token(context, c.UD_APPOINTMENT_CANCEL_TOKEN)
    appointment_count = len(context.user_data.get(c.UD_CANCELLATION_DETAILS, {}))
    if not appointment_count:
        common_utils.clear_user_conversation_data(context)
        await query.edit_message_text(texts.MSG_NO_APPOINTMENTS_TO_CANCEL)
        await context.bot.send_message(
            update.effective_chat.id, texts.MSG_CHOOSE_ACTION,
            reply_markup=keyboards.main_menu_keyboard(update.effective_chat.id),
        )
        return State.CHOOSING
    context.user_data.pop(c.UD_CANCEL_PREVIEW, None)
    context.user_data.pop(c.UD_CANCEL_CONFIRM_TOKEN, None)
    context.user_data[c.UD_CANCEL_REASON_DRAFT] = {"scope": "all", "reason": None, "custom": False}
    return await _show_cancellation_confirmation(update, context)


async def _finish_cancellation(
        update: Update, context: ContextTypes.DEFAULT_TYPE,
        message: str = texts.MSG_CHOOSE_ACTION, *, edit_text: str | None = None,
) -> State:
    """Закрывает сценарий и возвращает актуальное меню, инвалидируя старые кнопки."""
    common_utils.clear_user_conversation_data(context)
    if edit_text is not None:
        await update.callback_query.edit_message_text(edit_text)
    await context.bot.send_message(
        update.effective_chat.id, message,
        reply_markup=keyboards.main_menu_keyboard(update.effective_chat.id),
    )
    return State.CHOOSING


async def _report_cancellation_result(
        update: Update, context: ContextTypes.DEFAULT_TYPE,
        booking_service: BookingService, result_text: str,
        *, admin_details: str | None = None, notification_keys=(), client_notification_keys=(),
        cancellation_reason: str | None = None,
) -> State:
    """Доставляет уже известный результат, не повторяя изменения календаря."""
    try:
        if notification_keys:
            for key in notification_keys:
                await booking_service.notify_admin_of_cancellation(
                    context.bot, update.effective_chat.id, "", "", notification_key=key,
                )
        elif admin_details is not None:
            await booking_service.notify_admin_of_cancellation(
                context.bot, update.effective_chat.id,
                context.user_data.get(c.UD_NAME, "Неизвестный"), admin_details,
                **({"cancellation_reason": cancellation_reason} if cancellation_reason else {}),
            )
        state = await _finish_cancellation(update, context, edit_text=result_text)
    except Exception:
        # После успешной записи в календарь сбой Telegram не означает сбой отмены.
        logger.exception("Не удалось доставить результат отмены пользователя %s.", update.effective_chat.id)
        state = await _finish_cancellation(update, context, result_text)
    notifications = context.bot_data.get("notifications")
    if notifications is not None:
        from ..notifications import acknowledge_confirmation
        for key in client_notification_keys:
            acknowledge_confirmation(notifications, key)
    return state


async def _show_cancel_preview(
        update: Update, context: ContextTypes.DEFAULT_TYPE,
        selection_key: str, action_token: str,
) -> State:
    """Фиксирует конкретную встречу и её версию перед подтверждением."""
    from .start_handlers import recover_expired_action

    selection = context.user_data.get(c.UD_CANCELLATION_DETAILS, {}).get(selection_key)
    if (
        not isinstance(selection, dict)
        or not isinstance(selection.get("event_id"), str)
        or not isinstance(selection.get("details"), str)
        or not common_utils.consume_action_token(context, c.UD_APPOINTMENT_CANCEL_TOKEN, action_token)
    ):
        return await recover_expired_action(update, context)
    await common_utils.answer_callback_safely(update.callback_query)
    return await show_cancel_preview_for_selection(update, context, selection)


async def show_cancel_preview_for_selection(update, context, selection) -> State:
    """Use a freshly owned selection; all mutations still require the next token."""
    from .start_handlers import recover_expired_action

    if not isinstance(selection.get("etag"), str) or not selection["etag"]:
        return await recover_expired_action(
            update, context, query_answered=True, message=texts.MSG_CANCEL_APPOINTMENT_CHANGED,
        )
    preview = dict(selection)
    common_utils.clear_user_conversation_data(context)
    context.user_data[c.UD_CANCEL_PREVIEW] = preview
    context.user_data[c.UD_CANCEL_REASON_DRAFT] = {"scope": "single", "reason": None, "custom": False}
    return await _show_cancellation_confirmation(update, context)


def _reason_kwargs(context) -> dict:
    draft = context.user_data.get(c.UD_CANCEL_REASON_DRAFT) or {}
    reason = normalize_cancellation_reason(draft.get("reason"))
    return {"cancellation_reason": reason} if reason else {}


def _valid_reason_draft(context) -> bool:
    draft = context.user_data.get(c.UD_CANCEL_REASON_DRAFT)
    if not isinstance(draft, dict):
        return False
    if draft.get("scope") == "all":
        return bool(context.user_data.get(c.UD_CANCELLATION_DETAILS))
    if draft.get("scope") != "single":
        return False
    selection = context.user_data.get(c.UD_CANCEL_PREVIEW)
    return isinstance(selection, dict) and all(
        isinstance(selection.get(key), str) and selection[key]
        for key in ("event_id", "etag", "details")
    )


async def _show_cancellation_confirmation(update, context) -> State:
    """Reason is only a draft; each edit invalidates earlier cancellation buttons."""
    draft = context.user_data[c.UD_CANCEL_REASON_DRAFT]
    draft["custom"] = False
    reason = _reason_kwargs(context).get("cancellation_reason")
    reason_token = common_utils.issue_action_token(context, c.UD_CANCEL_REASON_TOKEN)
    if draft["scope"] == "single":
        selection = context.user_data[c.UD_CANCEL_PREVIEW]
        token = common_utils.issue_action_token(context, c.UD_CANCEL_CONFIRM_TOKEN)
        message = texts.MSG_CONFIRM_CANCEL_APPOINTMENT.format(
            appointment_details=_appointment_label(selection), timezone=booking_timezone_label(),
        )
        if selection.get("booking_origin") == "recurring":
            message += "\n\n" + texts.MSG_CANCEL_RECURRING_NOTICE
        markup = keyboards.cancel_single_confirmation_keyboard(
            token, reason_token=reason_token, has_reason=bool(reason),
        )
        state = State.CONFIRMING_CANCELLATION
    else:
        token = common_utils.issue_action_token(context, c.UD_CANCEL_ALL_TOKEN)
        message = texts.MSG_CONFIRM_CANCEL_ALL_APPOINTMENTS.format(
            count=len(context.user_data[c.UD_CANCELLATION_DETAILS]),
        )
        markup = keyboards.cancel_all_confirmation_keyboard(
            token, reason_token=reason_token, has_reason=bool(reason),
        )
        state = State.CANCEL_DATE
    message += (
        f"\n\nПричина для терапевта: {reason}"
        if reason else "\n\n" + texts.MSG_CANCEL_REASON_OPTIONAL
    )
    message += "\n\n" + texts.MSG_CANCEL_CONFIRM_NOTICE
    display = update.callback_query.edit_message_text if update.callback_query else update.message.reply_text
    await display(message, reply_markup=markup, parse_mode=None, disable_web_page_preview=True)
    return state


async def _show_cancellation_reason_options(update, context) -> State:
    """Open optional reasons without changing the draft or any appointment."""
    draft = context.user_data[c.UD_CANCEL_REASON_DRAFT]
    draft["custom"] = False
    token = common_utils.issue_action_token(context, c.UD_CANCEL_REASON_TOKEN)
    subject = (
        "📅 " + _appointment_label(context.user_data[c.UD_CANCEL_PREVIEW])
        if draft["scope"] == "single"
        else f"Для всех активных встреч: {len(context.user_data[c.UD_CANCELLATION_DETAILS])}"
    )
    message = f"💬 Причина отмены\n\n{subject}\n\n{texts.MSG_CANCEL_REASON_CHOICES}"
    reason = _reason_kwargs(context).get("cancellation_reason")
    if reason:
        message += f"\n\nСейчас выбрано: {reason}"
    await update.callback_query.edit_message_text(
        message, reply_markup=keyboards.cancellation_reason_options_keyboard(token),
        parse_mode=None, disable_web_page_preview=True,
    )
    return State.CONFIRMING_CANCELLATION if draft["scope"] == "single" else State.CANCEL_DATE


async def _return_to_appointments(update, context) -> State:
    from .appointment_handlers import handle_check_sessions

    common_utils.clear_user_conversation_data(context)
    return await handle_check_sessions(update, context)


async def _handle_cancel_reason(update, context, parts) -> State:
    from .start_handlers import recover_expired_action

    allowed = {*texts.CANCELLATION_REASON_OPTIONS, "custom", "skip", "options", "review", "keep"}
    if (len(parts) != 3 or parts[1] not in allowed or not _valid_reason_draft(context)
            or not common_utils.consume_action_token(context, c.UD_CANCEL_REASON_TOKEN, parts[2])):
        return await recover_expired_action(update, context, message=texts.MSG_CANCEL_CONFIRM_EXPIRED)
    await common_utils.answer_callback_safely(update.callback_query)
    # In particular, an old "confirm" must not act while custom text is being entered.
    context.user_data.pop(c.UD_CANCEL_CONFIRM_TOKEN, None)
    context.user_data.pop(c.UD_CANCEL_ALL_TOKEN, None)
    draft = context.user_data[c.UD_CANCEL_REASON_DRAFT]
    action = parts[1]
    if action == "keep":
        # Compatibility with buttons sent before the compact cancellation menu.
        return await _finish_cancellation(update, context, edit_text="Отмена не выполнена. Все записи сохранены.")
    if action == "options":
        return await _show_cancellation_reason_options(update, context)
    if action == "review":
        return await _show_cancellation_confirmation(update, context)
    if action == "custom":
        draft["custom"] = True
        token = common_utils.issue_action_token(context, c.UD_CANCEL_REASON_TOKEN)
        await update.callback_query.edit_message_text(
            texts.MSG_CANCEL_REASON_CUSTOM.format(limit=MAX_CANCELLATION_REASON_LENGTH),
            reply_markup=keyboards.cancellation_reason_input_keyboard(token),
        )
        return State.CANCELLATION_REASON
    draft["reason"] = texts.CANCELLATION_REASON_OPTIONS.get(action)
    return await _show_cancellation_confirmation(update, context)


@common_utils.load_user_data
async def handle_cancel_reason_text(update, context) -> State:
    """Collect plain text locally; never cancel or notify while typing a reason."""
    # Editing an earlier message is not a new answer to this cancellation dialog.
    if update.message is None:
        return State.CANCELLATION_REASON
    if not (_valid_reason_draft(context)
            and context.user_data[c.UD_CANCEL_REASON_DRAFT].get("custom")
            and isinstance(context.user_data.get(c.UD_CANCEL_REASON_TOKEN), str)):
        return await common_utils.show_main_menu(update, context, texts.MSG_CANCEL_CONFIRM_EXPIRED)
    text = update.message.text if update.message else None
    if text in (texts.BACK_BUTTON_TEXT, texts.CANCEL_ACTION_TEXT):
        return await _show_cancellation_confirmation(update, context)
    try:
        reason = normalize_cancellation_reason(text)
    except ValueError:
        reason = None
    if not reason:
        await update.message.reply_text(
            texts.MSG_CANCEL_REASON_INVALID.format(limit=MAX_CANCELLATION_REASON_LENGTH),
            reply_markup=keyboards.cancellation_reason_input_keyboard(context.user_data[c.UD_CANCEL_REASON_TOKEN]),
        )
        return State.CANCELLATION_REASON
    context.user_data[c.UD_CANCEL_REASON_DRAFT]["reason"] = reason
    return await _show_cancellation_confirmation(update, context)


async def _handle_single_cancel_action(
        update: Update, context: ContextTypes.DEFAULT_TYPE,
        booking_service: BookingService, db: Database, callback_parts: list[str],
) -> State:
    """Проверяет подтверждение одной встречи и выполняет выбранное действие."""
    from .start_handlers import recover_expired_action

    value = callback_parts[1] if len(callback_parts) >= 2 else ""
    selection = context.user_data.get(c.UD_CANCEL_PREVIEW)
    if (
        len(callback_parts) != 3 or value not in {"confirm", "keep", "back"}
        or not isinstance(selection, dict)
        or not isinstance(selection.get("event_id"), str)
        or not isinstance(selection.get("etag"), str) or not selection["etag"]
        or not common_utils.consume_action_token(context, c.UD_CANCEL_CONFIRM_TOKEN, callback_parts[2])
    ):
        return await recover_expired_action(update, context, message=texts.MSG_CANCEL_CONFIRM_EXPIRED)
    reason_kwargs = _reason_kwargs(context)
    context.user_data.pop(c.UD_CANCEL_PREVIEW, None)
    await common_utils.answer_callback_safely(update.callback_query)
    if value == "back":
        return await _return_to_appointments(update, context)
    if value == "keep":
        return await _finish_cancellation(update, context, edit_text=texts.MSG_CANCEL_APPOINTMENT_KEPT)

    appointment_details = _appointment_label(selection)
    try:
        await update.callback_query.edit_message_text("Отменяю выбранную встречу…")
    except TelegramError:
        logger.warning("Could not show cancellation progress.")
    cancelled = await _cancel_single_appointment(
        context, db, booking_service, selection["event_id"], update.effective_chat.id,
        expected_etag=selection["etag"],
        **reason_kwargs,
    )
    result_text = (
        texts.MSG_CANCEL_SUCCESS.format(appointment_details=appointment_details)
        if cancelled else texts.MSG_CANCEL_ERROR_GOOGLE_API
    )
    return await _report_cancellation_result(
        update, context, booking_service, result_text,
        admin_details=appointment_details if cancelled else None,
        **reason_kwargs,
        notification_keys=(BookingService.cancellation_notification_key(selection["event_id"], selection["etag"]),)
        if cancelled and context.bot_data.get("notifications") is not None else (),
        client_notification_keys=(BookingService.cancellation_client_notification_key(selection["event_id"], selection["etag"]),)
        if cancelled and context.bot_data.get("notifications") is not None else (),
    )


async def _refresh_cancel_list(
        update: Update, context: ContextTypes.DEFAULT_TYPE, *, page: int = 0,
) -> State:
    """Обновляет список выбора отменяемой встречи при перелистывании."""
    from .start_handlers import recover_expired_action

    appointments_data, event_map = await gc_services.get_user_appointments(update.effective_chat.id)
    appointments_data, selections = _prepare_cancel_selections(appointments_data, event_map)
    if not selections:
        return await _finish_cancellation(update, context, edit_text=texts.MSG_NO_APPOINTMENTS_TO_CANCEL)
    for key in (c.UD_CANCEL_REASON_DRAFT, c.UD_CANCEL_REASON_TOKEN, c.UD_CANCEL_CONFIRM_TOKEN, c.UD_CANCEL_ALL_TOKEN):
        context.user_data.pop(key, None)
    context.user_data[c.UD_CANCELLATION_DETAILS] = selections
    if not isinstance(context.user_data.get(c.UD_APPOINTMENT_CANCEL_TOKEN), str):
        return await recover_expired_action(update, context, query_answered=True)
    # Новый список может содержать другой event id под тем же коротким номером.
    # Старые кнопки не должны применяться к новой нумерации.
    action_token = common_utils.issue_action_token(context, c.UD_APPOINTMENT_CANCEL_TOKEN)
    await update.callback_query.edit_message_text(
        texts.MSG_CHOOSE_APPOINTMENT_TO_CANCEL,
        reply_markup=keyboards.create_cancel_inline_keyboard(
            appointments_data, page=page, action_token=action_token,
        ),
    )
    return State.CANCEL_DATE


async def _cancel_all_confirmed(
        update: Update, context: ContextTypes.DEFAULT_TYPE,
        booking_service: BookingService, db: Database, *, reason_kwargs: dict,
) -> State:
    """Отключает продление и отменяет актуальные записи после проверки токена."""
    chat_id = update.effective_chat.id
    try:
        await update.callback_query.edit_message_text(texts.MSG_CANCELLING_ALL_APPOINTMENTS)
    except TelegramError:
        logger.warning("Could not show bulk cancellation progress.")
    await _disable_recurring_booking(context, db, chat_id)
    _, event_map = await gc_services.get_user_appointments(chat_id)
    if not event_map:
        return await _finish_cancellation(update, context, edit_text=texts.MSG_NO_APPOINTMENTS_TO_CANCEL)

    result = await booking_service.cancel_appointments(list(event_map), chat_id, **reason_kwargs)
    resolved_count = result.cancelled + result.already_absent
    result_text = (
        texts.MSG_CANCEL_ALL_PARTIAL.format(
            cancelled=resolved_count, total=result.requested, failed=result.failed,
        )
        if result.failed
        else texts.MSG_CANCEL_ALL_SUCCESS.format(cancelled=resolved_count)
    )
    return await _report_cancellation_result(
        update, context, booking_service, result_text,
        admin_details=f"все активные записи ({result.cancelled})" if result.cancelled else None,
        **reason_kwargs,
        notification_keys=result.notification_keys,
        client_notification_keys=result.client_notification_keys,
    )


def _cancellation_error_message(error: Exception, chat_id: int) -> str:
    """Различает отказ, конфликт, неопределённый результат и частичную отмену."""
    if isinstance(error, RecurringCancellationPending):
        return str(error)
    if isinstance(error, SQLAlchemyError):
        logger.error("Cancellation result check failed: error_type=%s", type(error).__name__)
        return "Не удалось проверить результат отмены. Не повторяйте действие сразу: проверьте записи позже или свяжитесь с терапевтом."
    if isinstance(error, AppointmentOwnershipError):
        logger.warning("Пользователь %s попытался отменить чужую запись.", chat_id)
        return texts.MSG_APPOINTMENT_ACCESS_DENIED
    if isinstance(error, AppointmentNotFoundError):
        return texts.MSG_APPOINTMENT_NOT_FOUND
    if isinstance(error, RecurringSkipPersistenceError):
        logger.error("Recurring cancellation skip unavailable: error_type=%s", type(error).__name__)
        return texts.MSG_CANCEL_RECURRING_SKIP_ERROR
    if isinstance(error, gc_services.CalendarWriteUncertainError):
        return texts.MSG_CALENDAR_WRITE_UNCERTAIN
    if isinstance(error, gc_services.CalendarConflictError):
        return texts.MSG_CANCEL_APPOINTMENT_CHANGED
    if isinstance(error, DatabaseOperationError):
        logger.error("Cancellation preparation failed: error_type=%s", type(error).__name__)
        return texts.MSG_CANCEL_ALL_PREPARE_ERROR
    if isinstance(error, gc_services.CalendarServiceError):
        return texts.MSG_CALENDAR_UNAVAILABLE
    logger.error("Ошибка в handle_cancel_callback: %s", error, exc_info=True)
    return texts.MSG_CANCEL_UNEXPECTED_ERROR


@common_utils.load_user_data
@inject
async def handle_cancel_callback(
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        booking_service: BookingService = Provide[Container.booking_service],
        db: Database = Provide[Container.db],
) -> State:
    """Направляет callback в нужный этап отмены и единообразно обрабатывает ошибки."""
    from .start_handlers import recover_expired_action

    query = update.callback_query
    if not (query and query.message and query.data):
        return State.CANCEL_DATE
    try:
        if query.data == "cancel_to_main_menu":
            await common_utils.answer_callback_safely(query)
            return await _finish_cancellation(
                update, context, texts.MSG_RETURN_TO_MAIN_MENU, edit_text=texts.MSG_ACTION_CANCELED,
            )

        parts = query.data.split(":", 2)
        action = parts[0]
        if action == "cancel_reason":
            return await _handle_cancel_reason(update, context, parts)
        if action == "cancel_one":
            return await _handle_single_cancel_action(update, context, booking_service, db, parts)
        if action == "cancel_page" and len(parts) == 2:
            await common_utils.answer_callback_safely(query)
            return await _refresh_cancel_list(update, context, page=int(parts[1]))
        if parts == ["cancel_all", "request"]:
            return await request_cancel_all(update, context)
        if action == "cancel_all" and len(parts) == 3 and parts[1] in {"cancel", "confirm"}:
            if not common_utils.consume_action_token(context, c.UD_CANCEL_ALL_TOKEN, parts[2]):
                return await recover_expired_action(update, context)
            reason_kwargs = _reason_kwargs(context)
            await common_utils.answer_callback_safely(query)
            if parts[1] == "cancel":
                return await _return_to_appointments(update, context)
            return await _cancel_all_confirmed(
                update, context, booking_service, db, reason_kwargs=reason_kwargs,
            )
        if action == "select_cancel" and len(parts) == 3:
            return await _show_cancel_preview(update, context, parts[2], parts[1])
        return await recover_expired_action(update, context)
    except Exception as error:
        return await _finish_cancellation(
            update, context, _cancellation_error_message(error, update.effective_chat.id),
        )
