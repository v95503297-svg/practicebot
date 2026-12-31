"""Read-only administrative client card; names never establish event ownership."""

from .config import SCHEDULE_LABEL
import datetime as dt
from copy import deepcopy

from sqlalchemy import select

from . import google_calendar_services as calendar
from .admin_booking import AdminBookingRejected, AdminBookingService
from .config import DEFAULT_TIMEZONE, MAX_MANUAL_BOOKING_DAYS_AHEAD
from .database_models import BlockedUser, Client, ClientArchive, MeetingHistoryProfile, RecurringBooking, RecurringPause
from .recurrence import format_schedule
from .reminder_settings import format_reminders
from .repositories import DatabaseOperationError
from .rescheduling import future_owned, interval, suitable_slot


def _well_formed_event(event):
    if not isinstance(event, dict):
        return False
    extended = event.get("extendedProperties")
    return bool(all(isinstance(event.get(key), str) and event[key] for key in ("id", "etag", "summary"))
                and isinstance(extended, dict) and isinstance(extended.get("private"), dict)
                and interval(event) is not None)


def _selectable(event, client_id):
    return _well_formed_event(event) and future_owned(event, client_id)


def _access(session, client_id, expected_client, *, include_settings=False):
    columns = [Client.chat_id, Client.name, Client.telegram_contact, Client.reminder_hours]
    if include_settings:
        columns.extend([Client.second_reminder_hours, select(MeetingHistoryProfile.generation)
                        .where(MeetingHistoryProfile.chat_id == client_id).scalar_subquery().label("generation")])
    client = session.execute(select(
        *columns,
        select(BlockedUser.chat_id).where(BlockedUser.chat_id == client_id).exists().label("blocked"),
    ).where(Client.chat_id == client_id)).one_or_none()
    if client is None:
        raise AdminBookingRejected("Клиент удалён. Откройте список заново.")
    profile = {key: getattr(client, key) for key in ("chat_id", "name", "telegram_contact", "reminder_hours")}
    if expected_client is not None and profile != expected_client:
        raise AdminBookingRejected("Данные клиента изменились. Откройте карточку заново.")
    data = {"client": profile, "blocked": bool(client.blocked)}
    if include_settings:
        data["second_reminder_hours"] = client.second_reminder_hours
        data["generation"] = client.generation
    return data


def check_access(db, admin_id, client_id, expected_client=None):
    """Fresh minimal guard; never load schedule/history for an action check."""
    AdminBookingService.authorize(admin_id, client_id)
    with db.get_session() as session:
        return _access(session, client_id, expected_client)


def snapshot(db, admin_id, client_id, expected_client=None):
    AdminBookingService.authorize(admin_id, client_id)
    with db.get_session() as session:
        data = _access(session, client_id, expected_client, include_settings=True)
        rule = session.query(RecurringBooking).filter_by(chat_id=client_id).first()
        try:
            schedule = format_schedule(rule) if rule is not None else "Нет регулярной записи."
        except (ValueError, TypeError):
            schedule = "Регулярное правило требует проверки."
        pause = session.get(RecurringPause, client_id)
        pause_data = ({key: getattr(pause, key) for key in ("from_on", "resume_on", "phase")}
                      if pause is not None else None)
        archive = session.get(ClientArchive, client_id)
        archived = archive is not None and archive.archived == 1
        archive_version = archive.version if archive is not None else None
        from .operation_review import review_needed
        needs_review = review_needed(session, client_id)
    return {**data, "schedule": schedule, "pause": pause_data,
            "archived": archived, "archive_version": archive_version, "needs_review": needs_review}


async def load(db, admin_id, client_id, *, expected_client=None):
    data = check_access(db, admin_id, client_id, expected_client)
    try:
        events = await calendar.get_raw_user_appointments(client_id)
    except calendar.CalendarServiceError:
        events, unavailable = [], True
    else:
        unavailable = False
    data = snapshot(db, admin_id, client_id, data["client"])
    data.update(
        appointments=sorted([deepcopy(event) for event in events if _selectable(event, client_id)], key=lambda event: interval(event)[0]),
        calendar_unavailable=unavailable,
        malformed_events=any(not _well_formed_event(event) for event in events),
    )
    from . import meeting_history
    try:
        data["last_meeting"], _ = meeting_history.summary(db, client_id, now=dt.datetime.now(DEFAULT_TIMEZONE),
                                                       include_upcoming=False)
    except DatabaseOperationError:
        data["history_unavailable"] = True
    from .therapy_goals import GoalRejected, brief, therapist_allowed
    if therapist_allowed(admin_id):
        try:
            data["therapy"] = brief(db, admin_id, client_id)
        except GoalRejected:
            data["therapy_unavailable"] = True
    return data


def load_history(db, admin_id, client_id, *, expected_client=None):
    """Read current history only when opened, after a fresh profile check."""
    from .appointment_history import recent

    check_access(db, admin_id, client_id, expected_client)
    return recent(db, client_id, limit=10)


