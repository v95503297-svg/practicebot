import datetime
from bisect import bisect_left
from telegram import ReplyKeyboardMarkup, KeyboardButton, InlineKeyboardMarkup, InlineKeyboardButton
from typing import List, Dict, Optional

from . import texts
from .booking_presentation import appointment_page, date_button_label, recommended_times
from .config import DEFAULT_TIMEZONE, settings
from .recurrence import FREQUENCIES
from .reminder_settings import FIFTEEN_MINUTES_HOURS, SESSION_HOUR_PRESETS, format_reminder
from .client_timezones import format_slot_time

DATE_PAGE_SIZE = 8


def main_menu_keyboard(chat_id: int | None = None) -> ReplyKeyboardMarkup:
    """Возвращает клавиатуру главного меню."""
    keyboard = [
        [
            KeyboardButton(texts.BOOK_SESSION_TEXT),
            KeyboardButton(texts.VIEW_SESSIONS_TEXT),
        ],
        [KeyboardButton(texts.THERAPY_MENU_TEXT), KeyboardButton(texts.PROFILE_MENU_TEXT)],
        # Give the descriptive section title the full keyboard width.
        [KeyboardButton(texts.CONTACT_MENU_TEXT)],
    ]
    # Личные chat_id совпадают с ID пользователя; в группах кнопка не появляется.
    if chat_id in settings.ADMIN_IDS:
        keyboard.append([KeyboardButton(texts.ADMIN_MENU_TEXT)])
    return ReplyKeyboardMarkup(
        keyboard,
        resize_keyboard=True,
        one_time_keyboard=False,
        is_persistent=True,
        input_field_placeholder="Выберите действие",
    )


def profile_menu_keyboard() -> ReplyKeyboardMarkup:
    """Two entry points in the profile; viewing never requires registration."""
    return ReplyKeyboardMarkup([
        [KeyboardButton(texts.PROFILE_SETTINGS_TEXT)],
        [KeyboardButton(texts.STATISTICS_TEXT)],
        [KeyboardButton(texts.BACK_BUTTON_TEXT)],
    ], resize_keyboard=True, one_time_keyboard=False)


def info_menu_keyboard() -> ReplyKeyboardMarkup:
    """Settings with one entry to personal data editing and deletion."""
    keyboard = [
        [KeyboardButton(texts.SET_REMINDER_TEXT), KeyboardButton(texts.CLIENT_TIMEZONE_TEXT)],
        [KeyboardButton(texts.PROFILE_SUBSCRIPTION_TEXT)],
        [KeyboardButton(texts.SESSION_LINK_TEXT), KeyboardButton(texts.MY_DATA_TEXT)],
        [KeyboardButton(texts.BACK_BUTTON_TEXT)]
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True, one_time_keyboard=True)


def back_keyboard() -> ReplyKeyboardMarkup:
    """Возвращает клавиатуру с единственной кнопкой 'Назад'."""
    keyboard = [[KeyboardButton(texts.BACK_BUTTON_TEXT)]]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True, one_time_keyboard=True)


def contact_input_keyboard(*, editing: bool) -> ReplyKeyboardMarkup:
    """Label removal explicitly when editing a saved profile."""
    keyboard = [
        [KeyboardButton(texts.CLEAR_CONTACT_TEXT if editing else texts.SKIP_USERNAME_TEXT)],
        [KeyboardButton(texts.BACK_BUTTON_TEXT)]
    ]
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True, one_time_keyboard=True)


def subscription_management_keyboard(has_subscription: bool) -> ReplyKeyboardMarkup:
    """Возвращает клавиатуру для управления подпиской."""
    keyboard = [
        [KeyboardButton(texts.EDIT_SUBSCRIPTION_TEXT if has_subscription else texts.CREATE_SUBSCRIPTION_TEXT)],
    ]
    if has_subscription:
        keyboard.append([KeyboardButton(texts.PAUSE_SUBSCRIPTION_TEXT)])
        keyboard.append([KeyboardButton(texts.DELETE_SUBSCRIPTION_TEXT)])

    keyboard.append([KeyboardButton(texts.BACK_BUTTON_TEXT)])
    return ReplyKeyboardMarkup(keyboard, resize_keyboard=True, one_time_keyboard=True)


