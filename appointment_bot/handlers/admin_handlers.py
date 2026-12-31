"""Общие операции админской панели: справка, диагностика, расписание и рассылка."""

from datetime import datetime
import logging
from dependency_injector.wiring import inject, Provide

from telegram import Update
from telegram.error import TelegramError
from telegram.ext import ContextTypes, ConversationHandler

from ..containers import Container
from ..config import settings, DEFAULT_TIMEZONE
from ..health import HealthMonitor, format_health_report
from ..broadcast_models import format_broadcast_progress
from ..broadcast_service import BroadcastService
from .. import texts
from .states import State

logger = logging.getLogger(__name__)

async def admin_command_help(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Показывает доступные административные команды."""
    if not update.message or not update.effective_user:
        return
    if update.effective_user.id not in settings.ADMIN_IDS:
        await update.message.reply_text("У вас нет прав для выполнения этой команды.")
        return
    await update.message.reply_text(
        "Административные команды:\n"
        "/admin — админская панель\n"
        "/clients [страница] — клиенты\n"
        "/review — проверка своей зависшей записи\n"
        "/blocked — блокировки\n"
        "/block ID — заблокировать\n"
        "/unblock ID — разблокировать\n"
        "/health — состояние бота\n"
        "/view_day [ДД-ММ или ДД-ММ-ГГГГ] — записи за день\n"
        "/admin_stats — статистика терапевта\n"
        "/stats — личная статистика записей\n"
        "/broadcast — новая рассылка\n"
        "/broadcast_status [ID] — статус рассылки\n"
        "/broadcast_cancel [ID] — отменить рассылку\n"
        "/terminate — остановить бота (если разрешено)\n\n"
        "Команды доступны только администратору в личном чате."
    )


async def health_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Выполняет внеплановую проверку состояния для администратора."""
    if not update.message or not update.effective_user:
        return
    if update.effective_user.id not in settings.ADMIN_IDS:
        await update.message.reply_text("У вас нет прав для выполнения этой команды.")
        return

    monitor = context.application.bot_data.get("health_monitor")
    if not isinstance(monitor, HealthMonitor):
        await update.message.reply_text("Мониторинг не настроен.")
        return

    await update.message.reply_text("Проверяю состояние...")
    report = await monitor.run_check(
        context.bot,
        send_notifications=False,
        send_heartbeat=False,
    )
    await update.message.reply_text(format_health_report(report))


# --- Логика для /broadcast ---
async def start_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE, *, reply_markup=None) -> State:
    """Начинает процесс массовой рассылки."""
    if not update.effective_user or not update.message:
        return ConversationHandler.END
    user_id = update.effective_user.id
    if user_id not in settings.ADMIN_IDS:
        return ConversationHandler.END
    await update.message.reply_text(texts.MSG_ASK_BROADCAST_MESSAGE, reply_markup=reply_markup)
    return State.AWAITING_BROADCAST_MESSAGE


async def get_broadcast_message(update: Update, context: ContextTypes.DEFAULT_TYPE, *, reply_markup=None) -> State:
    """Получает текст сообщения для рассылки и запрашивает подтверждение."""
    if not update.effective_user or update.effective_user.id not in settings.ADMIN_IDS:
        context.user_data.pop('broadcast_message', None)
        return ConversationHandler.END
    if not update.message or not update.message.text:
        return State.AWAITING_BROADCAST_MESSAGE
    if len(update.message.text) > 3500:
        await update.message.reply_text("Сообщение слишком длинное. Сократите его до 3500 символов.")
        return State.AWAITING_BROADCAST_MESSAGE
    context.user_data['broadcast_message'] = update.message.text
    await update.message.reply_text(
        texts.MSG_BROADCAST_CONFIRMATION.format(message_text=update.message.text),
        reply_markup=reply_markup, parse_mode=None,
    )
    return State.AWAITING_BROADCAST_CONFIRMATION


