"""Админская панель внутри общего диалога: меню, рассылка, безопасные подтверждения."""

import hmac
import secrets
import time
from datetime import datetime, timedelta

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, ReplyKeyboardMarkup, Update
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from .. import bot_keyboards as keyboards, texts
from ..broadcast_models import BROADCAST_PENDING, BROADCAST_RUNNING, format_broadcast_progress
from ..config import DEFAULT_TIMEZONE, settings
from ..client_search import MAX_NAME_QUERY_LENGTH, normalize_name_query
from . import admin_clients_handlers, admin_handlers, admin_access_handlers, common_utils, statistics_handlers
from .constants import UD_ADMIN_ACTION, UD_ADMIN_SECTION, UD_ADMIN_PARENT_MENU, UD_ADMIN_CLIENT_SEARCH
from .states import State

CLIENTS = "📋 Активные"
MANAGE_CLIENTS = "⚙️ Удаление и блокировка"
SEARCH_CLIENTS = "🔎 Поиск"
ARCHIVE_CLIENTS = "📁 Архив клиентов"
LEGACY_CLIENTS = "👥 Клиенты"
CLIENT_BASE = "👥 База клиентов"
SCHEDULE = "📅 Расписание"
MAILINGS = "📣 Рассылка"
SYSTEM = "⚙️ Система"
BLOCKS = "⛔ Блокировки"
TODAY = "📅 Сегодня"
TOMORROW = "🗓 Завтра"
WEEK = "📆 Неделя"
ABSENCES = "🏖 Отпуск и выходные"
DATE = "🔎 Выбрать дату"
STATISTICS = "📊 Статистика"
DIGESTS = "🔔 Обзоры и итоги"
HEALTH = "🩺 Состояние бота"
NOTIFICATIONS = "📨 Доставка уведомлений"
BROADCAST = "📣 Рассылка всей базе"
TARGET_BROADCAST = "📅 Рассылка по датам"
STATUS = "📊 Статус рассылки"
CANCEL_BROADCAST = "⛔ Отменить рассылку"
STOP = "⏹ Остановить бота"
HELP = "📖 Список команд"
MAIN = "⬅️ Главное меню"
SEND = "✅ Отправить рассылку"
CANCEL = "❌ Отменить действие"
BACK = "⬅️ К разделам"
BACK_TO_SCHEDULE = "⬅️ К расписанию"
BACK_TO_MAILINGS = "⬅️ К рассылке"
BACK_TO_CLIENTS = "⬅️ К клиентской базе"
BACK_TO_SYSTEM = "⬅️ К системе"
SECTION_BACKS = {"clients": BACK_TO_CLIENTS, "schedule": BACK_TO_SCHEDULE,
                 "broadcast": BACK_TO_MAILINGS, "system": BACK_TO_SYSTEM}