def booking_menu_keyboard() -> ReplyKeyboardMarkup:
    return ReplyKeyboardMarkup([
        [KeyboardButton(texts.SINGLE_BOOKING_TEXT)],
        [KeyboardButton(texts.MANAGE_SUBSCRIPTION_TEXT)],
        [KeyboardButton(texts.BACK_BUTTON_TEXT)],
    ], resize_keyboard=True, one_time_keyboard=False)


def my_appointments_keyboard(count: int, action_token: str, page: int = 0, *, appointments=None,
                             client_timezone: str | None = None) -> InlineKeyboardMarkup:
    view = appointment_page(appointments, page, count=count)
    count, page, total_pages, page_appointments = view.count, view.index, view.pages, view.visible
    keyboard = []
    if not count:
        keyboard.append([InlineKeyboardButton(texts.SINGLE_BOOKING_TEXT, callback_data="next_booking:book")])
        keyboard.append([InlineKeyboardButton(texts.MANAGE_SUBSCRIPTION_TEXT, callback_data="next_booking:regular")])
    if page_appointments:
        today = datetime.datetime.now(DEFAULT_TIMEZONE).date()
        for item in page_appointments:
            if item.get("card_ref"):
                icon = "🔄" if item.get("booking_origin") == "recurring" else "📅"
                label = item["text"]
                if client_timezone:
                    start = datetime.datetime.fromisoformat(item["start_iso"]).astimezone(DEFAULT_TIMEZONE)
                    label = (date_button_label(start.date().isoformat(), today) + " · " + format_slot_time(
                        start.date().isoformat(), start.strftime("%H:%M"), client_timezone,
                    ))
                keyboard.append([InlineKeyboardButton(
                    f"{icon} {label}", callback_data=f"appointment:open:{item['card_ref']}",
                )])
    navigation = []
    if page > 0:
        navigation.append(InlineKeyboardButton(
            "⬅️ Раньше", callback_data=f"my_appointments:page_{page - 1}:{action_token}",
        ))
    if page < total_pages - 1:
        navigation.append(InlineKeyboardButton(
            "Позже ➡️", callback_data=f"my_appointments:page_{page + 1}:{action_token}",
        ))
    if navigation:
        keyboard.append(navigation)
    # Older/malformed Calendar records can lack the interval needed for a card.
    # Keep their existing safe selection flows available without duplicating
    # actions on the ordinary list, where each meeting opens its own card.
    if count and (not page_appointments or any(not item.get("card_ref") for item in page_appointments)):
        keyboard.append([InlineKeyboardButton(
            "❌ Отменить запись", callback_data=f"my_appointments:cancel:{action_token}",
        )])
        keyboard.append([InlineKeyboardButton(
            "↪️ Перенести запись", callback_data=f"my_appointments:reschedule:{action_token}",
        )])
    if count > 1:
        keyboard.append([InlineKeyboardButton(
            texts.CANCEL_ALL_APPOINTMENTS_TEXT,
            callback_data=f"my_appointments:cancel_all:{action_token}",
        )])
    keyboard.append([InlineKeyboardButton(
        texts.MEETING_HISTORY_TEXT, callback_data=f"my_appointments:history:{action_token}",
    )])
    keyboard.append([InlineKeyboardButton(texts.WAITLIST_TEXT, callback_data="waitlist:open")])
    keyboard.append([InlineKeyboardButton(
        "🏠 Главное меню", callback_data=f"my_appointments:menu:{action_token}",
    )])
    return InlineKeyboardMarkup(keyboard)


