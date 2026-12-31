"""Shared goals/practices UI with category-bound callbacks and opt-in reminders."""

import datetime as dt
import re
import secrets
import time

from telegram import InlineKeyboardButton as Button, InlineKeyboardMarkup, ReplyKeyboardMarkup, ReplyKeyboardRemove
from telegram.error import TelegramError
from telegram.ext import CallbackQueryHandler, CommandHandler, MessageHandler, filters

from .. import goal_reminders, texts, therapy_goals as goals
from ..client_timezones import timezone_for, timezone_label
from ..config import settings
from . import common_utils, constants as c
from .profile_edit_handlers import _database
from .states import State

TIME_PRESETS = (660, 900, 1140)
LIST_SIZE = 6
TTL = 600
UNAVAILABLE = "Не удалось открыть раздел. Попробуйте позже."
COPY = {
    "goals": dict(heading=texts.THERAPY_GOALS_TEXT, noun="Цель", genitive="цели", accusative="цель",
                  back="⬅️ К целям", reminder="🔔 Напоминания о целях",
                  empty="Целей пока нет. Добавьте то, над чем работаете с терапевтом."),
    "practices": dict(heading=texts.THERAPY_PRACTICES_TEXT, noun="Практика", genitive="практики", accusative="практику",
                      back="⬅️ К практикам", reminder="🔔 Напоминания о практиках",
                      empty="Практик пока нет. Вы или терапевт можете добавить упражнение для работы между сессиями. Без оценок и отчётов."),
}


def entry_handlers():
    return [MessageHandler(filters.Text([texts.THERAPY_MENU_TEXT]), show_menu),
            MessageHandler(filters.Text([texts.THERAPY_GOALS_TEXT]), open_goals),
            MessageHandler(filters.Text([texts.THERAPY_PRACTICES_TEXT]), open_practices),
            CallbackQueryHandler(handle_callback, pattern=r"^therapy_(?:goals|practices):")]


def state_handlers():
    handlers = {state: [CommandHandler("cancel", cancel), MessageHandler(filters.ALL & ~filters.COMMAND, handle_text)]
                for state in (State.THERAPY_GOALS, State.THERAPY_PRACTICES)}
    return {State.THERAPY_MENU: [MessageHandler(filters.ALL & ~filters.COMMAND, menu_choice)], **handlers}


async def _display(update, context, text, markup):
    message = update.effective_message
    options = dict(reply_markup=markup, parse_mode=None, disable_web_page_preview=True)
    if "\n" in text:
        options["entities"] = common_utils.heading_entities(text)
    if (isinstance(markup, InlineKeyboardMarkup) and update.callback_query and message is not None
            and getattr(message, "is_accessible", True) and getattr(message, "has_protected_content", False)):
        try:
            await update.callback_query.edit_message_text(text, **options)
            return True
        except TelegramError:
            pass  # A stale message can still open a fresh protected screen.
    try:
        await context.bot.send_message(update.effective_user.id, text, protect_content=True, **options)
    except TelegramError:
        # No payload or exception: Telegram errors can contain the private text.
        data = context.user_data.get(c.UD_THERAPY_GOALS)
        if data:
            data.pop("token", None)
        return False
    return True


async def show_menu(update, context):
    if not await common_utils.require_private_chat(update):
        return None
    common_utils.clear_user_conversation_data(context)
    await _display(update, context,
        "🌿 Моя терапия\n\n🎯 Цели терапии — над чем вы работаете.\n"
        "🌱 Между встречами — практики и упражнения.\n\n"
        "Карточки видите и редактируете вы и терапевт. Напоминания по умолчанию выключены.\n\n"
        + texts.THERAPY_PRIVACY_NOTICE,
        ReplyKeyboardMarkup([[texts.THERAPY_GOALS_TEXT], [texts.THERAPY_PRACTICES_TEXT],
                             [texts.BACK_BUTTON_TEXT]], resize_keyboard=True))
    return State.THERAPY_MENU


async def menu_choice(update, context):
    if update.message and update.message.text == texts.BACK_BUTTON_TEXT:
        return await common_utils.show_main_menu(update, context)
    return await show_menu(update, context)


