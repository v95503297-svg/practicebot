import asyncio
import logging
import datetime
from typing import List, Dict, Any, Tuple, Iterable

from .config import settings, DEFAULT_TIMEZONE, BOOKING_LEAD_TIME_HOURS
from .slot_preferences import recommend_nearby_slots
from .appointment_cards import appointment_reference
from .calendar_event_types import appointment_source, event_interval
from .google_calendar_client import (
    GOOGLE_CALENDAR_SCOPES,
    MAX_HTTP_ATTEMPTS,
    CalendarConflictError,
    CalendarServiceError,
    CalendarUnavailableError,
    CalendarWriteUncertainError,
    close_http_client,
    initialize_credentials,
    initialize_http_client,
)
from .google_calendar_gateway import (
    check_calendar_access,
    create_event,
    delete_event,
    get_event,
    list_events as _list_events,
    update_event,
)

__all__ = [
    "GOOGLE_CALENDAR_SCOPES",
    "MAX_HTTP_ATTEMPTS",
    "CalendarConflictError",
    "CalendarServiceError",
    "CalendarUnavailableError",
    "CalendarWriteUncertainError",
    "check_calendar_access",
    "close_http_client",
    "create_event",
    "delete_event",
    "get_all_user_appointments",
    "get_day_appointments",
    "get_event",
    "get_free_slots",
    "get_free_slots_for_date_range",
    "free_slots_from_events",
    "get_booking_calendar_events",
    "get_past_user_appointments",
    "get_raw_user_appointments",
    "get_user_appointments",
    "get_user_appointments_batch",
    "initialize_credentials",
    "initialize_http_client",
    "update_event",
]

logger_gcs = logging.getLogger(__name__)
AVAILABILITY_TIMEOUT_SECONDS = 20
AVAILABILITY_MAX_PAGES = 20
APPOINTMENT_READ_TIMEOUT_SECONDS = 20
APPOINTMENT_READ_MAX_PAGES = 20


