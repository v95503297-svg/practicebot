"""Manual display preferences only: appointment identity and scheduling never change."""

import datetime as dt
from functools import lru_cache
import re

import pytz

from .config import DEFAULT_TIMEZONE
from .database_models import Client, MeetingHistoryProfile
from .repositories import DatabaseOperationError


MOSCOW_TIMEZONE = "Europe/Moscow"
PRACTICE_ZONE = DEFAULT_TIMEZONE.zone
TIMEZONE_REPAIR_NOTICE = (
    "Сохранённый часовой пояс не распознан. "
    "Выберите его заново в «Мой профиль → Мои настройки → Часовой пояс»."
)
TIMEZONE_PRESETS = (
    ("Москва", MOSCOW_TIMEZONE),
    ("Калининград", "Europe/Kaliningrad"),
    ("Екатеринбург", "Asia/Yekaterinburg"),
    ("Новосибирск", "Asia/Novosibirsk"),
    ("Владивосток", "Asia/Vladivostok"),
    ("Тбилиси", "Asia/Tbilisi"),
    ("Берлин", "Europe/Berlin"),
    ("Бангкок", "Asia/Bangkok"),
    ("Самара", "Europe/Samara"),
    ("Красноярск", "Asia/Krasnoyarsk"),
    ("Иркутск", "Asia/Irkutsk"),
    ("Белград", "Europe/Belgrade"),
    ("Тель-Авив", "Asia/Jerusalem"),
    ("Ереван", "Asia/Yerevan"),
    ("Дубай", "Asia/Dubai"),
    ("Алматы", "Asia/Almaty"),
    ("Стамбул", "Europe/Istanbul"),
    ("Хошимин", "Asia/Ho_Chi_Minh"),
    ("Барселона", "Europe/Madrid"),
    ("Лиссабон", "Europe/Lisbon"),
)
# Keep preset identities independent of the presentation order and group layout.
TIMEZONE_PRESET_GROUPS = (
    ("Россия", (
        MOSCOW_TIMEZONE, "Europe/Kaliningrad", "Europe/Samara", "Asia/Yekaterinburg",
        "Asia/Novosibirsk", "Asia/Krasnoyarsk", "Asia/Irkutsk", "Asia/Vladivostok",
    )),
    ("Другие страны", (
        "Europe/Belgrade", "Europe/Berlin", "Asia/Jerusalem", "Asia/Tbilisi",
        "Asia/Yerevan", "Asia/Dubai", "Asia/Almaty", "Europe/Istanbul",
        "Asia/Ho_Chi_Minh", "Europe/Madrid", "Europe/Lisbon", "Asia/Bangkok",
    )),
)
_CITY_ALIASES = {
    label.casefold(): name for label, name in TIMEZONE_PRESETS
} | {
    "мск": MOSCOW_TIMEZONE, "moscow": MOSCOW_TIMEZONE,
    "санкт-петербург": MOSCOW_TIMEZONE, "петербург": MOSCOW_TIMEZONE,
    "санкт петербург": MOSCOW_TIMEZONE, "казань": MOSCOW_TIMEZONE,
    "спб": MOSCOW_TIMEZONE, "минск": "Europe/Minsk",
    "самара": "Europe/Samara", "саратов": "Europe/Saratov",
    "астрахань": "Europe/Astrakhan", "ульяновск": "Europe/Ulyanovsk",
    "волгоград": "Europe/Volgograd", "уфа": "Asia/Yekaterinburg",
    "пермь": "Asia/Yekaterinburg", "челябинск": "Asia/Yekaterinburg",
    "омск": "Asia/Omsk", "красноярск": "Asia/Krasnoyarsk",
    "иркутск": "Asia/Irkutsk", "якутск": "Asia/Yakutsk",
    "хабаровск": "Asia/Vladivostok", "магадан": "Asia/Magadan",
    "сахалин": "Asia/Sakhalin", "южно-сахалинск": "Asia/Sakhalin",
    "петропавловск-камчатский": "Asia/Kamchatka", "анадырь": "Asia/Anadyr",
    "ереван": "Asia/Yerevan", "дубай": "Asia/Dubai",
    "стамбул": "Europe/Istanbul", "лондон": "Europe/London",
    "париж": "Europe/Paris", "лиссабон": "Europe/Lisbon",
    "белград": "Europe/Belgrade", "алматы": "Asia/Almaty",
    "астана": "Asia/Almaty", "бали": "Asia/Makassar",
    "пхукет": "Asia/Bangkok", "нью-йорк": "America/New_York",
    "лос-анджелес": "America/Los_Angeles",
    "тель авив": "Asia/Jerusalem", "тель–авив": "Asia/Jerusalem",
    "тель‑авив": "Asia/Jerusalem", "tel aviv": "Asia/Jerusalem",
    "tel-aviv": "Asia/Jerusalem", "лимасол": "Asia/Nicosia", "лимассол": "Asia/Nicosia",
}
_ZONE_NAMES = {name.casefold(): name for name in pytz.all_timezones}
_PRESET_LABELS = {name: label for label, name in TIMEZONE_PRESETS}
_OFFSET_PATTERN = re.compile(r"(?:(?:utc|gmt)\s*)?([+\-−])\s*(\d{1,2})(?::(\d{2}))?", re.I)
_INVALID_TIMEZONE = (
    "Укажите город, часовой пояс вроде Europe/Berlin или смещение UTC+4. "
    "Допустимы смещения от UTC−12:00 до UTC+14:00 с шагом 15 минут."
)