def appointment_card_keyboard(reference: str | None, *, reminder=False,
                              session_url: str | None = None) -> InlineKeyboardMarkup:
    """Direct links are only for protected reminders and must be validated by the sender."""
    rows = []
    if reminder and reference:
        rows.append([InlineKeyboardButton("📅 Открыть встречу", callback_data=f"appointment:open:{reference}")])
    if reminder and session_url:
        rows.append([InlineKeyboardButton("🎥 Подключиться к встрече", url=session_url)])
    elif reference:
        # Cards (and reminders without an assigned URL) resolve the current link on click.
        rows.append([InlineKeyboardButton(texts.SESSION_LINK_TEXT, callback_data="session_link:open")])
    if reference:
        rows.append([
            InlineKeyboardButton("↪️ Перенести", callback_data=f"appointment:move:{reference}"),
            InlineKeyboardButton("❌ Отменить", callback_data=f"appointment:cancel:{reference}"),
        ])
    if not reminder and reference:
        rows.append([InlineKeyboardButton("📲 Добавить в календарь", callback_data=f"appointment:calendar:{reference}")])
        rows.append([InlineKeyboardButton("⬅️ К моим записям", callback_data=f"appointment:list:{reference}")])
    return InlineKeyboardMarkup(rows)


def waitlist_entry_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(texts.WAITLIST_TEXT, callback_data="waitlist:open")],
        [InlineKeyboardButton("🏠 Главное меню", callback_data="waitlist:close")],
    ])