async def _read_appointment_events(params, *, operation):
    """Bound the complete read, including token refresh and every page/retry.

    Only reads are cancelled here, never a mutation or its recovery protocol.
    A partial listing must not become permission to send, book or delete.
    """
    try:
        return await asyncio.wait_for(
            _list_events(params, operation=operation, max_pages=APPOINTMENT_READ_MAX_PAGES),
            timeout=APPOINTMENT_READ_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        raise CalendarServiceError("Не удалось полностью загрузить записи. Попробуйте позже.") from None


async def get_user_appointments(user_chat_id: int) -> Tuple[List[Dict[str, str]], Dict[str, str]]:
    """Возвращает отформатированный список записей пользователя для клавиатуры."""
    event_map = {}
    appointments_data = []

    raw_events = await get_raw_user_appointments(user_chat_id)

    for event in raw_events:
        start_time_str = event.get("start", {}).get("dateTime")
        event_id = event.get("id")
        if not start_time_str or not event_id:
            logger_gcs.warning("Пропущено событие без ID или времени начала.")
            continue

        try:
            dt = datetime.datetime.fromisoformat(start_time_str).astimezone(DEFAULT_TIMEZONE)
        except (TypeError, ValueError):
            logger_gcs.warning(f"Пропущено событие {event_id} с некорректной датой.")
            continue

        summary = event.get("summary", "")
        option_text = f"{dt.strftime('%d-%m-%Y')} в {dt.strftime('%H:%M')}"
        appointments_data.append({
            "text": option_text,
            "callback_data": f"select_cancel:{event_id}",
            "start_iso": dt.isoformat(),
            "etag": event.get("etag", ""),
            "booking_origin": event.get("extendedProperties", {}).get("private", {}).get("booking_origin", ""),
        })
        if reference := appointment_reference(event, user_chat_id):
            appointments_data[-1]["card_ref"] = reference
        event_map[event_id] = f"{option_text} ({summary})"

    return appointments_data, event_map


async def get_free_slots(date_str: str, *, include_recommendations: bool = True,
                         recommendation_excluded_event_id: str | None = None,
                         absence_service=None) -> List[Dict[str, Any]]:
    """Возвращает список свободных слотов на указанную дату."""
    try:
        date_obj = datetime.datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        logger_gcs.warning(f"Неверный формат даты в get_free_slots: {date_str}")
        return []

    options = ({"recommendation_excluded_event_id": recommendation_excluded_event_id}
               if recommendation_excluded_event_id else {})
    if absence_service is not None:
        options["absence_service"] = absence_service
    slots_by_date = await get_free_slots_for_date_range(
        date_obj, date_obj, include_recommendations=include_recommendations, **options,
    )
    return slots_by_date.get(date_str, [])


async def get_free_slots_for_date_range(
        start_date: datetime.date,
        end_date: datetime.date,
        *,
        include_recommendations: bool = False,
        recommendation_excluded_event_id: str | None = None,
        minimum_lead_time_hours: float = BOOKING_LEAD_TIME_HOURS,
        absence_service=None,
) -> Dict[str, List[Dict[str, Any]]]:
    """Одним запросом получает свободные слоты для включительного диапазона дат."""
    if end_date < start_date:
        raise ValueError("Конечная дата диапазона не может быть раньше начальной.")
    if (not isinstance(minimum_lead_time_hours, (int, float))
            or not 0 <= minimum_lead_time_hours <= BOOKING_LEAD_TIME_HOURS):
        raise ValueError("Некорректный минимальный срок записи.")

    start_of_range = DEFAULT_TIMEZONE.localize(datetime.datetime.combine(start_date, datetime.time.min))
    end_of_range = DEFAULT_TIMEZONE.localize(
        datetime.datetime.combine(end_date + datetime.timedelta(days=1), datetime.time.min)
    )

    params = {
        "timeMin": start_of_range.isoformat(),
        "timeMax": end_of_range.isoformat(),
        "singleEvents": True,
        "orderBy": "startTime",
        "fields": "nextPageToken,items(id,etag,summary,status,start,end,colorId,extendedProperties)",
    }
    # The time picker needs both free slots and neighboring appointments. Read
    # them in the same paginated request, without descriptions or contact data.
    # Date searches/background batch scans retain the narrower free-slot query.
    if not include_recommendations:
        params["q"] = settings.FREE_SLOT_SUMMARY

    try:
        items = await asyncio.wait_for(
            _list_events(
                params,
                operation="получение свободных слотов за диапазон дат",
                max_pages=AVAILABILITY_MAX_PAGES,
            ),
            timeout=AVAILABILITY_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        raise CalendarServiceError("Не удалось полностью загрузить свободные слоты. Попробуйте позже.") from None
    slots = free_slots_from_events(
        items, start_date, end_date, include_recommendations=include_recommendations,
        recommendation_excluded_event_id=recommendation_excluded_event_id,
        minimum_lead_time_hours=minimum_lead_time_hours,
    )
    return absence_service.filter_slots(slots) if absence_service is not None else slots


def free_slots_from_events(
        items: List[Dict[str, Any]],
        start_date: datetime.date,
        end_date: datetime.date,
        *,
        include_recommendations: bool = False,
        recommendation_excluded_event_id: str | None = None,
        minimum_lead_time_hours: float = BOOKING_LEAD_TIME_HOURS,
        now: datetime.datetime | None = None,
) -> Dict[str, List[Dict[str, Any]]]:
    """Parse a fresh bounded snapshot; this helper performs no I/O or caching."""
    if (end_date < start_date
            or not isinstance(minimum_lead_time_hours, (int, float))
            or not 0 <= minimum_lead_time_hours <= BOOKING_LEAD_TIME_HOURS):
        raise ValueError("Некорректный диапазон или минимальный срок записи.")
    now = now if now is not None else datetime.datetime.now(DEFAULT_TIMEZONE)
    minimum = now + datetime.timedelta(hours=minimum_lead_time_hours)
    slots, slot_days = [], []
    for event in items:
        if not isinstance(event, dict) or event.get("status") == "cancelled":
            continue
        if (not isinstance(event.get("summary"), str)
                or event["summary"].strip() != settings.FREE_SLOT_SUMMARY.strip()):
            continue
        properties = event.get("extendedProperties", {})
        if not isinstance(properties, dict) or not isinstance(properties.get("private", {}), dict):
            continue
        # A renamed owned appointment is not permission to overwrite its owner.
        if properties.get("private", {}).get("telegram_chat_id"):
            continue
        if not all(isinstance(event.get(key), str) and event[key] for key in ("id", "etag")):
            continue
        times = event_interval(event.get("start"), event.get("end"))
        if times is None:
            continue
        start, _ = times
        if start > now and start >= minimum and start_date <= start.date() <= end_date:
            slot_days.append(start.date().isoformat())
            slots.append({
                "time_str": start.strftime('%H:%M'), "event_id": event["id"], "etag": event["etag"],
                "start_obj": event["start"], "end_obj": event["end"],
                **({"color_id": event["colorId"]} if event.get("colorId") else {}),
            })
    if include_recommendations:
        neighbors = [
            event for event in items if isinstance(event, dict)
            and (not recommendation_excluded_event_id or event.get("id") != recommendation_excluded_event_id)
        ]
        # The ranker already groups by local day: do not rescan the month once per day.
        slots = recommend_nearby_slots(slots, neighbors)
    slots_by_date: Dict[str, List[Dict[str, Any]]] = {}
    # Recommendations annotate slots in their original order; retain validated
    # local dates without parsing timestamps again or leaking internal fields.
    for day, slot in zip(slot_days, slots, strict=True):
        slots_by_date.setdefault(day, []).append(slot)
    return slots_by_date


async def get_booking_calendar_events(start_date: datetime.date, end_date: datetime.date):
    """Bounded read for admin booking safety, including free/busy/all-day events."""
    if end_date < start_date or (end_date - start_date).days > 33:
        raise ValueError("Некорректный диапазон календаря для записи.")
    first = DEFAULT_TIMEZONE.localize(datetime.datetime.combine(start_date, datetime.time.min))
    last = DEFAULT_TIMEZONE.localize(datetime.datetime.combine(end_date + datetime.timedelta(days=1), datetime.time.min))
    try:
        return await asyncio.wait_for(
            _list_events({
                "timeMin": first.isoformat(), "timeMax": last.isoformat(),
                "singleEvents": True, "orderBy": "startTime",
                "fields": "nextPageToken,items(id,etag,summary,status,start,end,colorId,extendedProperties,transparency)",
            }, operation="проверка занятости календаря для записи администратором",
                max_pages=AVAILABILITY_MAX_PAGES),
            timeout=AVAILABILITY_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        raise CalendarServiceError("Не удалось полностью проверить занятость календаря. Попробуйте позже.") from None


async def get_raw_user_appointments(user_chat_id: int, days_ahead: int = 31) -> List[Dict[str, Any]]:
    """Возвращает список 'сырых' будущих событий календаря для пользователя."""
    now = datetime.datetime.now(DEFAULT_TIMEZONE)
    time_max = now + datetime.timedelta(days=days_ahead)

    params = {
        "timeMin": now.isoformat(),
        "timeMax": time_max.isoformat(),
        "singleEvents": True,
        "orderBy": "startTime",
        "privateExtendedProperty": f"telegram_chat_id={user_chat_id}",
        "fields": "nextPageToken,items(id,etag,summary,start,end,extendedProperties)",
    }

    try:
        events = await asyncio.wait_for(
            _list_events(
                params,
                operation="получение записей пользователя",
                max_pages=AVAILABILITY_MAX_PAGES,
            ),
            timeout=AVAILABILITY_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        raise CalendarServiceError("Не удалось полностью загрузить записи пользователя. Попробуйте позже.") from None
    return [
        item for item in events
        if item.get("summary", "").startswith("Клиент записан")
    ]


async def get_user_appointments_batch(
        user_chat_ids: Iterable[int],
        days_ahead: int = 31,
) -> Dict[int, List[Dict[str, Any]]]:
    """Одним запросом получает будущие записи и группирует их по пользователям."""
    chat_ids = {int(chat_id) for chat_id in user_chat_ids}
    appointments_by_user: Dict[int, List[Dict[str, Any]]] = {
        chat_id: [] for chat_id in chat_ids
    }
    if not chat_ids:
        return appointments_by_user

    now = datetime.datetime.now(DEFAULT_TIMEZONE)
    params = {
        "timeMin": now.isoformat(),
        "timeMax": (now + datetime.timedelta(days=days_ahead)).isoformat(),
        "singleEvents": True,
        "orderBy": "startTime",
        "q": "Клиент записан",
        "fields": "nextPageToken,items(id,etag,summary,start,end,extendedProperties)",
    }
    if len(chat_ids) == 1:
        # A batch may contain just one reminder/waitlist/recurring client.
        # Filter at Calendar as well as locally, instead of downloading every
        # client's appointments. Multiple clients still share the broad query.
        params["privateExtendedProperty"] = f"telegram_chat_id={next(iter(chat_ids))}"

    events = await _read_appointment_events(
        params,
        operation="пакетное получение записей пользователей",
    )

    for event in events:
        if not event.get("summary", "").startswith("Клиент записан"):
            continue
        raw_chat_id = (
            event.get("extendedProperties", {})
            .get("private", {})
            .get("telegram_chat_id")
        )
        try:
            chat_id = int(raw_chat_id)
        except (TypeError, ValueError):
            continue
        if chat_id in appointments_by_user:
            appointments_by_user[chat_id].append(event)

    return appointments_by_user


async def get_all_user_appointments(user_chat_id: int) -> List[Dict[str, Any]]:
    """Возвращает все созданные ботом события пользователя с учетом пагинации."""
    params: Dict[str, Any] = {
        "singleEvents": True,
        "orderBy": "startTime",
        "privateExtendedProperty": f"telegram_chat_id={user_chat_id}",
        "fields": "nextPageToken,items(id,etag,summary,start,end,extendedProperties)",
    }

    events = await _read_appointment_events(
        params,
        operation="получение всех записей пользователя",
    )

    return [
        item for item in events
        if item.get("summary", "").startswith("Клиент записан")
    ]


async def get_day_appointments(date_obj: datetime.date) -> List[str]:
    """Расписание терапевта: встречи бота и Alter, только для просмотра."""
    start_of_day = DEFAULT_TIMEZONE.localize(datetime.datetime.combine(date_obj, datetime.time.min))
    end_of_day = DEFAULT_TIMEZONE.localize(datetime.datetime.combine(
        date_obj + datetime.timedelta(days=1), datetime.time.min,
    ))

    params = {
        "timeMin": start_of_day.isoformat(),
        "timeMax": end_of_day.isoformat(),
        "singleEvents": True,
        "orderBy": "startTime",
        "fields": "nextPageToken,items(id,summary,start,end,status)",
    }

    appointments = []
    events = await _read_appointment_events(
        params,
        operation="получение записей за день",
    )
    for event in events:
        source = appointment_source(event.get("summary"))
        if source is None or event.get("status") == "cancelled":
            continue
        interval = event_interval(event.get("start"), event.get("end"))
        if interval is None:
            continue
        start, end = interval
        if end <= start_of_day or start >= end_of_day:
            continue
        summary = " ".join(event["summary"].split())
        if source == "alter":
            # Имя стоит перед скобками с username; сохраняем весь заголовок.
            client_name = f"[Alter] {summary.split(':', 1)[1].strip()}"
        else:
            _, opening, rest = summary.partition("(")
            name, closing, _ = rest.partition(")")
            client_name = name if opening and closing else summary
        appointments.append((start, f"{start:%H:%M} — {client_name}"))

    return [label for _, label in sorted(appointments, key=lambda item: item[0])]


async def get_past_user_appointments(user_chat_id: int, days_past: int = 365) -> List[Dict[str, Any]]:
    """Возвращает список 'сырых' прошедших событий календаря для пользователя."""
    now = datetime.datetime.now(DEFAULT_TIMEZONE)
    time_min = now - datetime.timedelta(days=days_past)

    params = {
        "timeMin": time_min.isoformat(),
        "timeMax": now.isoformat(),
        "singleEvents": True,
        "orderBy": "startTime",
        "privateExtendedProperty": f"telegram_chat_id={user_chat_id}",
        "fields": "nextPageToken,items(id,etag,summary,start,end,extendedProperties)",
    }

    events = await _read_appointment_events(
        params,
        operation="получение прошлых записей пользователя",
    )
    return [
        item for item in events
        if item.get("summary", "").startswith("Клиент записан")
    ]