def normalize_timezone(value: str) -> str:
    """Normalize explicit user input; never inspect locale, IP, or device settings."""
    if not isinstance(value, str) or not value.strip() or len(value) > 64:
        raise ValueError(_INVALID_TIMEZONE)
    cleaned = value.strip()
    folded = cleaned.casefold()
    if folded in _CITY_ALIASES:
        return _CITY_ALIASES[folded]
    if folded in _ZONE_NAMES:
        return _ZONE_NAMES[folded]
    match = _OFFSET_PATTERN.fullmatch(cleaned)
    if match is None:
        raise ValueError(_INVALID_TIMEZONE)
    sign, hours, minutes = match.groups()
    hours, minutes = int(hours), int(minutes or "0")
    if minutes >= 60 or minutes % 15:
        raise ValueError(_INVALID_TIMEZONE)
    total = (hours * 60 + minutes) * (1 if sign == "+" else -1)
    if not -12 * 60 <= total <= 14 * 60:
        raise ValueError(_INVALID_TIMEZONE)
    if total == 0:
        return "UTC"
    return f"UTC{'+' if total > 0 else '-'}{abs(total) // 60:02d}:{abs(total) % 60:02d}"


@lru_cache(maxsize=256)
def timezone_for(value: str | None = None) -> dt.tzinfo:
    name = normalize_timezone(value if value is not None else PRACTICE_ZONE)
    if name.startswith(("UTC+", "UTC-")):
        hours, minutes = map(int, name[4:].split(":"))
        offset = (hours * 60 + minutes) * (1 if name[3] == "+" else -1)
        return dt.timezone(dt.timedelta(minutes=offset), name)
    return pytz.timezone(name)


def timezone_label(value: str | None = None) -> str:
    """A stable, safe label without claiming a fixed offset for DST regions."""
    name = normalize_timezone(value if value is not None else PRACTICE_ZONE)
    return _PRESET_LABELS.get(name, name)


def parse_saved_timezone(value: str | None) -> str | None:
    """NULL means the practice timezone; invalid stored data means repair, never a guessed zone."""
    if value is None:
        return PRACTICE_ZONE
    try:
        return normalize_timezone(value)
    except ValueError:
        return None