MENU_ROWS = [[CLIENT_BASE, SCHEDULE], [MAILINGS, SYSTEM], [MAIN]]
SECTIONS = {
    "clients": (CLIENT_BASE, "Откройте список «Активные» или отправьте имя для поиска.\n\n"
                "В архиве встречи и сообщения сохраняются. В «Блокировках» видны и пользователи без профиля.",
                [[CLIENTS, SEARCH_CLIENTS], [MANAGE_CLIENTS], [BLOCKS, ARCHIVE_CLIENTS], [BACK]]),
    "schedule": (SCHEDULE, "Выберите день или посмотрите неделю целиком.",
                 [[TODAY, TOMORROW], [WEEK, DATE], [ABSENCES], [STATISTICS, DIGESTS], [BACK]]),
    "broadcast": (MAILINGS, "Всей базе — включая архив. По датам — клиентам с записями в эти дни.\n"
                  "Отправка и отмена требуют подтверждения.",
                  [[BROADCAST], [TARGET_BROADCAST], [STATUS], [CANCEL_BROADCAST], [BACK]]),
    "system": (SYSTEM, "Проверка состояния бота, справка и управление сервисом.",
               [[HEALTH], [NOTIFICATIONS], [HELP], [STOP], [BACK]]),
}
SECTION_LINKS = {section[0]: key for key, section in SECTIONS.items()} | {
    label: key for key, label in SECTION_BACKS.items()
}
ACTION_SECTIONS = {
    action: section for section, actions in {
        "clients": (CLIENTS, SEARCH_CLIENTS, ARCHIVE_CLIENTS, MANAGE_CLIENTS, LEGACY_CLIENTS, BLOCKS, "clients", "blocked", "block", "unblock"),
        "schedule": (TODAY, TOMORROW, WEEK, ABSENCES, DATE, STATISTICS, DIGESTS, "view_day", "admin_stats"),
        "broadcast": (BROADCAST, TARGET_BROADCAST, STATUS, CANCEL_BROADCAST, "broadcast", "broadcast_status", "broadcast_cancel"),
        "system": (HEALTH, NOTIFICATIONS, HELP, STOP, "health", "terminate"),
    }.items() for action in actions
}
LEGACY_MENU_TEXT_ROUTES = {
    "👥 Клиентская база": CLIENT_BASE,
    "👁 Посмотреть базу": CLIENTS,
    "🔎 Поиск по имени": SEARCH_CLIENTS,
    "📅 Записи на сегодня": TODAY,
    "🗓 Записи на завтра": TOMORROW,
    "📊 Статистика терапевта": STATISTICS,
    "⚙️ Управление клиентами": MANAGE_CLIENTS,
    "🔔 Уведомления терапевта": DIGESTS,
    "📣 Создать рассылку": BROADCAST,
    "📅 Клиентам по датам": TARGET_BROADCAST,
}
MENU_TEXTS = list(dict.fromkeys(
    [texts.ADMIN_MENU_TEXT, CANCEL, LEGACY_CLIENTS, *SECTION_LINKS, *LEGACY_MENU_TEXT_ROUTES]
    + [item for rows in [MENU_ROWS, *(section[2] for section in SECTIONS.values())] for row in rows for item in row]
))
COMMANDS = ["admin", "clients", "health", "view_day", "broadcast", "broadcast_status",
            "broadcast_cancel", "terminate", "block", "unblock", "blocked", "admin_stats"]
CONFIRM_PATTERN = r"^admin_action:(confirm|cancel):[0-9a-f]{16}$"


def panel_keyboard(section: str | None = None) -> ReplyKeyboardMarkup:
    rows = SECTIONS[section][2] if section in SECTIONS else MENU_ROWS
    return ReplyKeyboardMarkup(rows, resize_keyboard=True, is_persistent=True,
                               input_field_placeholder="Выберите действие" if section else "Выберите раздел")


def back_keyboard(section: str) -> ReplyKeyboardMarkup:
    """One way out of text input; cancelling the draft and going back are one action."""
    return ReplyKeyboardMarkup([[SECTION_BACKS[section]]], resize_keyboard=True, is_persistent=True)


def workspace_keyboard() -> ReplyKeyboardMarkup:
    """Inline tools own their actions/back; the lower keyboard only opens admin home."""
    return ReplyKeyboardMarkup([[texts.ADMIN_MENU_TEXT]], resize_keyboard=True, is_persistent=True,
                               input_field_placeholder="Кнопки действий — под сообщением")


async def prepare_workspace(update, context, section, *, title=None, inline=True):
    """Replace the parent keyboard without reprinting its tools or description."""
    context.user_data[UD_ADMIN_SECTION] = section
    context.user_data.pop(UD_ADMIN_PARENT_MENU, None)
    heading = SECTIONS[section][0]
    if title and title != heading:
        heading += " · " + title
    await update.effective_message.reply_text(
        heading, reply_markup=workspace_keyboard() if inline else back_keyboard(section),
    )


async def authorize(update: Update) -> bool:
    user, chat = update.effective_user, update.effective_chat
    if not user or user.id not in settings.ADMIN_IDS:
        denial = "У вас нет прав для выполнения этой команды."
    elif not chat or chat.type != "private" or chat.id != user.id:
        denial = "Админская панель доступна только в личном чате с ботом. Отправьте там /admin."
    else:
        return True
    if update.callback_query:
        await update.callback_query.answer(denial, show_alert=True)
    elif update.message:
        await update.message.reply_text(denial)
    return False


