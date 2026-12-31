"""Private, read-only client and therapist summaries with graceful partial failures."""

import logging
from datetime import datetime

from .. import statistics
from ..config import DEFAULT_TIMEZONE
from ..google_calendar_client import CalendarServiceError
from ..repositories import DatabaseOperationError
from . import common_utils
from .client_statistics_handlers import show_client_statistics
from .constants import UD_ADMIN_SECTION
from .states import State

logger = logging.getLogger(__name__)
CALENDAR_UNAVAILABLE = "⚠️ Данные календаря сейчас недоступны. Это не означает отсутствие записей."
ATTENDANCE_UNAVAILABLE = "⚠️ Не удалось проверить отметки пропусков. Статистика встреч сейчас недоступна."
DISCLAIMER = ("Прошедшие записи без отметки пропуска считаются проведёнными, но не подтверждают посещение. "
              "Отмены и удалённые события не подсчитываются.")


def _calendar_lines(data, *, therapist: bool) -> list[str]:
    lines = [
        "За последние 30 дней",
        f"Предположительно проведено: {data.past.count}",
        f"Отмечено пропусков: {data.no_shows.count}",
        "", "На ближайшие 30 дней",
        f"Предстоящих записей: {data.upcoming.count}",
    ]
    if therapist:
        lines.extend([
            f"Через бота: {data.upcoming.bot} · Alter: {data.upcoming.alter}",
            f"Суммарная длительность записей: {statistics.format_duration(data.upcoming.seconds)}",
            f"Из них в ближайшие 7 дней: {data.week.count} · {statistics.format_duration(data.week.seconds)}",
        ])
    else:
        nearest = data.next_start.strftime("%d.%m.%Y в %H:%M") if data.next_start else "нет в ближайшие 30 дней"
        lines.append(f"Ближайшая запись: {nearest}")
    if data.ongoing:
        lines.append(f"По времени идут сейчас: {data.ongoing}")
    if data.skipped:
        lines.extend(["", f"⚠️ Записей с неполными данными, не вошедших в подсчёт: {data.skipped}."])
    return lines


async def _append_calendar(lines, now, *, chat_id=None, db=None):
    try:
        data = await statistics.calendar_statistics(now, chat_id=chat_id, db=db)
        lines.extend(_calendar_lines(data, therapist=chat_id is None))
    except CalendarServiceError:
        logger.warning("Календарная часть статистики временно недоступна.")
        lines.append(CALENDAR_UNAVAILABLE)
    except DatabaseOperationError:
        logger.warning("Отметки пропусков для статистики временно недоступны.")
        lines.append(ATTENDANCE_UNAVAILABLE)


async def show_therapist_statistics(update, context):
    from . import admin_panel_handlers as panel

    if not await panel.authorize(update):
        return None
    common_utils.clear_user_conversation_data(context)
    context.user_data[UD_ADMIN_SECTION] = "schedule"
    now = datetime.now(DEFAULT_TIMEZONE)
    lines = [panel.STATISTICS, f"На {now:%d.%m.%Y %H:%M} · {DEFAULT_TIMEZONE.zone}", ""]
    if statistics.excluded_statistics_chat_ids():
        lines.extend(["Тестовые аккаунты исключены из всех показателей этой сводки.", ""])
    try:
        counts = statistics.therapist_snapshot(context.bot_data["db"])
        lines.extend([
            f"Профилей в статистике: {counts.profiles}",
            f"Заблокированных ID (включая ID без профиля): {counts.blocked_ids}",
            f"Регулярных правил незаблокированных клиентов: {counts.active_rules}",
        ])
    except DatabaseOperationError:
        logger.warning("Показатели базы для статистики временно недоступны.")
        lines.append("⚠️ Показатели клиентской базы сейчас недоступны.")
    lines.append("")
    await _append_calendar(lines, now, db=context.bot_data["db"])
    lines.extend(["", "В календарной сводке — записи через бота и Alter. Личные события не учитываются.",
                  "Периоды считаются от текущего времени; запись относится к периоду по времени начала.", DISCLAIMER])
    await update.effective_message.reply_text(
        "\n".join(lines), parse_mode=None, protect_content=True,
        reply_markup=panel.back_keyboard("schedule"),
    )
    return State.ADMIN_PANEL
