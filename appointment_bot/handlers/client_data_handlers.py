"""Personal data editing and bulk actions, separate from reminder settings."""
import secrets
import time

from telegram import InlineKeyboardButton as Button, InlineKeyboardMarkup, ReplyKeyboardRemove
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler, MessageHandler, filters

from .. import client_data, texts, bot_keyboards
from ..backups import BackupError
from ..client_admin import ClientDeletionBusyError
from ..therapy_goals import GoalRejected
from . import common_utils, constants as c
from .profile_edit_handlers import _database
from .states import State

TTL = 600


def entry_handlers():
    return [MessageHandler(filters.Text([texts.MY_DATA_TEXT, texts.DELETE_ME_TEXT]), show_menu),
            CallbackQueryHandler(handle_callback, pattern=r"^client_data:")]


def state_handlers():
    return {State.CLIENT_DATA: [CommandHandler("cancel", go_back),
                               MessageHandler(filters.ALL & ~filters.COMMAND, go_back)]}


async def _send(update, context, text, markup):
    options = dict(reply_markup=markup, parse_mode=None, disable_web_page_preview=True)
    if update.callback_query and getattr(update.effective_message, "has_protected_content", False):
        try:
            await update.callback_query.edit_message_text(text, **options)
            return True
        except TelegramError:
            pass
    try:
        await context.bot.send_message(update.effective_user.id, text, protect_content=True, **options)
        return True
    except TelegramError:
        context.user_data.pop(c.UD_CLIENT_DATA, None)
        return False


async def _render(update, context, text, actions, *, origin="data", preview=None):
    token = secrets.token_hex(8)
    view = dict(actor=update.effective_user.id, token=token, expires=time.monotonic() + TTL,
                actions={action for action, _ in actions}, origin=origin, preview=preview)
    context.user_data[c.UD_CLIENT_DATA] = view
    markup = InlineKeyboardMarkup([[Button(label, callback_data=f"client_data:{action}:{token}")]
                                  for action, label in actions])
    await _send(update, context, text, markup)
    return State.CLIENT_DATA


async def show_menu(update, context, notice=""):
    if not await common_utils.require_private_chat(update):
        return None
    common_utils.clear_user_conversation_data(context)
    if update.message and not await _send(update, context, texts.MY_DATA_TEXT, ReplyKeyboardRemove()):
        return State.EDIT_INFO_MENU
    return await _render(update, context, (notice + "\n\n" if notice else "") +
        "🗂️ Мои данные\n\n"
        "Изменение имени и контакта. Очистка материалов и удаление профиля — с подтверждением.\n"
        "Одну карточку можно удалить в «Моей терапии».",
        [("name", texts.EDIT_NAME_TEXT), ("contact", texts.EDIT_CONTACT_TEXT),
         ("therapy", "🧹 Очистить цели и практики"), ("profile", "🗑️ Удалить профиль"),
         ("back", "⬅️ К настройкам")])


async def _return_reminders(update, context, notice=None):
    from .reminder_handlers import _show_settings
    common_utils.clear_user_conversation_data(context)
    return await _show_settings(update, context, _database(context), notice=notice)


