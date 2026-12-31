# Data handling · Данные и конфиденциальность

[English](#english) · [Русский](#русский)

## English

- The [interactive demo](docs/index.html) uses fictional events in the browser tab. It has no form for personal information, analytics, Telegram connection or Google API calls. Reload to reset it. Following an external link opens the destination service.
- The installed bot talks to Telegram and Google Calendar. Messages and account identifiers go through Telegram. A booked calendar event can contain a client name and contact information. Restrict access to the dedicated calendar and your host.
- `practice.toml` is public-facing **to clients of your bot**. Never commit your filled-in profile, `secrets/`, `data/`, logs, database or backups. Keep your whole installation outside shared folders. Git ignore rules alone cannot prevent accidental uploads.
- The SQLite database (`data/clients.db`) and local backups can contain identifying information and optional client-entered text. The app does not separately encrypt those fields. Avoid sensitive notes. Removing a record does not erase earlier messages or backup copies.
- By default, the bot creates a local backup at startup and daily at 03:15 in the practice time zone, with a 30-day retention period. Verify `data/backups/` and plan protected recovery separately. Remote backups are disabled. Decide how you will inform clients and handle data before any real appointments.
- For help with a problem, use **fictional examples**. Keep tokens, IDs, invites, screenshots of real sessions and raw logs out of public issues. For a private report, contact [the author](https://www.threads.com/@helpmegreywolf) with a short, redacted description first.

## Русский

- [Демо](docs/index.html) работает с вымышленными событиями во вкладке браузера. В нём нет ввода личных данных, аналитики и подключений к Telegram и Google. Обновление страницы сбрасывает пример. Внешние ссылки открывают соответствующий сервис.
- Установленный бот работает с Telegram и Google Календарём. Сообщения и идентификаторы аккаунтов проходят через Telegram. В событии календаря могут быть имя клиента и контактные сведения. Ограничьте доступ к отдельному календарю и компьютеру.
- Содержимое `practice.toml` увидят клиенты вашего бота. Не публикуйте заполненный профиль, `secrets/`, `data/`, журналы, базу и резервные копии. Храните установку вне общих папок. Одного `.gitignore` для защиты данных недостаточно.
- В базе SQLite (`data/clients.db`) и копиях могут быть персональные сведения и тексты, которые клиенты вводят по желанию. Отдельного шифрования этих полей нет. Не вносите конфиденциальные записи о встречах. Удаление записи не очищает старые сообщения и копии.
- По умолчанию локальная копия создаётся при старте и ежедневно в 03:15 по времени практики. Срок хранения — 30 дней. Проверьте `data/backups/` и предусмотрите отдельную защищённую копию для восстановления. Удалённая отправка отключена. До записи клиентов согласуйте с ними порядок обработки данных.
- В публичном обсуждении используйте **вымышленные примеры**. Не присылайте токены, идентификаторы, приглашения, снимки реальных встреч и журналы. Если сообщение требует приватности, сначала отправьте [автору](https://www.threads.com/@helpmegreywolf) краткое описание без закрытых данных.