def read_timezone(db, chat_id: int) -> str:
    """Read current preference; absent profiles use practice time, database faults do not."""
    with db.get_session() as session:
        row = session.query(Client.timezone_name).filter_by(chat_id=chat_id).one_or_none()
        zone = parse_saved_timezone(row[0] if row is not None else None)
        if zone is None:
            raise DatabaseOperationError(TIMEZONE_REPAIR_NOTICE)
        return zone


def read_context_timezone(context, chat_id: int) -> str:
    """Support existing handler injection paths, without masking persistence errors."""
    bot_data = getattr(context, "bot_data", None) or {}
    db = bot_data.get("db")
    if db is None:
        container = bot_data.get("di_container")
        if container is not None:
            db = container.db()
    return read_timezone(db, chat_id) if db is not None else PRACTICE_ZONE


def read_timezone_snapshot(db, chat_id: int) -> tuple[str | None, str] | None:
    """Bind repair/selection to the profile lifetime; an invalid zone is None."""
    with db.get_session() as session:
        row = session.query(Client.timezone_name, MeetingHistoryProfile.generation).join(
            MeetingHistoryProfile, Client.chat_id == MeetingHistoryProfile.chat_id,
        ).filter(Client.chat_id == chat_id).one_or_none()
        if row is None:
            return None
        return parse_saved_timezone(row[0]), row[1]


def set_timezone(db, chat_id: int, value: str, *, expected_profile: str | None = None) -> bool:
    """Update an existing profile atomically; old dialogs cannot modify a new profile."""
    name = normalize_timezone(value)
    with db.get_session() as session:
        connection = session.connection()
        if connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        client = session.get(Client, chat_id)
        if client is None:
            return False
        if expected_profile is not None:
            profile = session.get(MeetingHistoryProfile, chat_id)
            if profile is None or profile.generation != expected_profile:
                return False
        client.timezone_name = None if name == PRACTICE_ZONE else name
        from .goal_reminders import timezone_changed
        timezone_changed(session, chat_id, name)
        session.commit()
        return True


def _moments(date_str: str, time_str: str, timezone_name: str | None):
    # Callback dates/times stay in the server scheduling zone. Conversion is
    # presentation-only and uses the appointment date (including DST), never now.
    naive = dt.datetime.combine(dt.date.fromisoformat(date_str), dt.time.fromisoformat(time_str))
    if naive.tzinfo is not None:
        raise ValueError("Slot time must be an unzoned scheduling clock value.")
    original = DEFAULT_TIMEZONE.localize(naive)
    name = normalize_timezone(timezone_name if timezone_name is not None else PRACTICE_ZONE)
    return original, original.astimezone(timezone_for(name)), name


def _source_label() -> str:
    name = getattr(DEFAULT_TIMEZONE, "zone", str(DEFAULT_TIMEZONE))
    return "МСК" if name == MOSCOW_TIMEZONE else name


def format_slot_time(date_str: str, time_str: str, timezone_name: str | None = None) -> str:
    original, local, name = _moments(date_str, time_str, timezone_name)
    label = f"{original:%H:%M} {_source_label()}"
    if name == getattr(DEFAULT_TIMEZONE, "zone", None):
        return label
    local_label = f"{local:%H:%M}"
    if local.date() != original.date():
        local_date = local.strftime("%d.%m.%Y" if local.year != original.year else "%d.%m")
        local_label = f"{local_date} · {local_label}"
    return f"{label} · {local_label} {timezone_label(name)}"


def format_booking_moment(date_str: str, time_str: str, timezone_name: str | None = None) -> str:
    original, local, name = _moments(date_str, time_str, timezone_name)
    label = f"{original:%d.%m.%Y} · {original:%H:%M} {_source_label()}"
    if name == getattr(DEFAULT_TIMEZONE, "zone", None):
        return label
    return f"{label}\n{local:%d.%m.%Y} · {local:%H:%M} {timezone_label(name)}"
