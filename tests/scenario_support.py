"""Offline scenario harness: real services/SQLite, Calendar faked at HTTP only."""

import asyncio
import datetime as dt
import json
import re
import socket
import sqlite3
import threading
from contextlib import closing
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import unquote

import httpx
import pytest
import pytest_asyncio


def seed_completed_meeting(scenario, chat_id=101, *, event_id="past-session", days=-2):
    """Past meeting with both a journal entry and a matching offline Calendar event."""
    from appointment_bot import meeting_history

    event = scenario.calendar.add_slot(event_id, days=days)
    event["summary"] = "Клиент записан (Synthetic client)"
    event["extendedProperties"]["private"]["telegram_chat_id"] = str(chat_id)
    scenario.calendar.events[event_id] = event
    op = meeting_history.prepare(scenario.db, "seed-" + event_id, chat_id, "booked",
                                 after=event, actor="therapist", actor_id=999)
    meeting_history.finish(scenario.db, op)
    return event


class ScenarioCalendar:
    """Small stateful Calendar HTTP server with conditional event replacement.

    The production gateway, query filters, ownership checks and recovery protocol
    still run. Fault hooks represent another writer or a terminated process.
    """

    def __init__(self):
        from appointment_bot.config import DEFAULT_TIMEZONE, settings
        from appointment_bot.google_calendar_client import events_url

        self.timezone = DEFAULT_TIMEZONE
        self.today = dt.datetime.now(self.timezone).date()
        self.free_summary = settings.FREE_SLOT_SUMMARY
        self.collection_url = httpx.URL(events_url())
        self.events = {}
        self.writes = []
        self.requests = []
        self.before_write = None
        self.interrupt_after_write_id = None
        self._version = 0

    def _next_etag(self):
        self._version += 1
        return f'"scenario-{self._version}"'

    def add_slot(self, event_id, *, days=2, hour=12, minute=0):
        """Seed a synthetic one-hour free event relative to this test's date."""
        if event_id in self.events:
            raise AssertionError(f"Duplicate scenario event: {event_id}")
        start = self.timezone.localize(dt.datetime.combine(
            self.today + dt.timedelta(days=days), dt.time(hour, minute),
        ))
        event = {
            "id": event_id,
            "etag": self._next_etag(),
            "status": "confirmed",
            "summary": self.free_summary,
            "start": {"dateTime": start.isoformat(), "timeZone": str(self.timezone)},
            "end": {
                "dateTime": (start + dt.timedelta(hours=1)).isoformat(),
                "timeZone": str(self.timezone),
            },
            "extendedProperties": {"private": {}},
        }
        self.events[event_id] = event
        return deepcopy(event)

    def slot(self, event):
        """Build the same immutable selection data that the real picker returns."""
        if isinstance(event, str):
            event = self.events[event]
        start = self._timestamp(event["start"])
        return {
            "event_id": event["id"],
            "etag": event["etag"],
            "time_str": start.astimezone(self.timezone).strftime("%H:%M"),
            "start_obj": deepcopy(event["start"]),
            "end_obj": deepcopy(event["end"]),
        }

    def _timestamp(self, value):
        if "dateTime" in value:
            timestamp = dt.datetime.fromisoformat(value["dateTime"].replace("Z", "+00:00"))
            if timestamp.tzinfo is None:
                return self.timezone.localize(timestamp)
            return timestamp
        return self.timezone.localize(dt.datetime.combine(
            dt.date.fromisoformat(value["date"]), dt.time.min,
        ))

    def _list(self, params):
        supported = {
            "showDeleted", "timeMin", "timeMax", "privateExtendedProperty", "q",
            "orderBy", "singleEvents", "maxResults", "pageToken", "fields",
        }
        if set(params) - supported:
            raise AssertionError(f"Unsupported scenario query fields: {set(params) - supported}")
        events = list(self.events.values())
        if params.get("showDeleted", "false").lower() != "true":
            events = [event for event in events if event.get("status") != "cancelled"]
        if params.get("timeMin"):
            minimum = dt.datetime.fromisoformat(params["timeMin"].replace("Z", "+00:00"))
            events = [event for event in events if self._timestamp(event["end"]) > minimum]
        if params.get("timeMax"):
            maximum = dt.datetime.fromisoformat(params["timeMax"].replace("Z", "+00:00"))
            events = [event for event in events if self._timestamp(event["start"]) < maximum]
        for condition in params.get_list("privateExtendedProperty"):
            key, value = condition.split("=", 1)
            events = [
                event for event in events
                if event.get("extendedProperties", {}).get("private", {}).get(key) == value
            ]
        if params.get("q"):
            query = params["q"].casefold()
            events = [
                event for event in events
                if query in " ".join(str(event.get(key, "")) for key in (
                    "summary", "description", "location",
                )).casefold()
            ]
        if params.get("orderBy") == "startTime":
            events.sort(key=lambda event: (self._timestamp(event["start"]), event["id"]))
        elif params.get("orderBy"):
            raise AssertionError(f"Unsupported scenario ordering: {params['orderBy']}")

        offset = int(params.get("pageToken", "0"))
        page_size = int(params.get("maxResults", "2500"))
        payload = {"items": deepcopy(events[offset:offset + page_size])}
        if offset + page_size < len(events):
            payload["nextPageToken"] = str(offset + page_size)
        if params.get("fields"):
            # History requests only private extended properties, never other
            # nested event contents; support that exact projection as well.
            requested = params["fields"]
            private_only = "extendedProperties(private)" in requested
            requested = requested.replace("extendedProperties(private)", "extendedProperties")
            projection = re.fullmatch(r"(?:(nextPageToken),)?items\(([^()]+)\)", requested)
            if projection is None:
                raise AssertionError(f"Unsupported scenario fields: {params['fields']}")
            fields = set(projection.group(2).split(","))
            payload["items"] = [
                {key: value for key, value in event.items() if key in fields}
                for event in payload["items"]
            ]
            if private_only:
                for event in payload["items"]:
                    if "extendedProperties" in event:
                        event["extendedProperties"] = {"private": event["extendedProperties"].get("private", {})}
            if projection.group(1) is None:
                payload.pop("nextPageToken", None)
        return httpx.Response(200, json=payload)

    async def handle(self, request):
        """Serve only the configured synthetic Calendar collection."""
        if (request.url.scheme, request.url.host, request.url.port) != (
            self.collection_url.scheme, self.collection_url.host, self.collection_url.port,
        ):
            raise AssertionError(f"Unexpected scenario HTTP destination: {request.url.host}")
        path = request.url.path
        collection = self.collection_url.path
        if path == collection:
            event_id = None
        elif path.startswith(collection + "/") and "/" not in path[len(collection) + 1:]:
            event_id = unquote(path[len(collection) + 1:])
        else:
            raise AssertionError(f"Unexpected scenario HTTP route: {path}")
        if request.headers.get("Authorization") != "Bearer scenario-test-token":
            raise AssertionError("Scenario request did not use its synthetic token")
        self.requests.append((request.method, event_id, dict(request.url.params)))

        if request.method == "GET":
            if event_id is None:
                return self._list(request.url.params)
            if event_id not in self.events:
                return httpx.Response(404, json={"error": {"message": "Not found"}})
            return httpx.Response(200, json=deepcopy(self.events[event_id]))

        if request.method == "PUT" and event_id is not None:
            body = json.loads(request.content)
            if self.before_write is not None:
                await self.before_write(event_id, deepcopy(body))
            current = self.events.get(event_id)
            if current is None:
                return httpx.Response(404, json={"error": {"message": "Not found"}})
            if request.headers.get("If-Match") != current["etag"]:
                return httpx.Response(412, json={"error": {"message": "ETag mismatch"}})
            updated = {
                **deepcopy(body), "id": event_id,
                "etag": self._next_etag(), "status": body.get("status", "confirmed"),
            }
            self.events[event_id] = updated
            self.writes.append((event_id, deepcopy(body)))
            if self.interrupt_after_write_id == event_id:
                self.interrupt_after_write_id = None
                raise asyncio.CancelledError("Scenario process interrupted after Calendar write")
            return httpx.Response(200, json=deepcopy(updated))

        # These lifecycles only replace existing events. Do not emulate unrelated
        # mutations: an unexpected create/delete must fail, not escape the ledger.
        raise AssertionError(f"Unexpected scenario HTTP method: {request.method}")