def subscription_delete_confirmation_keyboard(action_token: str) -> InlineKeyboardMarkup:
    """Предлагает сохранить либо отменить будущие автоматические встречи."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(
            texts.SUB_DELETE_KEEP_APPOINTMENTS_BUTTON,
            callback_data=f"subscription_delete:keep:{action_token}",
        )],
        [InlineKeyboardButton(
            texts.SUB_DELETE_CANCEL_AUTOMATIC_BUTTON,
            callback_data=f"subscription_delete:cancel_automatic:{action_token}",
        )],
        [InlineKeyboardButton(
            texts.CANCEL_ACTION_TEXT,
            callback_data=f"subscription_delete:cancel:{action_token}",
        )],
    ])


def subscription_date_keyboard(
        available_dates: List[str],
        page: int = 0,
        *, back: bool = False,
) -> Optional[InlineKeyboardMarkup]:
    markup = _date_keyboard(available_dates, page, "sub_")
    if markup is None:
        return None
    if back:
        rows = list(markup.inline_keyboard)
        rows.insert(-1, [InlineKeyboardButton(texts.BACK_BUTTON_TEXT, callback_data="sub_date_back")])
        return InlineKeyboardMarkup(rows)
    return markup


def subscription_frequency_keyboard(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(label, callback_data=f"sub_frequency:{value}:{token}")]
        for value, label in (*FREQUENCIES.items(), ("cancel", "Отмена"))
    ])


def subscription_time_keyboard(
        available_slots: List[Dict[str, str]],
        *, twice: bool = False,
        date_str: str | None = None, client_timezone: str | None = None,
) -> Optional[InlineKeyboardMarkup]:
    """Показывает только реально свободное время выбранной даты."""
    if not available_slots:
        return None

    keyboard = _time_button_rows(available_slots, "sub_time", date_str=date_str, client_timezone=client_timezone)
    if not keyboard:
        return None
    keyboard.append([
        InlineKeyboardButton("⬅️ К датам", callback_data="sub_time:back")
    ])
    if twice:
        keyboard.append([InlineKeyboardButton("Изменить первую встречу", callback_data="sub_time:restart")])
    keyboard.append([
        InlineKeyboardButton(texts.CANCEL_ACTION_TEXT, callback_data="sub_time:cancel")
    ])
    return InlineKeyboardMarkup(keyboard)


def create_paginated_keyboard(
        buttons_data: List[Dict[str, str]],
        page: int = 0,
        page_size: int = 7,
        action_prefix: str = "page",
        columns: int = 1,
) -> Optional[InlineKeyboardMarkup]:
    """
    Создает универсальную инлайн-клавиатуру с пагинацией.
    """
    return _paged_keyboard(
        buttons_data, page, page_size, action_prefix, columns,
        lambda item: InlineKeyboardButton(text=item["text"], callback_data=item["callback_data"]),
    )


def _paged_keyboard(buttons_data, page, page_size, action_prefix, columns, make_button):
    if not buttons_data:
        return None

    total_pages = (len(buttons_data) + page_size - 1) // page_size
    page = max(0, min(page, total_pages - 1))
    start = page * page_size
    end = start + page_size

    keyboard: List[List[InlineKeyboardButton]] = []
    page_buttons = [make_button(item) for item in buttons_data[start:end]]
    for offset in range(0, len(page_buttons), columns):
        keyboard.append(page_buttons[offset:offset + columns])

    nav_buttons = []
    if page > 0:
        nav_buttons.append(InlineKeyboardButton("⬅️ Предыдущие", callback_data=f"{action_prefix}_page:{page - 1}"))
    if page < total_pages - 1:
        nav_buttons.append(InlineKeyboardButton("Следующие ➡️", callback_data=f"{action_prefix}_page:{page + 1}"))

    if nav_buttons:
        keyboard.append(nav_buttons)

    keyboard.append([InlineKeyboardButton(texts.CANCEL_ACTION_TEXT, callback_data="cancel_to_main_menu")])
    return InlineKeyboardMarkup(keyboard)


def create_date_inline_keyboard(
        available_dates: List[str],
        page: int = 0
) -> Optional[InlineKeyboardMarkup]:
    return _date_keyboard(available_dates, page, "")


def date_page_index(dates: list[str], anchor: str | None) -> int:
    """После обновления календаря остаёмся у выбранного дня, даже если он уже занят."""
    if not dates or not anchor:
        return 0
    return min(bisect_left(dates, anchor), len(dates) - 1) // DATE_PAGE_SIZE


def _date_keyboard(dates, page, prefix):
    today = datetime.datetime.now(DEFAULT_TIMEZONE).date()
    return _paged_keyboard(
        dates, page, DATE_PAGE_SIZE, f"{prefix}date", 2,
        lambda day: InlineKeyboardButton(
            date_button_label(day, today), callback_data=f"{prefix}select_date:{day}",
        ),
    )


def _time_button_rows(available_slots: list[dict], prefix: str, *, date_str: str | None = None,
                      client_timezone: str | None = None) -> list[list[InlineKeyboardButton]]:
    preferred = recommended_times(available_slots)
    times = {slot["time_str"] for slot in available_slots if slot.get("time_str")}
    keyboard = []
    dual_time = bool(date_str and client_timezone and client_timezone != settings.DEFAULT_TIMEZONE_STR)
    columns = 1 if dual_time else 3
    # Separate rows keep recommended and other times visually distinct. Actual
    # callbacks remain unchanged; both groups use the same confirmation flow.
    for group, label in ((preferred, "⭐ "), (times - preferred, "")):
        buttons = [InlineKeyboardButton(label + (
            format_slot_time(date_str, time, client_timezone) if dual_time else time
        ), callback_data=f"{prefix}:{time}")
                   for time in sorted(group)]
        keyboard.extend(buttons[offset:offset + columns] for offset in range(0, len(buttons), columns))
    return keyboard


def create_time_inline_keyboard(
        available_slots: List[Dict[str, str]],
        *, date_str: str | None = None, client_timezone: str | None = None,
) -> Optional[InlineKeyboardMarkup]:
    """Создает инлайн-клавиатуру для выбора времени БЕЗ пагинации."""
    if not available_slots:
        return None

    keyboard = _time_button_rows(available_slots, "select_time", date_str=date_str, client_timezone=client_timezone)
    if not keyboard:
        return None
    keyboard.append([
        InlineKeyboardButton("⬅️ Другая дата", callback_data="booking_back_dates"),
    ])
    keyboard.append([InlineKeyboardButton(texts.CANCEL_ACTION_TEXT, callback_data="cancel_to_main_menu")])
    return InlineKeyboardMarkup(keyboard)


def subscription_confirmation_keyboard(action_token: str, *, twice: bool = False) -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton("✅ Подтвердить расписание", callback_data=f"sub_booking:confirm:{action_token}")],
        [InlineKeyboardButton("Изменить выбор", callback_data=f"sub_booking:time:{action_token}")],
        [InlineKeyboardButton("Не менять расписание", callback_data=f"sub_booking:cancel:{action_token}")],
    ]
    return InlineKeyboardMarkup(rows)


def booking_confirmation_keyboard(action_token: str) -> InlineKeyboardMarkup:
    """Подтверждение привязано к текущему выбору одноразовым токеном."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(
            "✅ Подтвердить запись", callback_data=f"booking_confirm:{action_token}",
        )],
        [InlineKeyboardButton("Другая дата", callback_data=f"booking_date:{action_token}"),
         InlineKeyboardButton("Другое время", callback_data=f"booking_time:{action_token}")],
        [InlineKeyboardButton(
            "Не записываться", callback_data=f"booking_cancel:{action_token}",
        )],
    ])