@inject
async def confirm_and_send_broadcast(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    broadcast_service: BroadcastService = Provide[Container.broadcast_service],
    *,
    confirmed: bool | None = None,
) -> State:
    """Подтверждает и запускает рассылку."""
    if not update.effective_user or update.effective_user.id not in settings.ADMIN_IDS:
        context.user_data.pop('broadcast_message', None)
        return ConversationHandler.END
    if not update.message or not update.message.text or not update.effective_chat:
        return ConversationHandler.END
    if not (confirmed if confirmed is not None else update.message.text.lower() == 'да'):
        await update.message.reply_text(texts.MSG_BROADCAST_ABORTED)
        context.user_data.pop('broadcast_message', None)
        return ConversationHandler.END
    message_text = context.user_data.pop('broadcast_message', None)
    if not message_text:
        await update.message.reply_text("Текст рассылки потерян. Начните заново: /broadcast")
        return ConversationHandler.END

    progress = broadcast_service.create(update.effective_chat.id, message_text)
    # Launch the persisted job before optional Telegram progress. The consumed
    # draft must never create a duplicate after a presentation failure.
    if progress.pending_count:
        context.application.create_task(
            broadcast_service.run(progress.id, context.bot),
            update=update,
            name=f"broadcast-{progress.id}",
        )
    try:
        await update.message.reply_text(texts.MSG_BROADCAST_STARTED.format(
            broadcast_id=progress.id,
            total_count=progress.total_count,
        ))
        if not progress.pending_count:
            await update.message.reply_text(format_broadcast_progress(progress))
    except TelegramError:
        logger.warning("Broadcast persisted; progress display failed.")
    return ConversationHandler.END


def _broadcast_id_from_args(context: ContextTypes.DEFAULT_TYPE) -> int | None:
    if not context.args:
        return None
    try:
        return int(context.args[0])
    except (TypeError, ValueError):
        return -1


@inject
async def broadcast_status(
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        broadcast_service: BroadcastService = Provide[Container.broadcast_service],
) -> None:
    """Показывает прогресс последней или указанной рассылки."""
    if not update.message or not update.effective_user:
        return
    if update.effective_user.id not in settings.ADMIN_IDS:
        await update.message.reply_text("У вас нет прав для выполнения этой команды.")
        return

    broadcast_id = _broadcast_id_from_args(context)
    if broadcast_id == -1:
        await update.message.reply_text("Использование: /broadcast_status [ID]")
        return
    progress = broadcast_service.get_progress(broadcast_id)
    if progress is None:
        await update.message.reply_text("Рассылки пока отсутствуют или указанный ID не найден.")
        return
    await update.message.reply_text(format_broadcast_progress(progress))


# --- Логика для /view_day ---

async def view_day(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Показывает администратору все записи на указанный день."""
    if not update.message or not update.effective_user:
        return
    user_id = update.effective_user.id
    if user_id not in settings.ADMIN_IDS:
        return

    target_date_obj = None

    if context.args:
        date_str = context.args[0]
        # Parsing without a year first would use 1900 and reject February 29
        # even in leap years. Resolve the local year before validating the date.
        if len(date_str.split("-")) == 2:
            date_str += f"-{datetime.now(DEFAULT_TIMEZONE).year}"
        try:
            target_date_obj = datetime.strptime(date_str, "%d-%m-%Y").date()
        except ValueError:
            await update.message.reply_text(texts.MSG_VIEW_DAY_USAGE_HINT, parse_mode='HTML')
            return
    else:
        target_date_obj = datetime.now(DEFAULT_TIMEZONE).date()

    await send_day_appointments(update, context, target_date_obj)


async def send_day_appointments(update: Update, context: ContextTypes.DEFAULT_TYPE, target_date_obj) -> None:
    """Shared card-based day view for /view_day and the administrator panel."""
    if not update.message:
        return
    from .admin_week_handlers import show_day
    await show_day(update, context, target_date_obj)