def _block_network(monkeypatch):
    """Fail closed on real connections while preserving asyncio's socketpair."""
    original_connect = socket.socket.connect
    original_connect_ex = socket.socket.connect_ex
    original_socketpair = socket.socketpair
    state = threading.local()

    def denied(*args, **kwargs):
        raise AssertionError("Real network and credentials are forbidden in booking scenarios")

    def connect(sock, address):
        if getattr(state, "creating_socketpair", False):
            return original_connect(sock, address)
        return denied()

    def connect_ex(sock, address):
        if getattr(state, "creating_socketpair", False):
            return original_connect_ex(sock, address)
        return denied()

    def socketpair(*args, **kwargs):
        previous = getattr(state, "creating_socketpair", False)
        state.creating_socketpair = True
        try:
            return original_socketpair(*args, **kwargs)
        finally:
            state.creating_socketpair = previous

    monkeypatch.setattr(socket, "create_connection", denied)
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "socketpair", socketpair)
    return denied


@pytest.fixture(scope="session")
def migrated_scenario_template(tmp_path_factory):
    """Run real migrations once; share only a closed, empty SQLite template."""
    from appointment_bot.database import Database

    path = tmp_path_factory.mktemp("scenario-schema") / "empty.sqlite3"
    db = Database(f"sqlite:///{path.as_posix()}")
    try:
        db.migrate()
    finally:
        db.engine.dispose()
    return path


