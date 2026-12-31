# Файл: handlers/constants.py

# --- Ключи для context.user_data ---
UD_NAME = 'name'
UD_TELEGRAM_CONTACT = 'telegram_contact'
UD_PENDING_DETAILS = 'pending_next_action_details'
UD_SLOTS = 'slots'
UD_CANCEL_NAME = 'cancel_name'
UD_APPOINTMENTS_FOR_CANCEL = 'appointments_for_cancel'
UD_CANCELLATION_DETAILS = 'cancellation_details'
UD_AVAILABLE_DATES = 'available_dates'
UD_SUBSCRIPTION_DATE = 'subscription_date'
UD_SUBSCRIPTION_FREQUENCY = 'subscription_frequency'
UD_SUBSCRIPTION_FREQUENCY_TOKEN = 'subscription_frequency_token'
UD_SUBSCRIPTION_FIRST_SELECTION = 'subscription_first_selection'
UD_SUBSCRIPTION_SLOTS = 'subscription_slots'
UD_SUBSCRIPTION_AVAILABLE_DATES = 'subscription_available_dates'
UD_SUBSCRIPTION_PREVIEW = 'subscription_preview'
UD_SUBSCRIPTION_CONFIRM_TOKEN = 'subscription_confirm_token'
UD_APPOINTMENT_CANCEL_TOKEN = 'appointment_cancel_token'
UD_CANCEL_ALL_TOKEN = 'cancel_all_token'
UD_CANCEL_PREVIEW = 'cancel_preview'
UD_CANCEL_CONFIRM_TOKEN = 'cancel_confirm_token'
UD_CANCEL_REASON_DRAFT = 'cancel_reason_draft'
UD_CANCEL_REASON_TOKEN = 'cancel_reason_token'
UD_PROFILE_DELETE_TOKEN = 'profile_delete_token'
UD_SUBSCRIPTION_DELETE_TOKEN = 'subscription_delete_token'

UD_SELECTED_DATE = 'selected_date'
UD_BOOKING_SLOT = 'booking_slot'
UD_BOOKING_CONFIRM_TOKEN = 'booking_confirm_token'
UD_APPOINTMENTS_MENU_TOKEN = 'appointments_menu_token'
UD_RESCHEDULE = 'reschedule_preview'
UD_ADMIN_CLIENTS_VIEW = 'admin_clients_view'
UD_ADMIN_CLIENT_SEARCH = 'admin_client_search'
UD_ADMIN_BOOKING_VIEW = 'admin_booking_view'
UD_ADMIN_BOOKING = 'admin_booking'
UD_ADMIN_CLIENT_CARD = 'admin_client_card'
UD_ADMIN_CLIENT_CARD_VIEW = 'admin_client_card_view'
UD_ADMIN_WEEK = 'admin_week_view'
UD_ADMIN_ATTENDANCE = 'admin_attendance_view'
UD_ADMIN_ABSENCE = 'admin_absence'
UD_ADMIN_SESSION_LINK = 'admin_session_link'
UD_ADMIN_DIGEST = 'admin_digest'
UD_ADMIN_TARGET_BROADCAST = 'admin_target_broadcast'
UD_ADMIN_CLIENT_ARCHIVE = 'admin_client_archive'
UD_ADMIN_CLIENT_DELETE = 'admin_client_delete'
UD_ADMIN_ACTION = 'admin_action'
UD_ADMIN_SECTION = 'admin_section'
UD_ADMIN_PARENT_MENU = 'admin_parent_menu'

PD_ACTION = 'action'
PD_EDITING_NAME_FLAG = 'editing_name_flag'
PD_EDITING_CONTACT_FLAG = 'editing_contact_flag'

