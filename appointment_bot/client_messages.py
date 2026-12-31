"""Private administrator messages use the existing durable notification outbox.

The UI must authorize a private admin chat. This layer additionally checks the
actor, the exact client snapshot and recipient availability in the transaction
which persists the message. It never loads Calendar or changes appointments.
"""

import re

from sqlalchemy import literal_column, select

from .config import settings
from .database_models import BlockedUser, Client, NotificationOutbox


MAX_MESSAGE_UNITS = 3000
_PROFILE_FIELDS = ("chat_id", "name", "telegram_contact", "reminder_hours")
_TOKEN = re.compile(r"[0-9a-f]{32}")
_CONTACT = re.compile(r"(?:https://t\.me/|@)([A-Za-z][A-Za-z0-9_]{0,31})")


class ClientMessageRejected(ValueError):
    """Safe user-facing rejection without private message or database details."""


def _authorize(admin_id, client_id):
    if type(admin_id) is not int or admin_id not in settings.ADMIN_IDS:
        raise ClientMessageRejected("Сообщения клиентам доступны только администратору.")
    if type(client_id) is not int or not 0 < client_id < 2**63:
        raise ClientMessageRejected("Выберите клиента из базы заново.")


def profile_url(client):
    """Only a plain Telegram username or a validated numeric ID becomes a URL."""
    client_id = client.get("chat_id") if isinstance(client, dict) else None
    if type(client_id) is not int or not 0 < client_id < 2**63:
        raise ClientMessageRejected("Выберите клиента из базы заново.")
    contact = client.get("telegram_contact")
    match = _CONTACT.fullmatch(contact) if isinstance(contact, str) else None
    return f"https://t.me/{match[1]}" if match else f"tg://user?id={client_id}"


def format_message(raw):
    """Return the exact plain-text preview/delivery body, bounded in UTF-16."""
    if not isinstance(raw, str) or not raw.strip():
        raise ClientMessageRejected("Напишите текст сообщения клиенту.")
    body = raw.strip()
    try:
        units = len(body.encode("utf-16-le")) // 2
    except UnicodeEncodeError:
        raise ClientMessageRejected("В сообщении есть неподдерживаемые символы. Отправьте текст заново.") from None
    if units > MAX_MESSAGE_UNITS:
        raise ClientMessageRejected("Сообщение слишком длинное. Сократите его до 3000 символов; эмодзи могут занимать два символа.")
    name = " ".join(str(settings.BOT_CONTACT_NAME or "Терапевт").split())[:80]
    # Configuration must not produce invalid surrogate characters in Telegram.
    name = name.encode("utf-8", errors="replace").decode("utf-8")
    return f"💬 Сообщение от терапевта ({name or 'Терапевт'})\n\n{body}"


def _key(admin_id, client_id, token):
    _authorize(admin_id, client_id)
    if not isinstance(token, str) or _TOKEN.fullmatch(token) is None:
        raise ClientMessageRejected("Подтверждение устарело. Подготовьте сообщение заново.")
    return f"admin_message:{admin_id}:{client_id}:{token}"


def enqueue(db, notifications, admin_id, client_id, expected_client, token, raw):
    """Bind one confirmation to one body and persist before any Telegram I/O."""
    key = _key(admin_id, client_id, token)
    text = format_message(raw)
    if not isinstance(expected_client, dict):
        raise ClientMessageRejected("Откройте карточку клиента заново.")
    with db.get_session() as session:
        with session.begin():
            client = session.get(Client, client_id)
            if client is None:
                raise ClientMessageRejected("Клиент удалён. Откройте список заново.")
            if session.get(BlockedUser, client_id) is not None:
                raise ClientMessageRejected("Клиент заблокирован. Сообщение не отправлено.")
            if {field: getattr(client, field) for field in _PROFILE_FIELDS} != expected_client:
                raise ClientMessageRejected("Данные клиента изменились. Откройте его карточку заново.")
            try:
                notifications.enqueue(key, client_id, text, subject_id=client_id, session=session)
            except ValueError:
                raise ClientMessageRejected("Подтверждение уже использовано. Проверьте результат отправки.") from None
            row = session.get(NotificationOutbox, key)
            if (row is None or row.kind != "admin_message" or row.recipient_id != client_id
                    or row.subject_id != client_id or row.text != text):
                raise ClientMessageRejected("Это подтверждение уже использовано для другого сообщения. Проверьте результат отправки.")
    return key


def status(db, admin_id, client_id, key):
    """Inspect only this actor/recipient's result, including after deletion."""
    _authorize(admin_id, client_id)
    prefix = f"admin_message:{admin_id}:{client_id}:"
    if (not isinstance(key, str) or not key.startswith(prefix)
            or _TOKEN.fullmatch(key[len(prefix):]) is None):
        raise ClientMessageRejected("Не удалось определить сообщение. Откройте карточку заново.")
    with db.get_session() as session:
        row = session.execute(select(NotificationOutbox.status, NotificationOutbox.error_category).where(
            NotificationOutbox.key == key, NotificationOutbox.kind == "admin_message",
            NotificationOutbox.recipient_id == client_id, NotificationOutbox.subject_id == client_id,
        )).first()
        return {"status": row.status, "error_category": row.error_category} if row else None


def latest_status(db, admin_id, client_id):
    """Read one indexed recipient's last message result, never its body."""
    _authorize(admin_id, client_id)
    prefix = f"admin_message:{admin_id}:{client_id}:"
    with db.get_session() as session:
        row = session.execute(select(
            NotificationOutbox.key, NotificationOutbox.status, NotificationOutbox.error_category,
        ).where(
            NotificationOutbox.recipient_id == client_id, NotificationOutbox.subject_id == client_id,
            NotificationOutbox.kind == "admin_message", NotificationOutbox.key.startswith(prefix, autoescape=True),
        ).order_by(literal_column("notification_outbox.rowid").desc()).limit(1)).first()
        if row is None or _TOKEN.fullmatch(row.key[len(prefix):]) is None:
            return None
        return {"key": row.key, "status": row.status, "error_category": row.error_category}