async def _begin(update, context, client_id, *, admin=False, return_page=0, return_query=None, return_archived=False,
                 return_schedule=None, kind="goals", reminder_owner=None):
    if not await common_utils.require_private_chat(update):
        return False
    goals.authorize(update.effective_user.id, client_id, admin=admin)
    goals.models_for(kind)
    common_utils.clear_user_conversation_data(context)
    data = context.user_data[c.UD_THERAPY_GOALS] = dict(
        actor=update.effective_user.id, client_id=client_id, admin=admin,
        return_page=return_page, return_query=return_query, return_archived=return_archived,
        return_reminders=False, kind=kind, return_schedule=return_schedule,
    )
    if admin:
        context.user_data[c.UD_ADMIN_SECTION] = "clients"
    if reminder_owner is not None:
        data["generation"], data["name"] = reminder_owner
        data["return_reminders"] = True
        return True  # The admin card already has an inline keyboard.
    # The storage notice has one home: the "Моя терапия" menu. Removing the
    # reply keyboard must not repeat it on every card/reminder navigation.
    displayed = await _display(update, context, COPY[kind]["heading"], ReplyKeyboardRemove())
    if not displayed:
        context.user_data.pop(c.UD_THERAPY_GOALS, None)
    return displayed


async def _render(update, context, stage, text, controls, *, groups=()):
    data = context.user_data[c.UD_THERAPY_GOALS]
    token = secrets.token_hex(8)
    data.update(stage=stage, token=token, expires=time.monotonic() + TTL, actions={action for action, _ in controls})
    buttons = {action: Button(label, callback_data=f"therapy_{data['kind']}:{action}:{token}")
               for action, label in controls}
    grouped = {action: group for group in groups for action in group}
    rows, placed = [], set()
    for action, _ in controls:
        if action not in placed:
            group = grouped.get(action, (action,))
            rows.append([buttons[item] for item in group if item in buttons])
            placed.update(group)
    if stage != "list":
        data.pop("choices", None)
    if data.get("admin") and data.get("return_reminders"):
        text = "Клиент: " + " ".join(data["name"].split())[:80] + "\n\n" + text
    await _display(update, context, text, InlineKeyboardMarkup(rows))
    return State.THERAPY_GOALS if data["kind"] == "goals" else State.THERAPY_PRACTICES


async def _failure(update, context, message):
    data = context.user_data.get(c.UD_THERAPY_GOALS)
    if not data:
        return await common_utils.show_main_menu(update, context, message)
    if data.get("admin") and not goals.therapist_allowed(update.effective_user.id):
        common_utils.clear_user_conversation_data(context)
        return await common_utils.show_main_menu(update, context, "Этот раздел недоступен.")
    data.pop("draft", None)
    # Keep only the selected identity for recovery, never a stale editable snapshot.
    data.pop("goal", None)
    if data.get("return_reminders"):
        return await _render(update, context, "error", message, [("exit", "⬅️ К напоминаниям")])
    return await _render(update, context, "error", message,
                         [("view", "Открыть раздел"), ("exit", "⬅️ Назад")])


def _read(context, data):
    db = _database(context)
    if db is None:
        raise goals.GoalRejected(UNAVAILABLE)
    result = goals.view(db, data["actor"], data["client_id"], admin=data["admin"], expected=data.get("generation"), kind=data["kind"])
    data["generation"], data["name"] = result[:2]
    return result[2]


def _header(data):
    header = COPY[data["kind"]]["heading"]
    if data["admin"]:
        header += "\nКлиент: " + " ".join(data["name"].split())[:100]
    return header


def _editable_card(context, data):
    db, cached = _database(context), data.get("goal")
    if db is None or cached is None:
        raise goals.GoalRejected(UNAVAILABLE)
    current = goals.read_card(db, data["actor"], data["client_id"], generation=data["generation"],
                              goal_id=cached.goal_id, version=cached.version, admin=data["admin"], kind=data["kind"])
    data["goal"] = current
    return current


