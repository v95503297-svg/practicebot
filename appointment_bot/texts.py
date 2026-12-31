from typing import List
from .config import (settings, MIN_NAME_LENGTH, MAX_NAME_LENGTH,
                     BOOKING_LEAD_TIME_HOURS,
                     MAX_MANUAL_BOOKING_DAYS_AHEAD, MAX_ACTIVE_BOOKINGS)

# --- Тексты кнопок ---
BACK_BUTTON_TEXT: str = "⬅️ Назад"
SKIP_USERNAME_TEXT: str = "Пропустить ввод Telegram"
CLEAR_CONTACT_TEXT: str = "Убрать контакт"
BOOK_SESSION_TEXT: str = "✍️ Записаться"
SINGLE_BOOKING_TEXT: str = "📅 Обычная запись"
CANCEL_SESSION_TEXT: str = "❌ Отменить запись"
VIEW_SESSIONS_TEXT: str = "📅 Мои записи"
SET_REMINDER_TEXT: str = "🔔 Напоминания"
MANAGE_APPOINTMENTS_TEXT: str = "🗓️ Управление моими записями"
PROFILE_MENU_TEXT: str = "👤 Мой профиль"
THERAPY_MENU_TEXT: str = "🌿 Моя терапия"
THERAPY_GOALS_TEXT: str = "🎯 Цели терапии"
THERAPY_PRACTICES_TEXT: str = "🌱 Между встречами"
THERAPY_PRIVACY_NOTICE: str = (
    "🔒 Тексты хранятся без отдельного шифрования на сервере и в резервных копиях "
    "(включая локальные копии). Удаление не очищает старые сообщения и копии. "
    "Не добавляйте чувствительные сведения. Пользоваться разделом необязательно."
)
PROFILE_SETTINGS_TEXT: str = "⚙️ Мои настройки"
CLIENT_TIMEZONE_TEXT: str = "🌍 Часовой пояс"
NEXT_BOOKING_REMINDER_TEXT: str = "📅 Напомнить записаться снова"
LEGACY_NEXT_BOOKING_REMINDER_TEXT: str = "📅 Напомнить о следующей записи"
SESSION_REMINDERS_TEXT: str = "🕒 Перед запланированной сессией"
PROFILE_SUBSCRIPTION_TEXT: str = "🔁 Регулярное расписание"
STATISTICS_TEXT: str = "📊 Статистика встреч"
LEGACY_STATISTICS_TEXT: str = "📊 Моя статистика"
SESSION_LINK_TEXT: str = "🎥 Видеосессия"
CONTACT_MENU_TITLE: str = "О терапевте, формат работы, контакты"
CONTACT_MENU_TEXT: str = CONTACT_MENU_TITLE
LEGACY_FORMAT_CONTACT_MENU_TEXT: str = f"ℹ️ {CONTACT_MENU_TITLE}"
LEGACY_THERAPIST_CONTACT_MENU_TEXT: str = "ℹ️ О терапевте и контакты"
LEGACY_CONTACT_MENU_TEXT: str = "💬 Связаться"
CONTACT_DETAILS_TEXT: str = "💬 Контакты"
THERAPIST_MENU_TEXT: str = "👤 О терапевте"
THERAPIST_ABOUT_TEXT: str = "Обо мне"
THERAPIST_EDUCATION_TEXT: str = "🎓 Образование"
THERAPIST_FORMAT_TEXT: str = "Формат и стоимость работы"
FEEDBACK_TEXT: str = "✉️ Сообщение терапевту"
LEGACY_FEEDBACK_TEXT: str = "✉️ Обратная связь"
MEETING_HISTORY_TEXT: str = "🕘 История встреч"
WAITLIST_TEXT: str = "🔔 Лист ожидания"
ADMIN_MENU_TEXT: str = "🛠 Админские команды"
EDIT_NAME_TEXT: str = "Изменить имя"
EDIT_CONTACT_TEXT: str = "Изменить контакт"
DELETE_ME_TEXT: str = "🗑️ Удалить меня из базы"
MY_DATA_TEXT: str = "🗂️ Мои данные"
RESTART_BUTTON_TEXT: str = "🔁 Перезапустить бота (/start)"
CANCEL_ACTION_TEXT: str = "❌ Отмена"
MANAGE_SUBSCRIPTION_TEXT: str = "🔄 Регулярная запись"
CREATE_SUBSCRIPTION_TEXT: str = "Настроить регулярную запись"
EDIT_SUBSCRIPTION_TEXT: str = "Изменить регулярное расписание"
DELETE_SUBSCRIPTION_TEXT: str = "Отключить регулярную запись"
LEGACY_CREATE_SUBSCRIPTION_TEXT: str = "Создать/изменить регулярную запись"
LEGACY_DELETE_SUBSCRIPTION_TEXT: str = "Удалить регулярную запись"
PAUSE_SUBSCRIPTION_TEXT: str = "⏸ Перерыв до даты"

