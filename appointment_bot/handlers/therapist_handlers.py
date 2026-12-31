"""Read-only public therapist pages with restart-safe reply-keyboard navigation."""

from telegram import ReplyKeyboardMarkup
from telegram.ext import MessageHandler, filters

from .. import texts, therapist_profile
from . import common_utils
from .states import State


def entry_handlers():
    return [
        MessageHandler(filters.Text([
            texts.CONTACT_MENU_TEXT, texts.LEGACY_FORMAT_CONTACT_MENU_TEXT, texts.LEGACY_THERAPIST_CONTACT_MENU_TEXT,
        ]), show_therapist_contact_menu),
        MessageHandler(filters.Text([texts.THERAPIST_MENU_TEXT]), show_therapist_menu),
        MessageHandler(filters.Text([texts.THERAPIST_ABOUT_TEXT]), show_about),
        MessageHandler(filters.Text([texts.THERAPIST_EDUCATION_TEXT]), show_education),
        MessageHandler(filters.Text([texts.THERAPIST_FORMAT_TEXT]), show_format_and_cost),
    ]


def state_handlers():
    return {
        State.THERAPIST_CONTACT_MENU: [MessageHandler(filters.ALL & ~filters.COMMAND, menu_choice)],
        State.THERAPIST_MENU: [MessageHandler(filters.ALL & ~filters.COMMAND, therapist_choice)],
        State.THERAPIST_PAGE: [MessageHandler(filters.ALL & ~filters.COMMAND, page_choice)],
    }


async def _private(update):
    user, chat = update.effective_user, update.effective_chat
    if user and chat and chat.type == 'private' and chat.id == user.id and user.id > 0:
        return True
    if update.effective_message:
        await update.effective_message.reply_text("Этот раздел доступен в личном чате с ботом.")
    return False


async def _show(update, context, text, buttons, state):
    if not await _private(update):
        return None
    common_utils.clear_user_conversation_data(context)
    await update.effective_message.reply_text(
        text, parse_mode=None, disable_web_page_preview=True,
        reply_markup=ReplyKeyboardMarkup(
            [[label] for label in (*buttons, texts.BACK_BUTTON_TEXT)], resize_keyboard=True,
        ),
    )
    return state


async def show_therapist_contact_menu(update, context):
    return await _show(
        update, context, f"{texts.CONTACT_MENU_TEXT}\n\n"
        "Узнайте больше о терапевте, формате и стоимости встреч или выберите способ связи.",
        (texts.THERAPIST_EDUCATION_TEXT, texts.THERAPIST_ABOUT_TEXT,
         texts.THERAPIST_FORMAT_TEXT, texts.CONTACT_DETAILS_TEXT),
        State.THERAPIST_CONTACT_MENU,
    )


async def show_therapist_menu(update, context):
    # A reply keyboard from the previous release must not reopen the removed level.
    return await show_therapist_contact_menu(update, context)


async def show_about(update, context):
    return await _show(update, context, therapist_profile.ABOUT_TEXT, (), State.THERAPIST_PAGE)


async def show_education(update, context):
    return await _show(update, context, therapist_profile.EDUCATION_TEXT, (), State.THERAPIST_PAGE)


async def show_format_and_cost(update, context):
    return await _show(update, context, therapist_profile.FORMAT_AND_COST_TEXT, (), State.THERAPIST_PAGE)


def _is_back(update):
    return update.message and update.message.text in (texts.BACK_BUTTON_TEXT, texts.CANCEL_ACTION_TEXT)


async def menu_choice(update, context):
    if not await _private(update):
        return None
    if _is_back(update):
        return await common_utils.show_main_menu(update, context)
    return await show_therapist_contact_menu(update, context)


async def therapist_choice(update, context):
    # Compatibility with a conversation left on the old intermediate menu.
    return await show_therapist_contact_menu(update, context)


async def page_choice(update, context):
    if not await _private(update):
        return None
    if _is_back(update):
        return await show_therapist_contact_menu(update, context)
    return await _show(update, context,
                       f"Нажмите «Назад», чтобы вернуться в раздел «{texts.CONTACT_MENU_TITLE}».",
                       (), State.THERAPIST_PAGE)