def create_cancel_inline_keyboard(
        appointments_data: List[Dict[str, str]],
        page: int = 0,
        *,
        action_token: str,
) -> Optional[InlineKeyboardMarkup]:
    """Создает инлайн-клавиатуру для отмены записи с пагинацией."""
    if not appointments_data:
        return None

    protected_appointments = []
    for appointment in appointments_data:
        callback_data = appointment["callback_data"]
        prefix, separator, event_id = callback_data.partition(":")
        if separator and prefix == "select_cancel":
            callback_data = f"select_cancel:{action_token}:{event_id}"
        protected_appointments.append({
            **appointment,
            "callback_data": callback_data,
        })

    paginated_keyboard = create_paginated_keyboard(
        protected_appointments,
        page,
        page_size=5,
        action_prefix="cancel",
    )
    keyboard = [list(row) for row in paginated_keyboard.inline_keyboard]
    if len(appointments_data) > 1:
        keyboard.insert(-1, [InlineKeyboardButton(
            texts.CANCEL_ALL_APPOINTMENTS_TEXT,
            callback_data="cancel_all:request",
        )])
    return InlineKeyboardMarkup(keyboard)


def _cancellation_reason_rows(reason_token: str):
    return [
        [InlineKeyboardButton(texts.CANCELLATION_REASON_LABELS[key], callback_data=f"cancel_reason:{key}:{reason_token}")]
        for key in texts.CANCELLATION_REASON_OPTIONS
    ] + [[InlineKeyboardButton("✍️ Свой вариант", callback_data=f"cancel_reason:custom:{reason_token}")]]


def cancellation_reason_options_keyboard(reason_token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(_cancellation_reason_rows(reason_token) + [
        [InlineKeyboardButton("Без указания причины", callback_data=f"cancel_reason:skip:{reason_token}")],
        [InlineKeyboardButton("⬅️ К подтверждению", callback_data=f"cancel_reason:review:{reason_token}")],
    ])


def cancellation_reason_input_keyboard(reason_token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("Без указания причины", callback_data=f"cancel_reason:skip:{reason_token}")],
        [InlineKeyboardButton("⬅️ К причинам", callback_data=f"cancel_reason:options:{reason_token}")],
    ])


def _cancellation_reason_edit_rows(reason_token: str, has_reason: bool):
    if not reason_token:
        return []
    label = "✏️ Изменить причину" if has_reason else "💬 Указать причину"
    return [[InlineKeyboardButton(label, callback_data=f"cancel_reason:options:{reason_token}")]]


def cancel_single_confirmation_keyboard(
        action_token: str, *, reason_token: str = "", has_reason: bool = False,
) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(_cancellation_reason_edit_rows(reason_token, has_reason) + [
        [InlineKeyboardButton("❌ Отменить встречу", callback_data=f"cancel_one:confirm:{action_token}")],
        [InlineKeyboardButton("⬅️ К моим записям", callback_data=f"cancel_one:back:{action_token}")],
    ])