async def _show_menu(update, context, section=None) -> State:
    """Меняет только меню; токены действий очищает вызывающий обработчик."""
    if section in SECTIONS:
        title, description, _ = SECTIONS[section]
        context.user_data[UD_ADMIN_SECTION] = section
        context.user_data[UD_ADMIN_PARENT_MENU] = section
        message = f"{title}\n\n{description}"
    else:
        context.user_data.pop(UD_ADMIN_SECTION, None)
        context.user_data.pop(UD_ADMIN_PARENT_MENU, None)
        message = "🛠 Админские команды\n\nВыберите раздел: клиентская база, расписание, рассылка или система."
    await update.effective_message.reply_text(
        message, entities=common_utils.heading_entities(message), reply_markup=panel_keyboard(section),
    )
    return State.ADMIN_PANEL


async def open_menu(update, context, section=None) -> State | None:
    if not await authorize(update):
        return None
    common_utils.clear_user_conversation_data(context)
    return await _show_menu(update, context, section)


async def open_panel(update: Update, context: ContextTypes.DEFAULT_TYPE) -> State | None:
    return await open_menu(update, context)


async def return_to_section(update, context) -> State | None:
    return await open_menu(update, context, context.user_data.get(UD_ADMIN_SECTION))


async def dispatch(update: Update, context: ContextTypes.DEFAULT_TYPE) -> State | None:
    if not await authorize(update):
        return None
    value = update.message.text
    if value.startswith("/"):
        value = value.split()[0].split("@")[0][1:]
    else:
        # MessageHandler не заполняет args, они могли остаться от предыдущей команды.
        context.args = []
        value = LEGACY_MENU_TEXT_ROUTES.get(value, value)
    if value in ("admin", texts.ADMIN_MENU_TEXT, BACK):
        return await open_panel(update, context)
    if value == CANCEL:
        return await return_to_section(update, context)
    if value in SECTION_LINKS:
        return await open_menu(update, context, SECTION_LINKS[value])
    common_utils.clear_user_conversation_data(context)
    if value == MAIN:
        await update.message.reply_text(texts.MSG_RETURN_TO_MAIN_MENU,
                                       reply_markup=keyboards.main_menu_keyboard(update.effective_chat.id))
        return State.CHOOSING
    section = ACTION_SECTIONS.get(value)
    if section:
        context.user_data[UD_ADMIN_SECTION] = section
    if value in (BLOCKS, "blocked", "block", "unblock"):
        await prepare_workspace(update, context, section, title=BLOCKS)
        result = await admin_access_handlers.manage_access(update, context)
        context.user_data[UD_ADMIN_SECTION] = section
        return result
    if value in (BROADCAST, "broadcast"):
        return await admin_handlers.start_broadcast(update, context, reply_markup=back_keyboard("broadcast"))
    if value == TARGET_BROADCAST:
        from .admin_target_broadcast_handlers import start
        return await start(update, context)
    if value == DATE:
        await update.message.reply_text("Введите дату: ДД.ММ или ДД.ММ.ГГГГ (например, 25.09).",
                                       reply_markup=back_keyboard("schedule"))
        return State.ADMIN_VIEW_DATE
    if value == SEARCH_CLIENTS:
        return await start_client_search(update, context)

    if section:
        inline = value in (CLIENTS, LEGACY_CLIENTS, "clients", ARCHIVE_CLIENTS, MANAGE_CLIENTS, WEEK, ABSENCES, DIGESTS,
                           TODAY, TOMORROW, "view_day",
                           CANCEL_BROADCAST, "broadcast_cancel", STOP, "terminate")
        await prepare_workspace(update, context, section, inline=inline)
    if value in (CLIENTS, LEGACY_CLIENTS, "clients"):
        await admin_clients_handlers.list_clients(update, context)
    elif value == MANAGE_CLIENTS:
        await admin_clients_handlers.list_clients(update, context, manage=True)
    elif value == ARCHIVE_CLIENTS:
        await admin_clients_handlers.list_clients(update, context, archived=True)
    elif value in (HEALTH, "health"):
        await admin_handlers.health_status(update, context)
    elif value == NOTIFICATIONS:
        await show_notifications(update, context)
    elif value in (STATUS, "broadcast_status"):
        await admin_handlers.broadcast_status(update, context, broadcast_service=context.bot_data["broadcast_service"])
    elif value == "view_day":
        await admin_handlers.view_day(update, context)
    elif value in (STATISTICS, "admin_stats"):
        return await statistics_handlers.show_therapist_statistics(update, context)
    elif value == WEEK:
        from .admin_week_handlers import show_week
        return await show_week(update, context)
    elif value == ABSENCES:
        from .admin_absence_handlers import show_absences
        return await show_absences(update, context)
    elif value == DIGESTS:
        from .admin_digest_handlers import show_settings
        return await show_settings(update, context)
    elif value in (TODAY, TOMORROW):
        target = datetime.now(DEFAULT_TIMEZONE).date() + timedelta(days=int(value == TOMORROW))
        await admin_handlers.send_day_appointments(update, context, target)
    elif value == HELP:
        await admin_handlers.admin_command_help(update, context)
    elif value in (CANCEL_BROADCAST, "broadcast_cancel", STOP, "terminate"):
        return await request_confirmation(update, context, stop=value in (STOP, "terminate"))
    else:
        await update.message.reply_text("Выберите действие кнопками панели.")
    return State.ADMIN_PANEL