# --- Производные константы для кнопки "Связаться" ---
BOT_CONTACT_NAME_FINAL: str = settings.BOT_CONTACT_NAME
BOT_CONTACT_TG_USERNAME_FINAL: str = settings.BOT_CONTACT_TG_USERNAME
BOT_CONTACT_TELEGRAM_LINK_FINAL: str = f"https://t.me/{BOT_CONTACT_TG_USERNAME_FINAL}"

BOT_CONTACT_BUTTON_TEXT_DEFAULT: str = f"Написать · {BOT_CONTACT_NAME_FINAL}"
if settings.BOT_CONTACT_BUTTON_TEXT:
    BOT_CONTACT_BUTTON_TEXT_FINAL = settings.BOT_CONTACT_BUTTON_TEXT.replace("{name}", BOT_CONTACT_NAME_FINAL)
else:
    BOT_CONTACT_BUTTON_TEXT_FINAL = BOT_CONTACT_BUTTON_TEXT_DEFAULT

BOT_CONTACT_MESSAGE_FINAL: str
if settings.BOT_CONTACT_MESSAGE_TEXT:
    BOT_CONTACT_MESSAGE_FINAL = settings.BOT_CONTACT_MESSAGE_TEXT.replace("{name}", BOT_CONTACT_NAME_FINAL).replace("{link}", BOT_CONTACT_TELEGRAM_LINK_FINAL)
else:
    BOT_CONTACT_MESSAGE_FINAL = f"{BOT_CONTACT_NAME_FINAL}\n{BOT_CONTACT_TELEGRAM_LINK_FINAL}"

# --- Главное меню ---
MAIN_MENU_OPTIONS_TEXTS: List[str] = [
    BOOK_SESSION_TEXT,
    SINGLE_BOOKING_TEXT,  # Submenu entry; also usable after a restart.
    VIEW_SESSIONS_TEXT,
    MANAGE_SUBSCRIPTION_TEXT,
    SET_REMINDER_TEXT,
    PROFILE_MENU_TEXT,
    THERAPY_MENU_TEXT,
    PROFILE_SETTINGS_TEXT,
    STATISTICS_TEXT,
    SESSION_LINK_TEXT,
    CONTACT_MENU_TEXT,
    CANCEL_SESSION_TEXT,
]
# Старые подписи не показываются, но распознаются после обновления, пока Telegram
# ещё хранит предыдущую клавиатуру у пользователя.
LEGACY_MAIN_MENU_TEXTS: List[str] = [
    LEGACY_STATISTICS_TEXT,
    "Записаться на сессию",
    "Отменить запись",
    "Посмотреть мои записи",
    "🔔 Настроить напоминания",
    "🔄 Регулярные записи",
    "Управление информацией обо мне",
    MANAGE_APPOINTMENTS_TEXT,
    LEGACY_CONTACT_MENU_TEXT,
    LEGACY_FORMAT_CONTACT_MENU_TEXT,
    LEGACY_THERAPIST_CONTACT_MENU_TEXT,
    BOT_CONTACT_BUTTON_TEXT_FINAL,
]
LEGACY_MAIN_MENU_ROUTES = {
    LEGACY_FORMAT_CONTACT_MENU_TEXT: CONTACT_MENU_TEXT,
    LEGACY_THERAPIST_CONTACT_MENU_TEXT: CONTACT_MENU_TEXT,
    "Записаться на сессию": SINGLE_BOOKING_TEXT,
    "Отменить запись": CANCEL_SESSION_TEXT,
    "Посмотреть мои записи": VIEW_SESSIONS_TEXT,
    "🔔 Настроить напоминания": SET_REMINDER_TEXT,
    "🔄 Регулярные записи": MANAGE_SUBSCRIPTION_TEXT,
    "Управление информацией обо мне": PROFILE_MENU_TEXT,
}