def cancel_all_confirmation_keyboard(
        action_token: str, *, reason_token: str = "", has_reason: bool = False,
) -> InlineKeyboardMarkup:
    """Запрашивает подтверждение массовой отмены записей."""
    return InlineKeyboardMarkup(_cancellation_reason_edit_rows(reason_token, has_reason) + [
        [InlineKeyboardButton(
            texts.CONFIRM_CANCEL_ALL_APPOINTMENTS_TEXT,
            callback_data=f"cancel_all:confirm:{action_token}",
        )],
        [InlineKeyboardButton(
            "⬅️ К моим записям",
            callback_data=f"cancel_all:cancel:{action_token}",
        )],
    ])


def reminders_keyboard(token: str) -> InlineKeyboardMarkup:
    """Разделы по назначению напоминаний, без отдельных интервалов на верхнем уровне."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(texts.SESSION_REMINDERS_TEXT,
                              callback_data=f"reminder:{token}:open:session")],
        [InlineKeyboardButton(texts.NEXT_BOOKING_REMINDER_TEXT,
                              callback_data=f"reminder:{token}:open:next")],
        [InlineKeyboardButton("🎯 Напоминания о целях", callback_data=f"reminder:{token}:open:goals")],
        [InlineKeyboardButton("🌱 Напоминания о практиках", callback_data=f"reminder:{token}:open:practices")],
        [InlineKeyboardButton("🔕 Отключить все напоминания", callback_data=f"reminder:{token}:off_all")],
        [InlineKeyboardButton("⬅️ К настройкам", callback_data=f"reminder:{token}:back")],
    ])


def session_reminders_keyboard(primary, secondary, token: str) -> InlineKeyboardMarkup:
    """Два независимых напоминания только о запланированных встречах."""
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(
            f"🔔 Напоминание {slot} · {format_reminder(hours)}",
            callback_data=f"reminder:{token}:open:{slot}",
        )] for slot, hours in enumerate((primary, secondary), start=1)
    ] + [[InlineKeyboardButton("⬅️ К напоминаниям", callback_data=f"reminder:{token}:back")]])


def reminder_hours_keyboard(slot: int, token: str, *, current=None) -> InlineKeyboardMarkup:
    """Меняет только выбранное напоминание, не весь режим сразу."""
    prefix = f"reminder:{token}:"
    off_label = "✓ Выключено" if current is None else f"🔕 Отключить напоминание {slot}"

    def label(value, title):
        return f"✓ {title}" if current == value else title

    return InlineKeyboardMarkup([
        [InlineKeyboardButton(label(FIFTEEN_MINUTES_HOURS, "За 15 мин."), callback_data=prefix + "minutes:15")],
    ] + [
        [InlineKeyboardButton(label(hours, f"За {hours} ч."), callback_data=f"{prefix}hours:{hours}")
         for hours in row] for row in SESSION_HOUR_PRESETS
    ] + [
        [InlineKeyboardButton(off_label, callback_data=prefix + "off")],
        [InlineKeyboardButton("⬅️ Перед сессией", callback_data=prefix + "back")],
    ])


def create_delete_confirmation_keyboard(action_token: str, *, back_text=None) -> InlineKeyboardMarkup:
    """Возвращает клавиатуру для подтверждения удаления данных пользователя."""
    keyboard = [
        [InlineKeyboardButton(
            texts.DELETE_DB_ONLY_BUTTON,
            callback_data=f"delete_confirm:db_only:{action_token}",
        )],
        [InlineKeyboardButton(
            texts.DELETE_ALL_BUTTON,
            callback_data=f"delete_confirm:all:{action_token}",
        )],
        [InlineKeyboardButton(
            back_text or texts.CANCEL_ACTION_TEXT,
            callback_data=f"delete_confirm:cancel:{action_token}",
        )]
    ]
    return InlineKeyboardMarkup(keyboard)