async def show_notifications(update, context):
    if not await authorize(update):
        return
    service = context.bot_data.get("notifications")
    if service is None:
        await update.effective_message.reply_text("Очередь уведомлений пока недоступна.")
        return
    stats = service.summary()
    lines = [NOTIFICATIONS, "",
             f"Ожидают отправки: {stats.get('pending', 0)}",
             f"Отправляются: {stats.get('sending', 0)}",
             f"Доставлены: {stats.get('sent', 0)}",
             f"Не доставлены: {stats.get('failed', 0)}",
             f"Не отправляются (доступ/профиль): {stats.get('suppressed', 0)}"]
    for item in service.list_failed(limit=10):
        lines.append(f"• Получатель {item['recipient_id']}: попыток {item['attempts']}")
    lines.extend(["", "Временные ошибки повторяются автоматически с паузами. "
                  "Заблокировавшим бота сообщения повторно не отправляются.",
                  "Статус Telegram означает приём сообщения сервисом, а не прочтение клиентом."])
    await update.effective_message.reply_text("\n".join(lines))


async def receive_date(update: Update, context: ContextTypes.DEFAULT_TYPE) -> State | None:
    if not await authorize(update):
        return None
    raw = update.message.text.strip().replace(".", "-")
    if len(raw.split("-")) == 2:
        raw += f"-{datetime.now(DEFAULT_TIMEZONE).year}"
    try:
        target = datetime.strptime(raw, "%d-%m-%Y").date()
    except ValueError:
        await update.message.reply_text("Такой даты нет. Введите ДД.ММ или ДД.ММ.ГГГГ.",
                                       reply_markup=back_keyboard("schedule"))
        return State.ADMIN_VIEW_DATE
    common_utils.clear_user_conversation_data(context)
    context.user_data[UD_ADMIN_SECTION] = "schedule"
    await prepare_workspace(update, context, "schedule", inline=True)
    await admin_handlers.send_day_appointments(update, context, target)
    return State.ADMIN_PANEL


async def receive_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE) -> State | None:
    if not await authorize(update):
        context.user_data.pop("broadcast_message", None)
        return None
    return await admin_handlers.get_broadcast_message(
        update, context,
        reply_markup=ReplyKeyboardMarkup([[SEND], [BACK_TO_MAILINGS]], resize_keyboard=True),
    )


async def confirm_broadcast(update: Update, context: ContextTypes.DEFAULT_TYPE) -> State | None:
    if not await authorize(update):
        context.user_data.pop("broadcast_message", None)
        return None
    await admin_handlers.confirm_and_send_broadcast(
        update, context, broadcast_service=context.bot_data["broadcast_service"],
        confirmed=update.message.text.strip().lower() in (SEND.lower(), "да"),
    )
    return await open_menu(update, context, "broadcast")


async def start_client_search(update, context, *, archived=False) -> State | None:
    if not await authorize(update):
        return None
    common_utils.clear_user_conversation_data(context)
    if archived:
        context.user_data[UD_ADMIN_CLIENT_SEARCH] = {"archived": True}
    context.user_data[UD_ADMIN_SECTION] = "clients"
    # Inline callbacks from older messages must also replace this input keyboard.
    context.user_data[UD_ADMIN_PARENT_MENU] = "clients"
    await update.effective_message.reply_text(
        f"🔎 Поиск клиентов по имени · {'Архив' if archived else 'Активные'}\n\n"
        "Отправьте имя или его часть. Например, «Алексей» найдёт и «Алексей Иванов», "
        "и другие имена, содержащие «Алексей». Регистр букв не важен.\n\n"
        f"До {MAX_NAME_QUERY_LENGTH} символов. Кнопка ниже возвращает к клиентской базе.",
        reply_markup=back_keyboard("clients"),
    )
    return State.ADMIN_CLIENT_SEARCH