# --- Другие константы ---
DAYS_OF_WEEK_RU: List[str] = ["Понедельник", "Вторник", "Среда", "Четверг", "Пятница", "Суббота", "Воскресенье"]


# --- Тексты сообщений для пользователя ---
SHORT_PRIVACY_WARNING: str = (
    "Добро пожаловать! 👋 Здесь можно записаться на сессию.\n\n"
    "Используя бота, вы соглашаетесь на обработку имени, Telegram ID и контакта "
    "(если указан) для записи и связи.\n\nДанные — в настройках профиля. Выберите действие:"
)
MSG_WELCOME_BACK: str = "С возвращением, {name} 👋\n\nЧем могу помочь?"
MSG_CHOOSE_ACTION: str = "Выберите действие:"
MSG_CHOOSE_OPTION_FROM_MENU: str = "Выберите вариант кнопкой."
MSG_INPUT_ERROR_DEFAULT: str = "Ошибка ввода. Попробуйте еще раз."
MSG_RETURN_TO_MAIN_MENU: str = "Вы вернулись в главное меню."
MSG_ACTION_CANCELED: str = "Действие отменено."
MSG_MENU_RESTORED_AFTER_RESTART: str = (
    "Меню устарело после перезапуска бота. Выберите действие заново."
)
MSG_ACTION_EXPIRED: str = (
    "Кнопка устарела или уже использована. Ничего не удалено. Начните заново."
)
MSG_INPUT_CANCELED_CHOOSE_ACTION: str = "Ввод отменен. Выберите действие:"

MSG_ENTER_NAME_PROMPT: str = f"Как к вам обращаться? Введите имя: {MIN_NAME_LENGTH}–{MAX_NAME_LENGTH} символов."
MSG_ENTER_NAME_FOR_SESSION_PROMPT: str = f"Под каким именем вас записать? {MIN_NAME_LENGTH}–{MAX_NAME_LENGTH} символов."
MSG_ENTER_NAME_FOR_CANCEL_PROMPT: str = "Введите имя, указанное при записи."
MSG_ENTER_NAME_FOR_VIEW_PROMPT: str = f"Введите имя: {MIN_NAME_LENGTH}–{MAX_NAME_LENGTH} символов."
MSG_ENTER_NEW_NAME_PROMPT: str = f"Введите новое имя: {MIN_NAME_LENGTH}–{MAX_NAME_LENGTH} символов."
MSG_NAME_LENGTH_ERROR: str = f"Введите имя длиной {MIN_NAME_LENGTH}–{MAX_NAME_LENGTH} символов."
MSG_NAME_UPDATED: str = "Имя успешно изменено на '{name}'."
MSG_NAME_INPUT_CANCELED: str = "Изменение имени отменено."
MSG_NAME_THANKS_SAVED: str = "Спасибо, {name}! Ваши данные сохранены."

