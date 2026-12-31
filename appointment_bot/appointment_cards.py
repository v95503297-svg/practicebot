"""Read-only appointment references, presentation and privacy-minimal export."""

import datetime as dt
import hashlib
import json

from .booking_presentation import booking_timezone_label, format_booking_date
from .calendar_event_types import event_interval
from .client_timezones import timezone_for, timezone_label
from .config import DEFAULT_TIMEZONE


def appointment_reference(event, chat_id):
    """A short locator, not authorization; normalize offsets and bind the interval."""
    times = event_interval(event.get("start"), event.get("end"))
    if not isinstance(event.get("id"), str) or not event["id"] or not times:
        return None
    parts = [str(chat_id), event["id"], *(value.astimezone(dt.timezone.utc).isoformat() for value in times)]
    return hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).hexdigest()[:24]


def _interval_label(start, end):
    """Disambiguate wall-clock ranges across a change of UTC offset."""
    offset_changes = start.utcoffset() != end.utcoffset()

    def clock_label(value):
        label = value.strftime("%H:%M")
        if offset_changes:
            offset = value.strftime("%z")
            label += f" (UTC{offset[:3]}:{offset[3:5]})"
        return label

    end_label = clock_label(end)
    if end.date() != start.date():
        end_label += f" ({format_booking_date(end.date().isoformat(), relative=False)})"
    label = f"🕒 {clock_label(start)} — {end_label}"
    if offset_changes:
        label += "\nВо время встречи часы переводятся. Длительность встречи не меняется."
    return label


def format_appointment_card(event, client_timezone=None):
    start, end = event_interval(event.get("start"), event.get("end"))
    lines = ["📅 Ваша встреча", "", format_booking_date(start.date().isoformat(), relative=False),
             _interval_label(start, end), booking_timezone_label()]
    if client_timezone and client_timezone != DEFAULT_TIMEZONE.zone:
        zone = timezone_for(client_timezone)
        local_start, local_end = start.astimezone(zone), end.astimezone(zone)
        lines += ["", f"Часовой пояс: {timezone_label(client_timezone)}",
                  format_booking_date(local_start.date().isoformat(), relative=False),
                  _interval_label(local_start, local_end)]
    if event.get("extendedProperties", {}).get("private", {}).get("booking_origin") == "recurring":
        lines += ["", "🔄 Создана по регулярному расписанию.",
                  "Перенос или отмена затронет только эту встречу."]
    return "\n".join(lines)


def appointment_ics(event, chat_id):
    """One static UTC event: never copy names, descriptions, links or metadata."""
    reference = appointment_reference(event, chat_id)
    if reference is None:
        raise ValueError("Invalid timed appointment")
    start, end = event_interval(event.get("start"), event.get("end"))
    stamp = lambda value: value.astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    # Every generated content line is <75 UTF-8 octets; there is no user text to
    # escape/fold and no Google event ID, calendar ID or account in the UID.
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//Appointment Bot//Appointment//RU",
             "CALSCALE:GREGORIAN", "BEGIN:VEVENT", f"UID:{reference}@appointment-bot.invalid",
             f"DTSTAMP:{stamp(dt.datetime.now(dt.timezone.utc))}",
             f"DTSTART:{stamp(start)}", f"DTEND:{stamp(end)}", "SUMMARY:Встреча", "CLASS:PRIVATE",
             "END:VEVENT", "END:VCALENDAR"]
    return ("\r\n".join(lines) + "\r\n").encode("utf-8")