def _clone_sqlite_template(template, destination):
    """Copy a template's committed state, without sharing rows or connections."""
    # Exclusive creation also prevents accidentally overwriting the template or
    # another scenario. SQLite backup preserves the migrated schema and revision;
    # the shared source is opened read-only and no connection survives this call.
    destination.touch(exist_ok=False)
    with closing(sqlite3.connect(template.as_uri() + "?mode=ro", uri=True)) as source:
        with closing(sqlite3.connect(destination.as_uri() + "?mode=rw", uri=True)) as target:
            source.backup(target)
    return destination


def _clone_scenario_database(template, destination):
    """Give one test its own persisted database without copying live/WAL files."""
    from appointment_bot.database import Database

    _clone_sqlite_template(template, destination)
    return Database(f"sqlite:///{destination.as_posix()}")


@pytest_asyncio.fixture
async def booking_scenario(tmp_path, monkeypatch, migrated_scenario_template):
    """Each scenario gets independent persisted state and no network capability."""
    from appointment_bot import google_calendar_client as calendar_client
    from appointment_bot.database_models import Client
    from appointment_bot.rescheduling import RescheduleService
    from appointment_bot.scheduler_recurring import RecurringBookingScheduler
    from appointment_bot.services import BookingService

    denied = _block_network(monkeypatch)
    calendar = ScenarioCalendar()
    client = httpx.AsyncClient(transport=httpx.MockTransport(calendar.handle), trust_env=False)
    monkeypatch.setattr(calendar_client, "get_http_client", lambda: client)
    monkeypatch.setattr(calendar_client, "get_valid_token", AsyncMock(return_value="scenario-test-token"))
    monkeypatch.setattr(calendar_client, "initialize_credentials", denied)
    monkeypatch.setattr(calendar_client, "initialize_http_client", denied)
    monkeypatch.setattr(calendar_client.service_account.Credentials, "from_service_account_file", denied)

    db = _clone_scenario_database(migrated_scenario_template, tmp_path / "scenario.sqlite3")
    try:
        with db.get_session() as session:
            session.add_all([
                Client(chat_id=101, name="Scenario Client One", telegram_contact="@scenario_one", reminder_hours=3),
                Client(chat_id=202, name="Scenario Client Two", telegram_contact="@scenario_two", reminder_hours=3),
            ])
            session.commit()
        booking = BookingService()
        bot = SimpleNamespace(send_message=AsyncMock(), edit_message_text=AsyncMock(), delete_message=AsyncMock())
        yield SimpleNamespace(
            db=db,
            booking=booking,
            reschedule=RescheduleService(db),
            recurring=RecurringBookingScheduler(db, booking),
            bot=bot,
            context=SimpleNamespace(bot=bot),
            calendar=calendar,
        )
        # Also catch an unexpected mutation if application error handling swallowed
        # the transport assertion and recovered to a seemingly correct menu.
        assert {method for method, _, _ in calendar.requests} <= {"GET", "PUT"}
    finally:
        db.engine.dispose()
        await client.aclose()