# --- Значения для ключа PD_ACTION ---
ACTION_MANAGE_INFO = 'manage_info'
ACTION_BOOKING = 'book_session_after_name_or_contact'
ACTION_SUBSCRIPTION = 'create_subscription_after_name_or_contact'
BOOKING_ACTIONS = frozenset((ACTION_BOOKING, ACTION_SUBSCRIPTION))
ACTION_CANCELLATION = 'cancel_session_after_name'
ACTION_VIEW_SESSIONS_SUBMENU = 'view_sessions_after_name'
ACTION_CHECK_SESSIONS_MAIN_MENU = 'check_sessions_after_name'
ACTION_GO_TO_MAIN_MENU = 'go_to_main_menu_after_contact'
UD_ADMIN_ACCESS = 'admin_access_confirmation'
UD_FEEDBACK = 'feedback_draft'
UD_WAITLIST_DRAFT = 'waitlist_draft'
UD_PAUSE_DRAFT = 'recurring_pause_draft'
UD_REMINDER_SETTINGS = 'reminder_settings_view'
UD_CLIENT_STATISTICS = 'client_statistics_view'
UD_MEETING_HISTORY = 'meeting_history_view'
UD_CLIENT_TIMEZONE = 'client_timezone_view'
UD_NEXT_BOOKING_REMINDER = 'next_booking_reminder_view'
UD_THERAPY_GOALS = 'therapy_goals_view'
UD_CLIENT_DATA = 'client_data_view'
UD_SUBSCRIPTION_RETURN_TO = 'subscription_return_to'
# Kept across menu changes, but intentionally not persisted across bot restarts.
UD_FEEDBACK_COOLDOWN = 'feedback_cooldown_until'

# Explicit lifecycle registry: add new UD_* keys to exactly one category below.
# No prefix-based deletion: navigation/profile data and unknown extensions survive
# a workspace reset. Both normal menu exits and legacy list callbacks use this.
ADMIN_WORKSPACE_KEYS = (
    UD_ADMIN_CLIENTS_VIEW, UD_ADMIN_CLIENT_SEARCH, UD_ADMIN_BOOKING_VIEW,
    UD_ADMIN_BOOKING, UD_ADMIN_CLIENT_CARD, UD_ADMIN_CLIENT_CARD_VIEW,
    UD_ADMIN_WEEK, UD_ADMIN_ATTENDANCE, UD_ADMIN_ABSENCE, UD_ADMIN_SESSION_LINK, UD_ADMIN_DIGEST,
    UD_ADMIN_CLIENT_DELETE, UD_ADMIN_ACCESS, UD_ADMIN_TARGET_BROADCAST, UD_ADMIN_CLIENT_ARCHIVE,
    UD_MEETING_HISTORY, UD_THERAPY_GOALS,
)
CONVERSATION_KEYS = ADMIN_WORKSPACE_KEYS + (
    UD_PENDING_DETAILS, UD_SELECTED_DATE, UD_BOOKING_SLOT, UD_BOOKING_CONFIRM_TOKEN,
    UD_APPOINTMENTS_MENU_TOKEN, UD_RESCHEDULE, UD_FEEDBACK, UD_WAITLIST_DRAFT,
    UD_PAUSE_DRAFT, UD_REMINDER_SETTINGS, UD_CLIENT_STATISTICS, UD_SUBSCRIPTION_RETURN_TO,
    UD_CLIENT_TIMEZONE,
    UD_NEXT_BOOKING_REMINDER,
    UD_CLIENT_DATA,
    UD_ADMIN_ACTION, UD_ADMIN_SECTION, UD_ADMIN_PARENT_MENU,
    'broadcast_message', UD_SLOTS, UD_CANCEL_NAME, UD_APPOINTMENTS_FOR_CANCEL,
    UD_CANCELLATION_DETAILS, UD_AVAILABLE_DATES, UD_SUBSCRIPTION_DATE,
    UD_SUBSCRIPTION_FREQUENCY, UD_SUBSCRIPTION_FREQUENCY_TOKEN,
    UD_SUBSCRIPTION_FIRST_SELECTION, UD_SUBSCRIPTION_SLOTS,
    UD_SUBSCRIPTION_AVAILABLE_DATES, UD_SUBSCRIPTION_PREVIEW,
    UD_SUBSCRIPTION_CONFIRM_TOKEN, UD_APPOINTMENT_CANCEL_TOKEN, UD_CANCEL_ALL_TOKEN,
    UD_CANCEL_PREVIEW, UD_CANCEL_CONFIRM_TOKEN, UD_CANCEL_REASON_DRAFT,
    UD_CANCEL_REASON_TOKEN, UD_PROFILE_DELETE_TOKEN, UD_SUBSCRIPTION_DELETE_TOKEN,
)
PROFILE_KEYS = (UD_NAME, UD_TELEGRAM_CONTACT)
SESSION_KEYS = (UD_FEEDBACK_COOLDOWN,)
