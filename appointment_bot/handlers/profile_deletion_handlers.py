"""Безопасное удаление профиля и связанных пользовательских данных."""

from dependency_injector.wiring import Provide, inject
from telegram import Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes

from .. import bot_keyboards as keyboards
from .. import google_calendar_services as gc_services
from .. import texts
from ..containers import Container
from ..backups import BackupError
from ..client_admin import ClientDeletionBusyError
from ..database import Database
from ..repositories import DatabaseOperationError
from ..services import BookingService
from . import common_utils
from . import constants as c
from .states import State


async def _defer_for_notification_delivery(query, context):
    notifications = getattr(context, "bot_data", {}).get("notifications")
    if notifications is not None and notifications.is_running:
        await query.edit_message_text(
            "Сейчас отправляется уведомление. Удаление профиля отложено: "
            "повторите действие через несколько секунд."
        )
        return True
    return False


@inject
async def handle_delete_confirmation(
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        db: Database = Provide[Container.db],
        booking_service: BookingService = Provide[Container.booking_service]
) -> State:
    """Обрабатывает выбор пользователя при подтверждении удаления."""
    query = update.callback_query
    if not (query and query.data and query.message and update.effective_chat):
        return State.EDIT_INFO_MENU

    callback_parts = query.data.split(':', 2)
    if (
        len(callback_parts) != 3
        or callback_parts[0] != "delete_confirm"
        or not common_utils.consume_action_token(
        context,
        c.UD_PROFILE_DELETE_TOKEN,
        callback_parts[2],
        )
    ):
        from .start_handlers import recover_expired_action
        return await recover_expired_action(update, context)

    await common_utils.answer_callback_safely(query)

    chat_id = update.effective_chat.id
    action = callback_parts[1]

    if action not in {"cancel", "all", "db_only"}:
        from .start_handlers import recover_expired_action
        return await recover_expired_action(update, context, query_answered=True)

    if action == "cancel":
        if context.user_data.get(c.UD_CLIENT_DATA, {}).get("profile_return"):
            from .client_data_handlers import show_menu
            return await show_menu(update, context)
        await query.edit_message_text("Действие отменено.")
        await context.bot.send_message(
            chat_id,
            "Вы вернулись в меню управления информацией.",
            reply_markup=keyboards.info_menu_keyboard()
        )
        return State.EDIT_INFO_MENU

    if await _defer_for_notification_delivery(query, context):
        return State.EDIT_INFO_MENU

    if action == "all":
        try:
            await query.edit_message_text("Проверяю данные и создаю резервную копию перед удалением…")
        except TelegramError:
            pass  # A progress-only delivery failure must not consume the confirmed action.

        # Sending the progress message yields to scheduled delivery jobs.
        if await _defer_for_notification_delivery(query, context):
            return State.EDIT_INFO_MENU
    # Use the one shared runtime coordinator, not a new DI factory instance with
    # independent locks. The injected arguments remain a compatibility surface.
    scheduler = getattr(context, "bot_data", {}).get("scheduler_service")
    if scheduler is None:
        await query.edit_message_text("Безопасное удаление временно недоступно. Профиль сохранён. Попробуйте позднее.")
        return State.EDIT_INFO_MENU
    try:
        was_deleted, cancelled_count = await scheduler.delete_user_profile(
            chat_id, delete_calendar_appointments=action == "all",
            broadcast_service=context.bot_data.get("broadcast_service"),
        )
    except ClientDeletionBusyError as error:
        await query.edit_message_text(str(error))
        return State.EDIT_INFO_MENU
    except BackupError:
        await query.edit_message_text("Не удалось создать проверенную резервную копию. Профиль и встречи не удалены. Попробуйте позднее.")
        return State.EDIT_INFO_MENU
    except gc_services.CalendarWriteUncertainError:
        await query.edit_message_text(
            f"{texts.MSG_CALENDAR_WRITE_UNCERTAIN}\n\n"
            "Удаление профиля остановлено; часть записей могла быть обработана."
        )
        return State.EDIT_INFO_MENU
    except gc_services.CalendarServiceError:
        await query.edit_message_text(
            f"{texts.MSG_CALENDAR_UNAVAILABLE}\n\nУдаление данных остановлено, чтобы не потерять связь с записями."
        )
        return State.EDIT_INFO_MENU
    except DatabaseOperationError:
        await query.edit_message_text("Не удалось завершить удаление профиля. Если выбирали отмену встреч, проверьте их состояние в «Мои записи» перед повтором.")
        return State.EDIT_INFO_MENU

    if not was_deleted:
        await query.edit_message_text(texts.MSG_USER_INFO_DELETE_ERROR)
        return State.EDIT_INFO_MENU

    # The profile is already deleted. Never retain its cached identity merely
    # because Telegram cannot deliver the result; /start trusts this cache.
    common_utils.clear_user_conversation_data(context, chat_id, full_clear=True)
    final_message = (f"Ваши данные удалены из базы. В календаре отменены будущие и удалены прошедшие записи. Всего обработано: {cancelled_count}."
                     if action == "all" else "Ваши данные удалены из базы. Будущие записи остались в силе.")
    try:
        await query.edit_message_text(final_message)
    except TelegramError:
        await context.bot.send_message(chat_id, final_message)
    await context.bot.send_message(
        chat_id,
        "Вы можете начать работу с ботом заново.",
        reply_markup=keyboards.main_menu_keyboard(update.effective_chat.id)
    )
    return State.CHOOSING