async def move_options(db, admin_id, client_id, expected_client, source, *, absence_service=None,
                       selected_date=None):
    """Read fresh availability for the date picker or one selected day only."""
    data = check_access(db, admin_id, client_id, expected_client)
    if data["blocked"] or not _selectable(source, client_id):
        raise AdminBookingRejected("Действие недоступно. Обновите карточку клиента.")
    today = dt.datetime.now(DEFAULT_TIMEZONE).date()
    first, last = today, today + dt.timedelta(days=MAX_MANUAL_BOOKING_DAYS_AHEAD - 1)
    if selected_date is not None:
        try:
            day = dt.date.fromisoformat(selected_date)
        except (TypeError, ValueError):
            raise AdminBookingRejected("Дата устарела. Выберите дату переноса заново.") from None
        if day.isoformat() != selected_date or not first <= day <= last:
            raise AdminBookingRejected("Дата устарела. Выберите дату переноса заново.")
        first = last = day
    found = await calendar.get_free_slots_for_date_range(
        first, last,
        include_recommendations=True,
        recommendation_excluded_event_id=source["id"],
        **({"absence_service": absence_service} if absence_service is not None else {}),
    )
    if check_access(db, admin_id, client_id, expected_client)["blocked"]:
        raise AdminBookingRejected("Клиент заблокирован. Доступен только просмотр карточки.")
    return {day: [deepcopy(slot) for slot in slots if suitable_slot(source, slot)] for day, slots in found.items()}


def short(value, limit=160):
    value = " ".join(str(value or "").split())
    return value[:limit - 1] + "…" if len(value) > limit else value


def event_label(event):
    first, last = interval(event)
    return f"{first:%d.%m.%Y} · {first:%H:%M}–{last:%H:%M}"


def render(data):
    client = data["client"]
    reminders = format_reminders(client["reminder_hours"], data.get("second_reminder_hours"))
    lines = [f"👤 {short(client['name'], 80)}", ""]
    next_meeting = data["appointments"][0] if data["appointments"] and not data["calendar_unavailable"] else None
    if data["calendar_unavailable"]:
        lines.append("📅 Календарь временно недоступен. Не удалось проверить ближайшую встречу.")
    elif next_meeting:
        lines.append(f"📅 Ближайшая: {event_label(next_meeting)} · {SCHEDULE_LABEL}")
        if len(data["appointments"]) > 1:
            lines.append(f"Всего будущих встреч: {len(data['appointments'])}.")
    elif not data.get("malformed_events"):
        lines.append("📅 Следующая встреча не назначена. Будущих встреч через бота нет.")
    if data.get("malformed_events"):
        lines.append("Некоторые события календаря не удалось проверить; действия для них недоступны.")
    last_meeting = data.get("last_meeting")
    if data.get("history_unavailable"):
        lines.append("🕘 Сводка истории временно недоступна.")
    elif last_meeting:
        attendance = " · отмечен пропуск" if last_meeting.status == "no_show" else ""
        lines.append(f"🕘 Последняя прошедшая по календарю: {last_meeting.start.astimezone(DEFAULT_TIMEZONE):%d.%m.%Y %H:%M} · {SCHEDULE_LABEL}{attendance}.")
    else:
        lines.append("🕘 Прошедших встреч в истории пока нет.")
    for kind, label, empty in (("goals", "🎯 Цели терапии", "Цели пока не добавлены."),
                               ("practices", "🌱 Между встречами", "Практик пока нет.")):
        brief = data.get("therapy", {}).get(kind)
        if brief is not None:
            lines.extend(["", f"{label} · {brief['count']}"])
            lines.extend(["• " + short(title, 80) for title in brief["titles"]] or [empty])
            if brief["count"] > len(brief["titles"]):
                lines.append(f"Ещё {brief['count'] - len(brief['titles'])} — в разделе ниже.")
    if data.get("therapy_unavailable"):
        lines.extend(["", "Не удалось загрузить цели и практики. Откройте карточку позже."])
    lines.extend(["", f"ID: {client['chat_id']}",
             f"Контакт: {short(client['telegram_contact']) or 'не указан'}", f"Напоминания: {reminders}",
             "Доступ: ⛔ заблокирован — запись и перенос недоступны" if data["blocked"] else "Доступ: разрешён",
             "Клиентская база: 📁 архив" if data.get("archived") else "Клиентская база: активные клиенты",
             "", "🔁 Регулярное расписание", data["schedule"]])
    pause = data["pause"]
    if pause:
        today = dt.datetime.now(DEFAULT_TIMEZONE).date().isoformat()
        phase = ("перерыв завершён" if pause["resume_on"] <= today else
                 "перерыв запланирован" if pause["from_on"] > today else "перерыв действует")
        if pause["phase"] != "active":
            phase = "проверка отмен на время перерыва"
        lines.append(f"Пауза: {pause['from_on']} — {pause['resume_on']} · {phase}")
    if data.get("needs_review"):
        lines.append("⚠️ Предыдущее изменение записи требует проверки. Используйте кнопку проверки ниже.")
    lines.extend(["", "Прошедшая дата не подтверждает посещение."])
    return "\n".join(lines)


def history_text(history):
    actions = {"booked": "Запись создана", "booking": "Запись создана", "cancelled": "Отмена", "cancel": "Отмена",
               "rescheduled": "Перенос", "reschedule": "Перенос", "moved": "Перенос"}
    lines = ["🕘 История действий", "", "Учёт ведётся с момента обновления бота; это не подтверждение посещений.", ""]
    for item in history:
        def label(value):
            try:
                value = dt.datetime.fromisoformat(value) if isinstance(value, str) else value
                if isinstance(value, (int, float)):
                    value = dt.datetime.fromtimestamp(value, dt.timezone.utc)
                if value.tzinfo is None:
                    value = value.replace(tzinfo=dt.timezone.utc)
                return value.astimezone(DEFAULT_TIMEZONE).strftime("%d.%m.%Y %H:%M")
            except (AttributeError, TypeError, ValueError, OverflowError):
                return "время не указано"
        change = " → ".join(label(item[key]) for key in ("old_start", "new_start") if item.get(key))
        lines.append(f"• {label(item.get('created_at'))} · {actions.get(item.get('action'), 'Изменение записи')}" + (f"\n  {change}" if change else ""))
    if not history:
        lines.append("После обновления действий пока нет.")
    return "\n".join(lines)