async def receive_client_search(update, context) -> State | None:
    if not await authorize(update):
        return None
    # Edits to earlier messages must not start a new search or replace its results.
    if update.message is None:
        return State.ADMIN_CLIENT_SEARCH
    search = context.user_data.get(UD_ADMIN_CLIENT_SEARCH)
    archived = isinstance(search, dict) and search.get("archived") is True
    try:
        name_query = normalize_name_query(update.message.text)
    except ValueError:
        context.user_data[UD_ADMIN_PARENT_MENU] = "clients"
        await update.message.reply_text(
            f"Введите имя или часть имени обычным текстом — от 1 до {MAX_NAME_QUERY_LENGTH} символов.",
            reply_markup=back_keyboard("clients"),
        )
        return State.ADMIN_CLIENT_SEARCH
    common_utils.clear_user_conversation_data(context)
    context.user_data[UD_ADMIN_SECTION] = "clients"
    await prepare_workspace(update, context, "clients", title="Результаты поиска · " + ("Архив" if archived else "Активные"))
    await admin_clients_handlers.list_clients(update, context, name_query=name_query,
                                             **({"archived": True} if archived else {}))
    return State.ADMIN_PANEL


async def receive_panel_text(update, context) -> State | None:
    if context.user_data.get(UD_ADMIN_SECTION) == "clients":
        if update.message is None:
            return State.ADMIN_PANEL
        return await receive_client_search(update, context)
    return await return_to_section(update, context)


async def clients_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> State | None:
    if not await authorize(update):
        return None
    if update.callback_query.data in {"admin_clients:search", "admin_clients:archive_search"}:
        await common_utils.answer_callback_safely(update.callback_query)
        return await start_client_search(update, context,
                                         **({"archived": True} if update.callback_query.data == "admin_clients:archive_search" else {}))
    # Сохраняем снимок/токены списка, но старую рассылку продолжать уже нельзя.
    context.user_data.pop("broadcast_message", None)
    context.user_data.pop(UD_ADMIN_ACTION, None)
    if context.user_data.get(UD_ADMIN_SECTION) != "clients" or context.user_data.get(UD_ADMIN_PARENT_MENU):
        await prepare_workspace(update, context, "clients")
    await admin_clients_handlers.list_clients(update, context)
    context.user_data[UD_ADMIN_SECTION] = "clients"
    return State.ADMIN_PANEL


async def access_callback(update, context) -> State | None:
    if not await authorize(update):
        return None
    context.user_data.pop("broadcast_message", None)
    context.user_data.pop(UD_ADMIN_ACTION, None)
    if context.user_data.get(UD_ADMIN_SECTION) != "clients" or context.user_data.get(UD_ADMIN_PARENT_MENU):
        await prepare_workspace(update, context, "clients")
    result = await admin_access_handlers.manage_access(update, context)
    context.user_data[UD_ADMIN_SECTION] = "clients"
    return result


async def panel_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> State | None:
    if not await authorize(update):
        return None
    await common_utils.answer_callback_safely(update.callback_query)
    try:
        await update.callback_query.edit_message_text("Возврат к разделу…", reply_markup=None)
    except TelegramError:
        pass  # Navigation still works when an older message can no longer be edited.
    return await open_menu(update, context, update.callback_query.data.split(":")[1])