MSG_ENTER_TG_CONTACT_OPTIONAL_PROMPT: str = (
    "Контакт для личной связи: введите @username или пропустите. "
    "Запись и сообщения бота работают без него."
)
MSG_ENTER_TG_CONTACT_FOR_BOOKING_PROMPT: str = MSG_ENTER_TG_CONTACT_OPTIONAL_PROMPT
MSG_ENTER_NEW_TG_CONTACT_PROMPT: str = (
    "Отправьте новый @username для связи или нажмите «Убрать контакт»."
)
MSG_TG_CONTACT_INVALID_FORMAT_PROMPT: str = (
    "Введите @username длиной 5–32 символа. Подойдут латинские буквы, цифры и знак _ внутри имени."
)
MSG_TG_CONTACT_UPDATED: str = "Контакт Telegram обновлен."
MSG_TG_CONTACT_INPUT_CANCELED: str = "Изменение/ввод контакта отменен."
MSG_TG_CONTACT_SET_OR_SKIPPED: str = "Контакт Telegram {status}. Что вы хотите сделать?"

MSG_SEARCHING_DATES: str = "🔍 Ищу свободные даты…"
MSG_NO_DATES_FOR_BOOKING_LEAD_TIME: str = (
    f"Свободных дат пока нет. Записаться можно минимум за {BOOKING_LEAD_TIME_HOURS} ч до встречи.\n\n"
    "Укажите удобные дни в «Листе ожидания». Бот напишет, когда появится подходящее время."
)
MSG_CHOOSE_DATE_PROMPT: str = (
    "Шаг 1 из 3 · Выберите дату\n\n"
    "Нажмите на день или введите дату в формате ДД.ММ или ДД.ММ.ГГГГ."
)
MSG_BOOKING_CHOOSE_TIME: str = (
    "Шаг 2 из 3 · Выберите время\n\n📅 {date}\n{timezone}"
)
MSG_BOOKING_CONFIRM: str = (
    "Шаг 3 из 3 · Подтверждение\n\n"
    "📅 {date}\n🕒 {time}\n👤 {name}\n\n"
    "{timezone}\nЗапись появится после подтверждения."
)
MSG_BOOKING_CONFIRM_EXPIRED: str = (
    "Это подтверждение уже использовано или устарело. "
    "Проверьте «Мои записи» или начните выбор времени заново."
)
MSG_BOOKING_NOT_CREATED: str = "Выбор отменён. Новая запись не создана."
MSG_INVALID_DATE_FORMAT: str = "Выберите день кнопкой или введите дату в формате ДД.ММ или ДД.ММ.ГГГГ."
MSG_INVALID_DATE_PAST: str = "Эта дата уже прошла. Выберите другую."
MSG_INVALID_DATE_TOO_FAR: str = f"Запись доступна на {MAX_MANUAL_BOOKING_DAYS_AHEAD} дн., включая сегодня. Выберите дату в этом периоде."
MSG_NO_SLOTS_FOR_DATE: str = (
    "На {date} свободного времени уже нет. Выберите другой день. Записаться можно минимум за {lead_time} ч до начала."
)

MSG_CHOOSE_TIME_PROMPT: str = "Выберите удобное время или вернитесь назад:"
MSG_TIME_SLOT_NOT_FOUND: str = "Это время недоступно. Выберите другое кнопкой."
MSG_BOOKING_SUCCESS: str = (
    "✅ Вы записаны!\n\n📅 {date}\n🕒 {time}\n\n"
    "Детали и отмена — в «Моих записях»."
)
MSG_BOOKING_ERROR_GOOGLE_API: str = "Произошла ошибка при записи в Google Calendar. "
MSG_BOOKING_ERROR_SLOT_TAKEN: str = "Возможно, этот слот уже занят. Попробуйте выбрать другое время или дату."
MSG_BOOKING_ERROR_TRY_LATER: str = "Пожалуйста, попробуйте позже."
MSG_BOOKING_UNEXPECTED_ERROR: str = "Произошла непредвиденная ошибка при записи. Пожалуйста, начните сначала /start."
MSG_CALENDAR_UNAVAILABLE: str = (
    "Календарь недоступен. Попробуйте через несколько минут."
)
MSG_CALENDAR_WRITE_UNCERTAIN: str = (
    "Результат не подтверждён: календарь мог измениться. "
    "Перед повтором проверьте «Мои записи»."
)
MSG_SLOT_NO_LONGER_AVAILABLE: str = (
    "Это время уже занято или изменилось. Откройте выбор даты заново и выберите другое время."
)
MSG_APPOINTMENT_NOT_FOUND: str = "Эта запись уже отменена или больше не существует."
MSG_APPOINTMENT_ACCESS_DENIED: str = "Нельзя отменить запись, принадлежащую другому пользователю."

