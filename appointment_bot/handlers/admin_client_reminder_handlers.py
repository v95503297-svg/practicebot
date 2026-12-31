"""Reminder controls scoped to the client selected in the private admin card."""

from .. import client_card, client_data, session_reminder_preferences, texts, therapy_goals
from ..admin_booking import AdminBookingRejected, AdminBookingService
from ..next_booking_reminders import DELAYS, delay_label, set_preference
from ..reminder_settings import FIFTEEN_MINUTES_HOURS, SESSION_HOUR_PRESETS, format_reminder
from . import constants as c


def _current(update, context):
    data = context.user_data[c.UD_ADMIN_CLIENT_CARD]
    target = data["client"]["chat_id"]
    AdminBookingService.authorize(update.effective_user.id, target)
    pref = session_reminder_preferences.read(context.bot_data["db"], target)
    if pref is None or not pref.generation or pref.generation != data.get("generation"):
        raise AdminBookingRejected("Профиль клиента изменился. Откройте его карточку заново.")
    return pref


async def _screen(update, context, phase, pref, heading, body, controls, *, notice="", groups=()):
    from .admin_client_card_handlers import _render
    text = f"{heading}\nКлиент: {client_card.short(pref.name, 80)}"
    if body:
        text += "\n\n" + body
    if notice:
        text += "\n\n" + notice
    return await _render(update, context, phase, text, controls, groups=groups)


async def show(update, context, notice=""):
    pref = _current(update, context)
    controls = [(f"rem_slot_{slot}", f"Напоминание {slot} · {format_reminder(hours)}")
                for slot, hours in enumerate(pref[:2], start=1)]
    controls.append(("next_reminder", "📅 Следующая запись · " + delay_label(pref.next_booking_hours).lower()))
    if therapy_goals.therapist_allowed(update.effective_user.id):
        controls.extend([("rem_goals", "🎯 О целях терапии"), ("rem_practices", "🌱 О практиках"),
                         ("rem_disable", "🔕 Выключить все напоминания")])
    controls.append(("card", "⬅️ К карточке клиента"))
    return await _screen(update, context, "reminders", pref, "🔔 Напоминания клиента",
        "Напоминания 1 и 2 приходят перед назначенной сессией. Клиент может изменить любую настройку в своём профиле.",
        controls, notice=notice)


async def _session(update, context, pref, slot, *, more=False, notice=""):
    data = context.user_data[c.UD_ADMIN_CLIENT_CARD]
    data.update(reminder_slot=slot, reminder_previous=pref[slot - 1])
    rows = [range(start, start + 4) for start in range(1, 25, 4)] if more else SESSION_HOUR_PRESETS
    controls = [] if more else [("rem_minutes", "За 15 мин.")]
    groups = []
    for row in rows:
        groups.append(tuple(f"rem_hours_{hours}" for hours in row))
        controls.extend((f"rem_hours_{hours}", f"{hours} ч.") for hours in row)
    if more:
        controls.append((f"rem_slot_{slot}", "⬅️ К быстрым вариантам"))
    else:
        controls.extend([("rem_more", "Другой интервал"), ("rem_off", "🔕 Выключить")])
    controls.append(("reminders", "⬅️ К напоминаниям"))
    return await _screen(update, context, "session_reminder", pref, f"🔔 Напоминание {slot} перед сессией",
        f"Сейчас: {format_reminder(pref[slot - 1]).rstrip('.')}.\nЗа сколько до встречи напомнить клиенту?",
        controls, notice=notice, groups=groups)


async def _next(update, context, pref, notice=""):
    context.user_data[c.UD_ADMIN_CLIENT_CARD]["next_hours"] = pref.next_booking_hours
    controls = [(f"next_hours_{hours}", label) for hours, label in DELAYS.items()]
    controls.extend([("next_hours_off", "🔕 Выключить"), ("reminders", "⬅️ К напоминаниям")])
    return await _screen(update, context, "next_reminder", pref, texts.NEXT_BOOKING_REMINDER_TEXT,
        f"Сейчас: {delay_label(pref.next_booking_hours)}.\n\nПосле сессии бот напомнит записаться, "
        "если у клиента нет ни следующей встречи, ни регулярного расписания.", controls, notice=notice)


async def handle(update, context, action):
    if action == "reminders":
        return await show(update, context)
    data = context.user_data[c.UD_ADMIN_CLIENT_CARD]
    db, actor, target = context.bot_data["db"], update.effective_user.id, data["client"]["chat_id"]
    pref = _current(update, context)
    if action in ("rem_slot_1", "rem_slot_2"):
        return await _session(update, context, pref, int(action[-1]))
    if action == "rem_more":
        return await _session(update, context, pref, data["reminder_slot"], more=True)
    if action in ("rem_minutes", "rem_off") or action.startswith("rem_hours_"):
        slot = data["reminder_slot"]
        hours = {"rem_minutes": FIFTEEN_MINUTES_HOURS, "rem_off": None}
        selected = int(action.removeprefix("rem_hours_")) if action.startswith("rem_hours_") else hours[action]
        try:
            saved = session_reminder_preferences.set_interval(db, target, selected, slot=slot,
                expected=(data["generation"], data["reminder_previous"]))
        except ValueError as error:
            return await _session(update, context, _current(update, context), slot, notice=str(error))
        if not saved:
            raise AdminBookingRejected("Профиль клиента изменился. Откройте карточку заново.")
        return await show(update, context, f"✅ Напоминание {slot} сохранено.")
    if action == "next_reminder":
        return await _next(update, context, pref)
    if action.startswith("next_hours_"):
        value = action.removeprefix("next_hours_")
        saved = set_preference(db, target, None if value == "off" else int(value),
            expected_profile=data["generation"], expected_hours=data["next_hours"])
        return await _next(update, context, _current(update, context),
            "✅ Настройка сохранена." if saved else "Настройка уже изменилась. Проверьте актуальное значение.")
    if action in ("rem_goals", "rem_practices"):
        from .therapy_goal_handlers import begin_admin
        return await begin_admin(update, context, target, kind=action.removeprefix("rem_"),
            reminder_owner=(pref.generation, pref.name), return_page=data["return_page"],
            return_query=data.get("return_query"), return_archived=data.get("return_archived", False),
            return_schedule=data.get("return_schedule"))
    if action == "rem_disable":
        preview = client_data.preview(db, target, "reminders", therapist_id=actor)
        if preview.generation != data["generation"]:
            raise AdminBookingRejected("Профиль клиента изменился. Откройте карточку заново.")
        data["reminder_preview"] = preview
        return await _screen(update, context, "disable_reminders", pref, "🔕 Выключить все напоминания?",
            "Будут выключены оба напоминания перед сессией, о следующей записи, целях и практиках.",
            [("rem_confirm_off", "Да, выключить все"), ("reminders", "⬅️ К напоминаниям")])
    if action == "rem_confirm_off":
        scheduler = context.bot_data.get("scheduler_service")
        if scheduler is None:
            raise AdminBookingRejected("Не удалось выключить напоминания. Попробуйте позже.")
        await scheduler.apply_client_data_action(target, data.pop("reminder_preview"), therapist_id=actor)
        return await show(update, context, "✅ Все напоминания клиента выключены.")
    raise AdminBookingRejected("Кнопка устарела. Откройте напоминания заново.")