async def _show(update, context, *, offset=0, goal_id=None, notice=""):
    data = context.user_data[c.UD_THERAPY_GOALS]
    copy = COPY[data["kind"]]
    found = _read(context, data)
    data.pop("draft", None)
    explicit_selection = goal_id is not None
    index = data.get("index", 0)
    goal_id = goal_id or data.get("selected_id")
    if goal_id is not None:
        selected = next((i for i, goal in enumerate(found) if goal.goal_id == goal_id), None)
        if selected is None and explicit_selection:
            return await _show_list(update, context, notice="Эта карточка уже удалена. Выберите другую.", found=found)
        if selected is not None:
            index = selected
    index = max(0, min(index + offset, len(found) - 1))
    data["index"] = index
    header = _header(data)
    controls = []
    if found:
        goal = found[index]
        data["goal"] = goal
        data["selected_id"] = goal.goal_id
        author = ("терапевт" if goal.created_role == "therapist" else "клиент") if data["admin"] else (
            settings.BOT_CONTACT_NAME if goal.created_role == "therapist" else "вы")
        created = dt.datetime.fromtimestamp(goal.created_at, dt.timezone.utc).astimezone(timezone_for(settings.DEFAULT_TIMEZONE_STR))
        text = (f"{header}\n\n{goal.title}\n\n{goal.description}\n\nДобавил: {author}."
                f"\nДата добавления: {created:%d.%m.%Y}")
        if len(found) > 1:
            text += f"\n\n{copy['noun']} {index + 1} из {len(found)}"
            if index:
                controls.append(("previous", "←"))
            controls.append(("list", "📋 Список"))
            if index + 1 < len(found):
                controls.append(("next", "→"))
        controls.append(("edit", "✏️ Изменить"))
    else:
        data.pop("goal", None)
        data.pop("selected_id", None)
        text = header + "\n\n" + copy["empty"]
    if len(found) < goals.MAX_GOALS:
        controls.append(("add", "➕ Добавить" if found else "➕ Добавить " + copy["accusative"]))
    if not data["admin"]:
        controls.append(("settings", copy["reminder"]))
    controls.append(("exit", "⬅️ К карточке клиента" if data["admin"] else "⬅️ Моя терапия"))
    return await _render(update, context, "card", (notice + "\n\n" if notice else "") + text, controls,
                         groups=(("previous", "list", "next"), ("edit", "add")))