MSG_NO_APPOINTMENTS_TO_CANCEL: str = "У вас нет активных записей для отмены в ближайший 31 день."
MSG_CHOOSE_APPOINTMENT_TO_CANCEL: str = (
    "Какую встречу отменить? Далее — подтверждение."
)
MSG_APPOINTMENT_NOT_RECOGNIZED: str = "Запись не распознана. Выберите её из списка."
MSG_CANCEL_SUCCESS: str = "✅ Встреча отменена: {appointment_details}."
MSG_CONFIRM_CANCEL_APPOINTMENT: str = (
    "❌ Отмена встречи\n\n📅 {appointment_details}\n{timezone}\n\n"
    "Отменится только эта встреча. Остальные записи сохранятся."
)
MSG_CANCEL_RECURRING_NOTICE: str = (
    "🔄 Регулярное расписание сохранится — бот пропустит только отменённую дату."
)
MSG_CANCEL_APPOINTMENT_KEPT: str = "Запись сохранена. До встречи!"
CANCELLATION_REASON_OPTIONS = {
    "sick": "заболел",
    "vacation": "отпуск",
    "finish": "решил закончить сотрудничество с терапевтом",
}
CANCELLATION_REASON_LABELS = {
    "sick": "Заболел(а)",
    "vacation": "Отпуск",
    "finish": "Завершаю сотрудничество",
}
MSG_CANCEL_REASON_OPTIONAL: str = (
    "Причина: не указана. Её можно добавить по желанию."
)
MSG_CANCEL_REASON_CHOICES: str = (
    "Выберите причину или напишите свой вариант. Это необязательно.\n"
    "Терапевт получит её только после подтверждения отмены."
)
MSG_CANCEL_CONFIRM_NOTICE: str = (
    "Подтвердите отмену кнопкой. Терапевт получит уведомление."
)
MSG_CANCEL_REASON_CUSTOM: str = (
    "✍️ Своя причина отмены\n\n"
    "Напишите до {limit} символов или пропустите. "
    "Терапевт получит причину только после подтверждения отмены."
)
MSG_CANCEL_REASON_INVALID: str = (
    "Пришлите причину обычным текстом — от 1 до {limit} символов, "
    "или нажмите «Без указания причины»."
)
MSG_CANCEL_APPOINTMENT_CHANGED: str = (
    "Запись изменилась. Отмена не выполнена. Проверьте «Мои записи»."
)
MSG_CANCEL_CONFIRM_EXPIRED: str = (
    "Это подтверждение уже неактуально. Чтобы проверить или отменить встречу, "
    "откройте «Мои записи»."
)
MSG_CANCEL_RECURRING_SKIP_ERROR: str = (
    "Запись отменена, но сохранить пропуск регулярной даты не удалось. Она может "
    "появиться снова; временно отключите регулярную запись или сообщите администратору."
)
CANCEL_ALL_APPOINTMENTS_TEXT: str = "🗑️ Отменить все записи"
CONFIRM_CANCEL_ALL_APPOINTMENTS_TEXT: str = "❌ Отменить все встречи"
MSG_CONFIRM_CANCEL_ALL_APPOINTMENTS: str = (
    "❌ Отмена всех встреч\n\n"
    "Отменится встреч: {count}.\n"
    "⚠️ Регулярное расписание тоже отключится — новых автозаписей не будет."
)
MSG_CANCELLING_ALL_APPOINTMENTS: str = "Отменяю все ваши активные записи..."
MSG_CANCEL_ALL_SUCCESS: str = "✅ Готово. Отменено записей: {cancelled}."
MSG_CANCEL_ALL_PARTIAL: str = (
    "⚠️ Отменено записей: {cancelled} из {total}. Не удалось отменить: {failed}. "
    "Откройте «Мои записи» ещё раз и проверьте оставшиеся встречи."
)
MSG_CANCEL_ALL_PREPARE_ERROR: str = (
    "Не удалось отключить регулярную запись. Встречи не отменены. Попробуйте позже."
)
MSG_CANCEL_ERROR_GOOGLE_API: str = "Произошла ошибка при отмене записи в Google Calendar. Попробуйте позже."
MSG_CANCEL_UNEXPECTED_ERROR: str = "Произошла непредвиденная ошибка при отмене записи. Попробуйте позже."