async def show_confirmation(update, context, kind):
    if not await common_utils.require_private_chat(update):
        return None
    common_utils.clear_user_conversation_data(context)
    origin = "reminders" if kind == "reminders" else "data"
    db = _database(context)
    try:
        if db is None:
            raise GoalRejected("Не удалось прочитать данные. Попробуйте позже.")
        preview = client_data.preview(db, update.effective_user.id, kind)
    except GoalRejected as error:
        return (await _return_reminders(update, context, str(error)) if origin == "reminders"
                else await show_menu(update, context, str(error)))
    if kind == "therapy":
        if not preview.goals and not preview.practices:
            return await show_menu(update, context, "Целей и практик пока нет — удалять нечего.")
        text = (f"🧹 Очистить «Мою терапию»?\n\nЦелей: {preview.goals}\nПрактик: {preview.practices}\n\n"
                "Карточки исчезнут у вас и терапевта; их напоминания выключатся. Профиль и встречи сохранятся.\n\n"
                "Отменить удаление нельзя. Создаётся резервная копия. Старые сообщения и копии "
                "(включая локальные копии) останутся.")
        confirm = "🗑️ Удалить цели и практики"
    else:
        text = ("🔕 Отключить все напоминания?\n\n"
                "Выключатся напоминания перед сессией, о повторной записи, целях и практиках. "
                "Включить обратно можно в настройках.\n\n"
                "Карточки и встречи сохранятся. Уведомления о записи, отмене и переносе, а также лист ожидания — без изменений. "
                "Уже отправленное сообщение отозвать нельзя.")
        confirm = "🔕 Отключить все напоминания"
    return await _render(update, context, text,
        [("confirm", confirm), ("back", "⬅️ К напоминаниям" if origin == "reminders" else "⬅️ Мои данные")],
        origin=origin, preview=preview)


async def go_back(update, context):
    if not await common_utils.require_private_chat(update):
        return None
    view = context.user_data.get(c.UD_CLIENT_DATA, {})
    if view.get("origin") == "reminders":
        return await _return_reminders(update, context)
    if view.get("preview") is not None:
        return await show_menu(update, context)
    from .profile_edit_handlers import show_settings
    return await show_settings(update, context)


async def handle_callback(update, context):
    if not await common_utils.require_private_chat(update) or update.callback_query is None:
        return None
    await common_utils.answer_callback_safely(update.callback_query)
    parts = (update.callback_query.data or "").split(":")
    view = context.user_data.get(c.UD_CLIENT_DATA)
    if (len(parts) != 3 or not isinstance(view, dict) or view.get("actor") != update.effective_user.id
            or view.get("token") != parts[2] or view.get("expires", 0) <= time.monotonic()
            or parts[1] not in view.get("actions", ())):
        return await show_menu(update, context, "Эта кнопка устарела. Выберите действие заново.")
    context.user_data.pop(c.UD_CLIENT_DATA, None)  # Claim before the first await.
    action, origin, preview = parts[1], view["origin"], view["preview"]
    if action in ("name", "contact"):
        from .profile_edit_handlers import prompt_profile_edit
        return await prompt_profile_edit(update, context, contact=action == "contact")
    if action == "back":
        if origin == "reminders":
            return await _return_reminders(update, context)
        if preview is not None:
            return await show_menu(update, context)
        from .profile_edit_handlers import show_settings
        return await show_settings(update, context)
    if action == "therapy":
        return await show_confirmation(update, context, "therapy")
    if action == "profile":
        common_utils.clear_user_conversation_data(context)
        context.user_data[c.UD_CLIENT_DATA] = {"profile_return": True}
        token = common_utils.issue_action_token(context, c.UD_PROFILE_DELETE_TOKEN)
        if not await _send(update, context, texts.MSG_DELETE_CONFIRMATION,
                           bot_keyboards.create_delete_confirmation_keyboard(token, back_text="⬅️ Мои данные")):
            context.user_data.pop(c.UD_PROFILE_DELETE_TOKEN, None)
        return State.DELETING_USER
    service = context.bot_data.get("scheduler_service")
    try:
        if service is None:
            raise GoalRejected("Безопасное изменение временно недоступно. Попробуйте позже.")
        await service.apply_client_data_action(update.effective_user.id, preview)
    except (GoalRejected, ClientDeletionBusyError) as error:
        notice = str(error)
    except BackupError:
        notice = "Не удалось создать проверенный резерв. Карточки не удалены. Попробуйте позже."
    else:
        notice = ("✅ Все напоминания выключены." if origin == "reminders" else
                  "✅ Цели и практики удалены, напоминания о них выключены. Профиль и встречи сохранены.")
    return (await _return_reminders(update, context, notice) if origin == "reminders"
            else await show_menu(update, context, notice))