async def _show_list(update, context, *, page=None, notice="", found=None):
    data = context.user_data[c.UD_THERAPY_GOALS]
    if found is None:
        found = _read(context, data)
    data.pop("draft", None)
    pages = max(1, (len(found) + LIST_SIZE - 1) // LIST_SIZE)
    page = max(0, min(data.get("index", 0) // LIST_SIZE if page is None else page, pages - 1))
    data["list_page"] = page
    data["choices"] = {f"pick_{i}": item.goal_id for i, item in enumerate(found)
                       if page * LIST_SIZE <= i < (page + 1) * LIST_SIZE}
    text = _header(data) + "\n\n" + ("Выберите карточку по названию." if found else COPY[data["kind"]]["empty"])
    controls = [(f"pick_{i}", f"{i + 1}. {item.title}") for i, item in enumerate(found)
                if f"pick_{i}" in data["choices"]]
    if pages > 1:
        text += f"\n\nСтраница {page + 1} из {pages}"
        if page:
            controls.append(("list_previous", "← Назад"))
        if page + 1 < pages:
            controls.append(("list_next", "Далее →"))
    if found and data.get("selected_id"):
        controls.append(("view", "⬅️ К карточке"))
    else:
        controls.append(("view", "⬅️ К разделу"))
    return await _render(update, context, "list", (notice + "\n\n" if notice else "") + text, controls,
                         groups=(("list_previous", "list_next"),))


async def _edit_menu(update, context):
    data = context.user_data[c.UD_THERAPY_GOALS]
    copy = COPY[data["kind"]]
    goal = _editable_card(context, data)
    return await _render(update, context, "edit", f"✏️ Изменить {copy['accusative']}\n\n{goal.title}\n\nЧто изменить?",
        [("title", "Название"), ("description", "Описание"), ("delete", "🗑 Удалить " + copy["accusative"]),
         ("view", "⬅️ К карточке")], groups=(("title", "description"),))


async def open_goals(update, context, *, kind="goals"):
    try:
        if not await _begin(update, context, update.effective_user.id, kind=kind):
            return None
        return await _show(update, context)
    except goals.GoalRejected as error:
        return await _failure(update, context, str(error))


async def open_practices(update, context):
    return await open_goals(update, context, kind="practices")


async def begin_admin(update, context, client_id, **return_options):
    try:
        if not await _begin(update, context, client_id, admin=True, **return_options):
            return None
        if context.user_data[c.UD_THERAPY_GOALS]["return_reminders"]:
            return await _preferences(update, context)
        return await _show(update, context)
    except goals.GoalRejected as error:
        return await _failure(update, context, str(error))


async def _exit(update, context):
    data = context.user_data.get(c.UD_THERAPY_GOALS, {})
    if data.get("admin"):
        from .admin_client_card_handlers import begin_for_client
        return await begin_for_client(update, context, {"chat_id": data["client_id"]},
            return_page=data["return_page"], return_query=data["return_query"], return_archived=data["return_archived"],
            return_schedule=data.get("return_schedule"),
            **({"reminder_generation": data["generation"]} if data.get("return_reminders") else {}))
    if data.get("return_reminders"):
        from .reminder_handlers import prompt_for_reminder_hours
        common_utils.clear_user_conversation_data(context)
        return await prompt_for_reminder_hours(update, context, db=_database(context))
    return await show_menu(update, context)


async def cancel(update, context):
    if not await common_utils.require_private_chat(update):
        return None
    return await _exit(update, context)


async def _preferences(update, context, notice=""):
    data = context.user_data[c.UD_THERAPY_GOALS]
    copy = COPY[data["kind"]]
    pref = goal_reminders.read_preference(_database(context), data["actor"], kind=data["kind"],
        client_id=data["client_id"] if data["admin"] else None, expected_generation=data.get("generation"))
    data.update(preference=pref, generation=pref["generation"])
    data.pop("draft", None)
    text = copy["reminder"] + "\n\n"
    if pref["mask"]:
        text += f"Включены — {goal_reminders.format_schedule(pref['mask'], pref['minute'])}."
        if pref["next_due_at"] is not None:
            due = dt.datetime.fromtimestamp(pref["next_due_at"], dt.timezone.utc).astimezone(timezone_for(pref["zone"]))
            text += f"\nБлижайшее: {due:%d.%m.%Y в %H:%M}."
    else:
        text += "Выключены. Карточки всё равно доступны в меню."
    text += (f"\nЧасовой пояс: {timezone_label(pref['zone'])}.\n\nОдно напоминание обо всём разделе, "
             "без текста карточек. Если карточек нет, напоминание не придёт.")
    daily_label = "Изменить время" if pref["mask"] == goal_reminders.ALL_DAYS_MASK else "Каждый день"
    controls = [("daily", daily_label), ("schedule", "Выбрать дни недели")]
    if pref["mask"]:
        controls.append(("off", "Выключить напоминания"))
    controls.append(("pref_back", "⬅️ К напоминаниям" if data["return_reminders"] else copy["back"]))
    return await _render(update, context, "preferences", (notice + "\n\n" if notice else "") + text, controls)


async def open_preferences(update, context, *, from_reminders=False, kind="goals"):
    try:
        if not await _begin(update, context, update.effective_user.id, kind=kind):
            return None
        context.user_data[c.UD_THERAPY_GOALS]["return_reminders"] = from_reminders
        return await _preferences(update, context)
    except goals.GoalRejected as error:
        return await _failure(update, context, str(error))


async def _schedule(update, context, notice=""):
    data = context.user_data[c.UD_THERAPY_GOALS]
    draft = data["draft"]
    heading = COPY[data["kind"]]["reminder"]
    zone = timezone_label(data["preference"]["zone"])
    clock = f"{draft['minute'] // 60:02d}:{draft['minute'] % 60:02d}"
    controls = []
    if draft.get("daily"):
        text = f"{heading}\n\nКаждый день в {clock} ({zone}).\n\n"
    else:
        text = f"{heading} · дни и время\n\nЧасовой пояс: {zone}.\nВремя: {clock}.\n\nОтметьте дни недели. "
        controls = [(f"day_{i}", ("✓ " if draft["mask"] & (1 << i) else "") + day)
                    for i, day in enumerate(goal_reminders.WEEKDAYS)]
    text += "Выберите время кнопкой или напишите своё, например 08:45. Затем нажмите «Сохранить»."
    controls += [(f"time_{minute}", ("✓ " if draft["minute"] == minute else "") + f"{minute // 60:02d}:{minute % 60:02d}")
                 for minute in TIME_PRESETS]
    controls += [("save_schedule", "✅ Сохранить"), ("settings", "⬅️ Без изменений")]
    return await _render(update, context, "schedule", (notice + "\n\n" if notice else "") + text, controls,
        groups=(tuple(f"day_{i}" for i in range(4)), tuple(f"day_{i}" for i in range(4, 7)),
                tuple(f"time_{minute}" for minute in TIME_PRESETS)))


def _live(data, user_id):
    return (isinstance(data, dict) and data.get("actor") == user_id
            and isinstance(data.get("token"), str) and data.get("expires", 0) > time.monotonic())


async def handle_callback(update, context):
    if not await common_utils.require_private_chat(update) or update.callback_query is None:
        return None
    query = update.callback_query
    navigation = re.fullmatch(r"therapy_(goals|practices):(open|preferences)", query.data or "")
    if navigation:
        await common_utils.answer_callback_safely(query)
        return await (open_goals(update, context, kind=navigation[1]) if navigation[2] == "open"
                      else open_preferences(update, context, kind=navigation[1]))
    match = re.fullmatch(r"therapy_(goals|practices):([a-z_0-9]+):([a-f0-9]{16})", query.data or "")
    data = context.user_data.get(c.UD_THERAPY_GOALS)
    if (not _live(data, update.effective_user.id) or match is None or data.get("token") != match[3]
            or match[1] != data.get("kind") or match[2] not in data.get("actions", ())):
        await common_utils.answer_callback_safely(query, "Кнопка устарела. Откройте раздел заново.", show_alert=True)
        return None
    data.pop("token", None)  # Consume before the first await and every write.
    await common_utils.answer_callback_safely(query)
    if context.user_data.get(c.UD_THERAPY_GOALS) is not data:
        return None
    action, copy = match[2], COPY[data["kind"]]
    try:
        goals.authorize(data["actor"], data["client_id"], admin=data["admin"])
        if action == "exit":
            return await _exit(update, context)
        if action == "view":
            return await _show(update, context)
        if action in ("previous", "next"):
            return await _show(update, context, offset={"previous": -1, "next": 1}[action])
        if action == "list":
            return await _show_list(update, context)
        if action in ("list_previous", "list_next"):
            return await _show_list(update, context, page=data["list_page"] + (-1 if action == "list_previous" else 1))
        if action.startswith("pick_"):
            return await _show(update, context, goal_id=data["choices"][action])
        if action == "edit":
            return await _edit_menu(update, context)
        if action == "settings":
            return await _preferences(update, context)
        if action == "pref_back":
            return await _exit(update, context) if data["return_reminders"] else await _show(update, context)
        if action in ("daily", "schedule"):
            daily = action == "daily"
            pref = data["preference"]
            data["draft"] = dict(daily=daily, mask=goal_reminders.ALL_DAYS_MASK if daily else pref["mask"],
                                 minute=pref["minute"])
            return await _schedule(update, context)
        if action.startswith("day_"):
            data["draft"]["mask"] ^= 1 << int(action[4:])
            return await _schedule(update, context)
        if action.startswith("time_"):
            data["draft"]["minute"] = int(action[5:])
            return await _schedule(update, context)
        if action in ("save_schedule", "off"):
            pref = data["preference"]
            mask, minute = (0, pref["minute"]) if action == "off" else (data["draft"]["mask"], data["draft"]["minute"])
            if action != "off" and not mask:
                return await _schedule(update, context, "Выберите хотя бы один день.")
            goal_reminders.set_preference(_database(context), data["actor"], generation=pref["generation"],
                                         version=pref["version"], mask=mask, minute=minute, kind=data["kind"],
                                         client_id=data["client_id"] if data["admin"] else None, expected_zone=pref["zone"])
            return await _preferences(update, context, "✅ Настройка сохранена.")
        if action == "add":
            _read(context, data)
            data["draft"] = {"goal_id": secrets.token_hex(16)}
            return await _render(update, context, "new_title",
                f"Напишите название {copy['genitive']} (до 80 знаков).\n\nНазвание и описание будут видны вам и терапевту.",
                [("view", copy["back"])])
        if action in ("title", "description"):
            goal = _editable_card(context, data)
            return await _render(update, context, "edit_" + action,
                f"Сейчас:\n{getattr(goal, action)}\n\nПришлите новое {'название (до 80 знаков)' if action == 'title' else 'описание (до 2500 знаков)'} "
                "одним сообщением. Текст сохранится сразу и будет виден обеим сторонам.", [("view", "⬅️ Не менять")])
        if action == "delete":
            goal = _editable_card(context, data)
            return await _render(update, context, "delete",
                "Удалить эту " + copy["accusative"] + " из бота для вас обоих?\n\n" + goal.title +
                "\n\nРанее отправленные сообщения в Telegram останутся в переписке.",
                [("delete_confirm", "Да, удалить " + copy["accusative"]), ("view", "⬅️ Не удалять")])
        if action == "delete_confirm":
            goal = data["goal"]
            goals.remove(_database(context), data["actor"], data["client_id"], generation=data["generation"],
                         goal_id=goal.goal_id, version=goal.version, admin=data["admin"], kind=data["kind"])
            data.pop("selected_id", None)
            return await _show(update, context, notice="Карточка удалена из бота.")
    except goals.GoalRejected as error:
        return await _failure(update, context, str(error))


async def handle_text(update, context):
    if not await common_utils.require_private_chat(update) or update.message is None:
        return None
    data = context.user_data.get(c.UD_THERAPY_GOALS)
    if not _live(data, update.effective_user.id):
        return await common_utils.show_main_menu(update, context, "Диалог устарел. Откройте раздел заново.")
    if update.message.text in (texts.BACK_BUTTON_TEXT, texts.CANCEL_ACTION_TEXT):
        return await _exit(update, context)
    raw, stage = update.message.text, data["stage"]
    try:
        if stage == "schedule":
            goals.authorize(data["actor"], data["client_id"], admin=data["admin"])
            match = re.fullmatch(r"\s*([01]?\d|2[0-3]):([0-5]\d)\s*", raw or "")
            if match is None:
                return await _schedule(update, context, "Нужно время от 00:00 до 23:59, например 19:30.")
            data["draft"]["minute"] = int(match[1]) * 60 + int(match[2])
            return await _schedule(update, context)
        if stage == "new_title":
            data["draft"]["title"] = goals.text_value(raw, title=True)
            return await _render(update, context, "new_description",
                f"{data['draft']['title']}\n\nТеперь пришлите описание {COPY[data['kind']]['genitive']} (до 2500 знаков). После этого карточка сохранится "
                "и станет доступна вам и терапевту.", [("view", "⬅️ Не сохранять")])
        if stage in ("new_description", "edit_title", "edit_description"):
            value = goals.text_value(raw, title=stage == "edit_title")
            if stage == "new_description":
                draft = data["draft"]
                params = dict(goal_id=draft["goal_id"], title=draft["title"], description=value)
            else:
                goal = data["goal"]
                params = dict(goal_id=goal.goal_id, title=value if stage == "edit_title" else goal.title,
                              description=value if stage == "edit_description" else goal.description, version=goal.version)
            data.pop("token", None)
            saved = goals.save(_database(context), data["actor"], data["client_id"], generation=data["generation"],
                               admin=data["admin"], kind=data["kind"], **params)
            return await _show(update, context, goal_id=saved.goal_id, notice="✅ Сохранено.")
        if stage == "preferences":
            return await _preferences(update, context)
        if stage == "error" and data.get("return_reminders"):
            return await _exit(update, context)
        if stage == "list":
            return await _show_list(update, context, page=data["list_page"])
        if stage == "edit":
            return await _edit_menu(update, context)
        return await _show(update, context)
    except goals.GoalRejected as error:
        # Invalid input preserves the editor. Conflicts/DB failures never replay writes.
        if str(error).startswith(("Пришлите", "Нужно время")):
            return await _render(update, context, stage, str(error), [("view", COPY[data["kind"]]["back"])])
        return await _failure(update, context, str(error))