MSG_NO_ACTIVE_APPOINTMENTS: str = "У вас нет активных записей в ближайший 31 день."
MSG_APPOINTMENTS_MENU_EXPIRED: str = (
    "Этот список уже обновлён или закрыт. Откройте «Мои записи» ещё раз."
)
MSG_YOUR_ACTIVE_APPOINTMENTS_HEADER: str = "Ваши активные записи в ближайший 31 день:\n"

MSG_ERROR_NO_USER_NAME_FOUND: str = "Имя не найдено. Начните заново: /start."
MSG_ERROR_CRITICAL_NO_USER_NAME: str = "Не удалось прочитать имя. Начните заново: /start."
MSG_ERROR_SESSION_INFO_NOT_FOUND: str = "Данные встречи не найдены. Начните заново: /start."
MSG_ERROR_CONFIG_PROBLEM: str = "Произошла ошибка конфигурации. Невозможно выполнить действие. Попробуйте позже."
MSG_ERROR_UNEXPECTED_LOGIC: str = "Произошла ошибка в логике. Возврат в меню."
MSG_ERROR_GENERAL: str = "Произошла ошибка."
MSG_ERROR_CHOOSE_FROM_MENU: str = "Произошла ошибка. Пожалуйста, выберите опцию из меню."

MSG_USER_INFO_DELETED: str = "Ваша информация была удалена из базы данных бота."
MSG_USER_INFO_DELETE_ERROR: str = "Произошла ошибка при удалении ваших данных."
MSG_USER_INFO_DISPLAY: str = ("Ваша информация:\n"
                              "Имя: {user_name}\n"
                              "Контакт Telegram: {contact_display}\n"
                              "Ваш Telegram ID: `{chat_id}`\n\n"
                              "Что вы хотите сделать?")
MSG_USER_INFO_UPDATED_DISPLAY: str = "Информация обновлена.\nИмя: {user_name}\nКонтакт Telegram: {contact_display}"

MSG_BOOKING_LIMIT_REACHED: str = (
    f"До первой встречи можно иметь одну активную запись, после — до {MAX_ACTIVE_BOOKINGS}. "
    "Перенести или отменить встречу можно в «Моих записях»."
)