async def request_confirmation(update: Update, context: ContextTypes.DEFAULT_TYPE, *, stop: bool) -> State:
    if stop:
        if not settings.ALLOW_REMOTE_TERMINATE:
            await update.message.reply_text("Удалённая остановка отключена. Остановите сервис на сервере.")
            return State.ADMIN_PANEL
        description = "Остановить бота? Клиенты временно не смогут им пользоваться."
        target = None
    else:
        service = context.bot_data["broadcast_service"]
        target = admin_handlers._broadcast_id_from_args(context)
        if target == -1:
            await update.message.reply_text("Использование: /broadcast_cancel [ID]")
            return State.ADMIN_PANEL
        progress = service.get_progress(target)
        if not progress or progress.status not in (BROADCAST_PENDING, BROADCAST_RUNNING):
            await update.message.reply_text("Нет незавершённой рассылки для отмены.")
            return State.ADMIN_PANEL
        target = progress.id
        description = (f"Отменить рассылку #{target}?\nУже доставленные сообщения останутся у клиентов.\n\n"
                       + format_broadcast_progress(progress))
    token = secrets.token_hex(8)
    context.user_data[UD_ADMIN_ACTION] = {
        "token": token, "expires": time.monotonic() + 300,
        "action": "stop" if stop else "cancel_broadcast", "target": target,
    }
    await update.message.reply_text(description, reply_markup=InlineKeyboardMarkup([
        [InlineKeyboardButton("Да, остановить бота" if stop else "Да, отменить рассылку",
                              callback_data=f"admin_action:confirm:{token}")],
        [InlineKeyboardButton("Нет, вернуться", callback_data=f"admin_action:cancel:{token}")],
    ]))
    return State.ADMIN_CONFIRM_ACTION


async def confirm_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> State | None:
    if not await authorize(update):
        return None
    query = update.callback_query
    action, token = query.data.split(":")[1:]
    pending = context.user_data.get(UD_ADMIN_ACTION)
    if not pending or pending["expires"] <= time.monotonic() or not hmac.compare_digest(pending["token"], token):
        await query.answer("Подтверждение устарело. Откройте панель заново: /admin.", show_alert=True)
        return None
    context.user_data.pop(UD_ADMIN_ACTION, None)
    await common_utils.answer_callback_safely(query)
    if action == "cancel":
        await query.edit_message_text("Действие отменено.")
    elif pending["action"] == "stop":
        if not settings.ALLOW_REMOTE_TERMINATE:
            await query.edit_message_text("Удалённая остановка отключена.")
        else:
            try:
                await query.edit_message_text("Команда принята. Бот выключается...")
            except TelegramError:
                pass  # A progress-only delivery failure must not lose confirmation.
            context.application.stop_running()
            return State.ADMIN_PANEL
    else:
        # Отменяется именно подтверждённый ID, не новая «последняя» рассылка.
        result = context.bot_data["broadcast_service"].cancel(pending["target"])
        await query.edit_message_text(format_broadcast_progress(result) if result else "Рассылка не найдена.")
    return await open_menu(update, context, "system" if pending["action"] == "stop" else "broadcast")


def entry_handlers() -> list:
    """Точки входа в общем ConversationHandler, включая восстановление после рестарта."""
    return [
        CommandHandler(COMMANDS, dispatch),
        CallbackQueryHandler(access_callback, pattern=admin_access_handlers.CALLBACK_PATTERN),
        MessageHandler(filters.Text(MENU_TEXTS), dispatch),
        CallbackQueryHandler(clients_callback, pattern=admin_clients_handlers.CLIENTS_CALLBACK_PATTERN),
        CallbackQueryHandler(confirm_action, pattern=CONFIRM_PATTERN),
        CallbackQueryHandler(panel_callback, pattern=r"^admin_panel:(?:open|clients|schedule|broadcast|system)$"),
    ]


def state_handlers() -> dict:
    from .admin_week_handlers import build_handlers
    text = filters.TEXT & ~filters.COMMAND
    handlers = {
        state: [CommandHandler("cancel", return_to_section), MessageHandler(text, callback)]
        for state, callback in {
            State.ADMIN_PANEL: receive_panel_text,
            State.ADMIN_VIEW_DATE: receive_date,
            State.ADMIN_CONFIRM_ACTION: return_to_section,
            State.AWAITING_BROADCAST_MESSAGE: receive_broadcast,
            State.AWAITING_BROADCAST_CONFIRMATION: confirm_broadcast,
        }.items()
    }
    handlers[State.ADMIN_CLIENT_SEARCH] = [
        CommandHandler("cancel", return_to_section),
        MessageHandler(filters.ALL & ~filters.COMMAND, receive_client_search),
    ]
    handlers[State.ADMIN_PANEL][:0] = build_handlers()
    return handlers
