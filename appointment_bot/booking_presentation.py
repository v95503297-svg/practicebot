"""Понятные даты и часовой пояс для экранов записи."""

import datetime
from dataclasses import dataclass

from .config import DEFAULT_TIMEZONE, settings

_MONTHS = (
    "января", "февраля", "марта", "апреля", "мая", "июня",
    "июля", "августа", "сентября", "октября", "ноября", "декабря",
)
_WEEKDAYS = ("Пн", "Вт", "Ср", "Чт", "Пт", "Сб", "Вс")


def format_booking_date(
        date_str: str,
        *,
        today: datetime.date | None = None,
        relative: bool = True,
) -> str:
    date = datetime.date.fromisoformat(date_str)
    today = today or datetime.datetime.now(DEFAULT_TIMEZONE).date()
    label = f"{date.day} {_MONTHS[date.month - 1]}"
    if not relative or date.year != today.year:
        label += f" {date.year}"
    if relative and date == today:
        return f"Сегодня · {label}"
    if relative and date == today + datetime.timedelta(days=1):
        return f"Завтра · {label}"
    return f"{_WEEKDAYS[date.weekday()]}, {label}"


def date_button_label(date_str: str, today: datetime.date) -> str:
    """Короткая подпись для двух кнопок в строке. Полная дата остаётся в подтверждении."""
    try:
        day = datetime.date.fromisoformat(date_str)
    except ValueError:
        return date_str
    delta = (day - today).days
    prefix = "Сегодня" if delta == 0 else "Завтра" if delta == 1 else _WEEKDAYS[day.weekday()]
    return f"{prefix} · {day:%d.%m}"


def booking_timezone_label(client_timezone: str | None = None) -> str:
    if client_timezone and client_timezone != settings.DEFAULT_TIMEZONE_STR:
        from .client_timezones import timezone_label
        source = "Москве (МСК)" if settings.DEFAULT_TIMEZONE_STR == "Europe/Moscow" else settings.DEFAULT_TIMEZONE_STR
        source_label = "МСК" if settings.DEFAULT_TIMEZONE_STR == "Europe/Moscow" else settings.DEFAULT_TIMEZONE_STR
        return (f"Даты — по {source}. Время — {source_label} и {timezone_label(client_timezone)}. "
                "Если дни различаются, рядом с местным временем указана дата.")
    if settings.DEFAULT_TIMEZONE_STR == "Europe/Moscow":
        return "Время московское (МСК)."
    return f"Часовой пояс: {settings.DEFAULT_TIMEZONE_STR}."


def schedule_timezone_phrase() -> str:
    """One source-zone caption for picker days and anchored recurring rules."""
    return ("по Москве" if settings.DEFAULT_TIMEZONE_STR == "Europe/Moscow"
            else f"в поясе {settings.DEFAULT_TIMEZONE_STR}")


def recommended_times(slots: list[dict]) -> set[str]:
    # Pickers and confirmation handlers select the first slot for each clock time.
    first_slots = {}
    for slot in slots:
        if slot.get("time_str"):
            first_slots.setdefault(slot["time_str"], slot)
    return {time for time, slot in first_slots.items() if slot.get("recommended") is True}


def slot_choice_hint(slots: list[dict]) -> str:
    preferred = recommended_times(slots)
    if not preferred:
        return "Все показанные варианты доступны — выбирайте удобное вам время."
    explanation = (
        "⭐ Удобнее терапевту: рядом с другими сессиями. По возможности выбирайте это время."
    )
    if any(slot.get("time_str") and slot["time_str"] not in preferred for slot in slots):
        explanation += (
            "\n\nБез ⭐ — другое доступное время. Его тоже можно свободно выбрать."
        )
    return explanation


@dataclass(frozen=True)
class AppointmentPage:
    count: int
    index: int
    pages: int
    visible: list[dict[str, str]]


def appointment_page(appointments: list[dict[str, str]] | AppointmentPage | None, page: int = 0,
                     *, count: int = 0) -> AppointmentPage:
    """Одна сортировка и одна граница страницы для текста и всех кнопок."""
    if isinstance(appointments, AppointmentPage):
        return appointments
    # Старый экран без карточек передавал только количество записей.
    if appointments is not None:
        count = len(appointments)
    pages = max(1, (count + 4) // 5)
    index = min(max(0, page), pages - 1)
    ordered = sorted(appointments or [], key=lambda item: datetime.datetime.fromisoformat(item["start_iso"]))
    return AppointmentPage(count, index, pages, ordered[index * 5:(index + 1) * 5])


def format_appointments_page(appointments: list[dict[str, str]] | AppointmentPage, page: int = 0,
                             *, client_timezone: str | None = None) -> str:
    """Список в хронологическом порядке, по пять записей на экран."""
    view = appointment_page(appointments, page)
    if not view.count:
        return (
            "📅 Мои записи\n\n"
            "В ближайший 31 день записей пока нет.\n"
            "Выберите одну встречу или настройте регулярное расписание."
        )
    visible = view.visible
    lines = ["📅 Мои записи", f"На ближайший 31 день: {view.count}", ""]
    if any(appointment.get("card_ref") for appointment in visible):
        lines.append("Выберите встречу, чтобы посмотреть детали.")
    legacy = [appointment for appointment in visible if not appointment.get("card_ref")]
    if legacy:
        lines.append("Встречи без карточки:")
    for appointment in legacy:
        start = datetime.datetime.fromisoformat(appointment["start_iso"]).astimezone(DEFAULT_TIMEZONE)
        icon = "🔄" if appointment.get("booking_origin") == "recurring" else "📅"
        from .client_timezones import format_slot_time
        time_label = (format_slot_time(start.date().isoformat(), start.strftime("%H:%M"), client_timezone)
                      if client_timezone else start.strftime("%H:%M"))
        lines.append(f"{icon} {format_booking_date(start.date().isoformat(), relative=False)} · {time_label}")
    if legacy:
        lines.append("Для них доступны кнопки отмены и переноса ниже.")
    if any(appointment.get("booking_origin") == "recurring" for appointment in visible):
        lines.append("🔄 — встреча из регулярного расписания.")
    lines.append("")
    lines.append(booking_timezone_label(client_timezone))
    if view.pages > 1:
        lines.append(f"Страница {view.index + 1} из {view.pages}")
    return "\n".join(lines)