# --- Сообщения для установки напоминаний ---
MSG_ASK_REMINDER_HOURS: str = (
    "Выберите время кнопкой, например за 15 минут, или введите целое число часов от 1 до 24.\n"
    "Другое напоминание не изменится."
)
MSG_CHOOSE_REMINDER: str = (
    "🕒 Перед сессией — о назначенной встрече.\n"
    "📅 Записаться снова — если после встречи нет ни следующей записи, ни регулярного расписания.\n"
    "🎯 Цели и 🌱 практики — о материалах из «Моей терапии».\n\n"
    "Выберите вид: каждый можно отключить."
)
MSG_SESSION_REMINDERS: str = (
    "До назначенной встречи можно получить одно или два напоминания. "
    "Выберите каждое: задайте время или выключите."
)
MSG_STALE_REMINDER: str = "Эта кнопка устарела. Выберите напоминание заново."
MSG_DUPLICATE_REMINDER: str = "На это время уже настроено другое напоминание. Выберите другое время."
MSG_REMINDER_DB_ERROR: str = "Не удалось прочитать или сохранить настройки. Попробуйте открыть «Напоминания» ещё раз."
MSG_REMINDER_SET_SUCCESS: str = "🔔 Напоминание успешно установлено за {hours} час(ов) до сессии."
MSG_REMINDER_REMOVED: str = "🔔 Напоминания отключены."
MSG_INVALID_REMINDER_HOURS: str = "Введите целое число часов от 1 до 24 или выберите кнопку «За 15 мин.»."

# --- Сообщения для админ-команд ---
MSG_VIEW_DAY_HEADER: str = "🗓️ Записи на {date}:\n\n"
MSG_VIEW_DAY_NO_APPOINTMENTS: str = "✅ На {date} записей не найдено."
MSG_VIEW_DAY_USAGE_HINT: str = (
    "<b>Как пользоваться командой:</b>\n"
    "• <code>/view_day</code> — записи на <b>сегодня</b>.\n"
    "• <code>/view_day ДД-ММ</code> — записи на дату в <b>текущем году</b>.\n"
    "• <code>/view_day ДД-ММ-ГГГГ</code> — записи на полную дату."
)

# --- Сообщения для массовой рассылки ---
MSG_ASK_BROADCAST_MESSAGE: str = "Введите сообщение, которое вы хотите отправить всем пользователям. Для отмены введите /cancel."
MSG_BROADCAST_CONFIRMATION: str = (
    "📣 Рассылка всем доступным клиентам, включая архив:\n\n"
    "{message_text}\n\n"
    "Подтвердите отправку кнопкой или словом «да». Отмена — «⬅️ К рассылке» или /cancel."
)
MSG_BROADCAST_STARTED: str = (
    "✅ Рассылка #{broadcast_id} сохранена и запущена для {total_count} получателей. "
    "Она продолжится после перезапуска бота."
)
MSG_BROADCAST_ABORTED: str = "❌ Рассылка отменена."

# --- Тексты для подтверждения удаления ---
MSG_DELETE_CONFIRMATION: str = (
    "🗑 Что удалить?\n\n"
    "1️⃣ Профиль: имя, контакты, видеоссылку, настройки, цели и практики, историю и регулярное правило. "
    "Встречи в календаре останутся и будут доступны после новой регистрации.\n\n"
    "2️⃣ Всё выше + встречи через бота: будущие отменятся, начавшиеся и прошлые удалятся из календаря.\n\n"
    "⚠️ Отменить удаление нельзя. Перед ним создаётся резерв. Старые сообщения, копии "
    "(включая локальные копии), история рассылок и блокировки останутся."
)
DELETE_DB_ONLY_BUTTON: str = "1️⃣ Удалить профиль"
DELETE_ALL_BUTTON: str = "2️⃣ Удалить профиль и все встречи"

