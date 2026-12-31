"""Scheduled delivery of appointment reminders."""

import datetime
import logging
from contextlib import nullcontext
from datetime import timezone

from telegram.error import Forbidden, TelegramError
from telegram.ext import ContextTypes

from . import google_calendar_services as gc_services
from .config import DEFAULT_TIMEZONE
from .database import Database
from .database_models import BlockedUser, Client, ClientSessionLink
from .reminder_settings import reminder_intervals
from .repositories import ClientRepository, SentReminderRepository, pending_operation_chat_ids
from .appointment_cards import appointment_reference
from .bot_keyboards import appointment_card_keyboard
from .booking_presentation import booking_timezone_label
from .session_links import SessionLinkRejected, validate_session_url


logger = logging.getLogger(__name__)


class ReminderScheduler:
    def __init__(self, db: Database, booking_service=None):
        self.db = db
        self.booking_service = booking_service

    def _current_delivery(self, chat_id: int, reminder_hours: int | float,
                          seconds_until_start: float) -> tuple[bool, str | None]:
        """Read current permission and optional private link in one recipient-only query."""
        session = self.db.get_session()
        try:
            settings = session.query(
                Client.reminder_hours, Client.second_reminder_hours, ClientSessionLink.url,
            ).outerjoin(ClientSessionLink, ClientSessionLink.chat_id == Client.chat_id).filter(
                Client.chat_id == chat_id,
                Client.chat_id > 0,
                ~Client.chat_id.in_(session.query(BlockedUser.chat_id)),
                ~Client.chat_id.in_(pending_operation_chat_ids()),
            ).one_or_none()
        finally:
            session.close()
        if settings is None:
            return False, None
        current_hours = next((hours for hours in sorted(reminder_intervals(*settings[:2]))
                              if 0 < seconds_until_start <= hours * 3600), None)
        if current_hours != reminder_hours:
            return False, None
        url = None
        if settings.url:
            try:
                url = validate_session_url(settings.url)[0]
            except SessionLinkRejected:
                # A malformed invitation must not hide an otherwise valid reminder.
                logger.warning("reminder_session_link_invalid chat_id=%s", chat_id)
        return True, url


    async def check_and_send_reminders(self, context: ContextTypes.DEFAULT_TYPE):
        """Проверяет и отправляет напоминания о предстоящих записях."""
        # Register before Calendar I/O, then discard all invalidation state when
        # this batch ends. The next scan reads a new, independently valid batch.
        watch = (self.booking_service.watch_appointment_changes() if self.booking_service
                 else nullcontext(set()))
        with watch as changed_clients:
            return await self._check_and_send_reminders(context, changed_clients)

    async def _check_and_send_reminders(self, context, changed_clients):
        logger.info("JobQueue: Запущена проверка напоминаний...")
        session = self.db.get_session()
        try:
            users = ClientRepository(session).get_users_with_reminders()
        finally:
            session.close()

        if not users:
            return

        intervals_by_user = {}
        for chat_id, reminder_hours in users:
            intervals_by_user.setdefault(chat_id, set()).add(reminder_hours)
        # Parse each appointment once, and give Calendar unique client IDs.
        intervals_by_user = {chat_id: sorted(hours) for chat_id, hours in intervals_by_user.items()}
        days_ahead = max(
            max(1, int(reminder_hours // 24) + 1)
            for _, reminder_hours in users
        )
        try:
            appointments_by_user = await gc_services.get_user_appointments_batch(
                tuple(intervals_by_user),
                days_ahead=days_ahead,
            )
        except gc_services.CalendarServiceError as e:
            logger.error("reminder_calendar_read_failed error_type=%s", type(e).__name__)
            return

        event_ids = {
            event_id
            for appointments in appointments_by_user.values()
            for event in appointments
            if isinstance(event, dict) and isinstance(event_id := event.get("id"), str) and event_id
        }
        session = self.db.get_session()
        try:
            sent_keys = SentReminderRepository(session).get_receipts(event_ids)
        finally:
            session.close()

        for chat_id, intervals in intervals_by_user.items():
            try:
                for event in appointments_by_user.get(chat_id, []):
                    lock = (self.booking_service._get_user_operation_lock(chat_id) if self.booking_service
                            else nullcontext())
                    # Only this client's check/send/ack is serialized with their
                    # cancellation; never hold a global lock over Calendar I/O.
                    async with lock:
                        if chat_id in changed_clients:
                            break
                        await self._send_reminder(context, chat_id, intervals, event, sent_keys)
            except Exception as e:
                # SDK/driver exceptions can contain private URLs or payloads.
                logger.error("reminder_processing_failed chat_id=%s error_type=%s", chat_id, type(e).__name__)

    async def _send_reminder(self, context, chat_id, intervals, event, sent_keys):
        if not isinstance(event, dict):
            return
        event_id = event.get("id")
        start = event.get("start")
        if (not isinstance(event_id, str) or not event_id or not isinstance(start, dict)
                or "date" in start or not isinstance(start.get("dateTime"), str)):
            return

        try:
            start_dt = datetime.datetime.fromisoformat(start["dateTime"])
            if start_dt.tzinfo is None:
                start_dt = DEFAULT_TIMEZONE.localize(start_dt)
            start_dt = start_dt.astimezone(DEFAULT_TIMEZONE)
            # Identity follows the actual instant, not ETag, title or UTC offset.
            occurrence_start = start_dt.astimezone(timezone.utc).isoformat(timespec="microseconds")
        except (ValueError, OverflowError):
            # Skip only this malformed event, not this client's later reminders.
            logger.warning("reminder_event_time_invalid chat_id=%s", chat_id)
            return
        for hours in intervals:
            key = (event_id, chat_id, hours)
            if key in sent_keys and sent_keys[key] is None:
                with self.db.get_session() as session:
                    SentReminderRepository(session).bind_legacy_receipt(event_id, chat_id, hours, occurrence_start)
                sent_keys[key] = occurrence_start
        now = datetime.datetime.now(DEFAULT_TIMEZONE)
        seconds_until_start = (start_dt - now).total_seconds()
        # Only the nearest due threshold is eligible. After an outage inside
        # the 15-minute window, do not catch up earlier ones.
        reminder_hours = next((hours for hours in intervals
                               if 0 < seconds_until_start <= hours * 3600), None)
        if reminder_hours is None:
            return
        reminder_key = (event_id, chat_id, reminder_hours)
        if sent_keys.get(reminder_key) == occurrence_start:
            return

        message = (
            "🔔 Напоминание: ваша сессия начнётся "
            f"{start_dt.strftime('%d.%m.%Y')} в {start_dt.strftime('%H:%M')}.\n"
            + booking_timezone_label()
        )
        try:
            is_current, session_url = self._current_delivery(chat_id, reminder_hours, seconds_until_start)
            if not is_current:
                return
            reference = appointment_reference(event, chat_id)
            kwargs = {}
            if reference or session_url:
                kwargs["reply_markup"] = appointment_card_keyboard(reference, reminder=True, session_url=session_url)
            if session_url:
                kwargs.update(protect_content=True, disable_web_page_preview=True, parse_mode=None)
            await context.bot.send_message(chat_id=chat_id, text=message, **kwargs)
        except Forbidden:
            # Пользователь заблокировал бота: не повторяем один и тот же
            # безуспешный запрос каждые пять минут.
            logger.warning(f"Пользователь {chat_id} запретил отправку сообщений.")
        except TelegramError as e:
            logger.error("reminder_delivery_failed chat_id=%s error_type=%s", chat_id, type(e).__name__)
            return
        else:
            logger.info(f"Напоминание о событии {event_id} отправлено пользователю {chat_id}.")

        session = self.db.get_session()
        try:
            recorded = SentReminderRepository(session).mark_sent(
                event_id, chat_id, reminder_hours, occurrence_start=occurrence_start,
            )
        finally:
            session.close()
        if recorded:
            sent_keys[reminder_key] = occurrence_start