# --- Тексты для регулярных записей ---
MSG_MANAGE_SUBSCRIPTION_MENU: str = "🔄 Регулярная запись"
MSG_NO_SUBSCRIPTION: str = "У вас пока нет настроенной регулярной записи."
MSG_YOUR_SUBSCRIPTION: str = "🔄 Регулярная запись\n\nКаждую неделю: {day}, {time}."
MSG_SEARCHING_SUB_DATES: str = "🔍 Ищу доступные даты и время для первой регулярной записи..."
MSG_CHOOSE_SUB_DATE: str = (
    "🔄 Регулярная запись · дата\n\n"
    "Выберите дату первой встречи. Она задаст день недели для следующих."
)
MSG_NO_SUB_DATES: str = (
    "Сейчас в календаре нет свободных дат для создания регулярной записи. "
    "Попробуйте позднее."
)
MSG_CHOOSE_SUB_TIME: str = (
    "🔄 Регулярная запись · время\n\n📅 {date}\n\n"
    "Выберите время. Расписание можно проверить перед сохранением."
)
MSG_SUB_CREATED: str = (
    "✅ Регулярная запись настроена\n\n"
    "Первая встреча\n📅 {date}\n🕒 {time}\n\n"
    "Каждую неделю: {day}, {time}.\n"
    "Следующие встречи добавятся при наличии свободного времени. Проверить — в «Моих записях»."
)
MSG_SUB_CONFIRM_EXPIRED: str = (
    "Это подтверждение уже неактуально. Откройте «Записаться» → «Регулярная запись» "
    "и выберите расписание заново."
)
MSG_SUB_RULE_CHANGED: str = (
    "Расписание изменилось после открытия подтверждения. Новых изменений не внесено. "
    "Откройте «Записаться» → «Регулярная запись» и проверьте текущее расписание."
)
MSG_CONFIRM_SUB_DELETE: str = (
    "Отключить регулярную запись?\n\n"
    "• Оставить созданные встречи.\n"
    "• Или отменить будущие автозаписи этого расписания.\n\n"
    "Обычные записи сохранятся в обоих случаях."
)
SUB_DELETE_KEEP_APPOINTMENTS_BUTTON: str = "Отключить, встречи оставить"
SUB_DELETE_CANCEL_AUTOMATIC_BUTTON: str = "Отключить и отменить автозаписи"
# Совместимость с кодом и кнопками предыдущей версии.
CONFIRM_SUB_DELETE_BUTTON: str = SUB_DELETE_KEEP_APPOINTMENTS_BUTTON
MSG_SUB_DELETED: str = (
    "✅ Регулярная запись отключена. Созданные встречи сохранены."
)
MSG_SUB_DELETED_AND_AUTOMATIC_CANCELLED: str = (
    "✅ Регулярная запись отключена. Будущих автоматических записей отменено: "
    "{cancelled}.\n\nОбычные записи, созданные вручную, сохранены."
)
MSG_SUB_DELETED_AUTOMATIC_CANCEL_PARTIAL: str = (
    "⚠️ Регулярная запись отключена. Автозаписей отменено: {cancelled} из {requested}; "
    "не отменено: {failed}. Проверьте «Мои записи»."
)
MSG_SUB_DELETE_ERROR: str = (
    "Не удалось отключить автоматическую запись. Попробуйте ещё раз позднее."
)
MSG_SUB_READ_ERROR: str = (
    "Не удалось проверить текущую регулярную запись. Попробуйте ещё раз позднее."
)
MSG_SUB_REPLACE_ERROR: str = (
    "Не удалось безопасно заменить регулярную запись: часть старых автоматических "
    "записей могла измениться. Старое правило сохранено; обновите список записей "
    "и повторите попытку позднее."
)
MSG_SUB_PERSISTENCE_ERROR: str = (
    "⚠️ Первая запись создана, но сохранить новое регулярное правило не удалось. "
    "Пожалуйста, сообщите администратору."
)
MSG_SUB_ALREADY_EXISTS_ERROR: str = "У вас уже есть регулярная запись. Сначала удалите старую, чтобы создать новую."
MSG_SUB_TIME_NOT_AVAILABLE: str = (
    "Этот слот уже занят или изменился. Запустите создание регулярной записи ещё раз "
    "и выберите другое время."
)

# --- Текст с предложением о регулярной записи ---
MSG_RECURRING_BOOKING_PROMPT: str = (
    "Для постоянного расписания выберите «Регулярная запись»."
)
