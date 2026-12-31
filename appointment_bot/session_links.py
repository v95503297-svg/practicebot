"""Private, versioned client invitations. Never fetch an invitation URL."""

import re
import secrets
import time
from urllib.parse import parse_qsl

from sqlalchemy.exc import SQLAlchemyError

from .config import settings
from .database_models import BlockedUser, Client, ClientBookingState, ClientSessionLink


class SessionLinkRejected(ValueError):
    """Safe refusal containing no private URL or database parameters."""

    def __init__(self, message, *, code="unavailable"):
        super().__init__(message)
        self.code = code


_INVITATION = re.compile(
    r"https://(?:www\.)?remotemdr\.com/(?P<locale>[a-z]{2}/)?session/(?P<key>[0-9a-fA-F]{24})/?",
    re.ASCII,
)
_ZOOM_INVITATION = re.compile(
    r"(?i:https://(?P<host>(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)?zoom\.(?:us|com)))"
    r"/j/(?P<key>[0-9]{9,11})/?(?:\?(?P<query>[A-Za-z0-9._~%=&+-]+))?",
    re.ASCII,
)
_ZOOM_QUERY_VALUES = {
    "pwd": re.compile(r"[A-Za-z0-9._~+/=-]{1,256}", re.ASCII),
    "omn": re.compile(r"[0-9]{9,11}", re.ASCII),
}
_INVALID_URL = "Пришлите клиентскую HTTPS-ссылку remotEMDR или Zoom (/j/номер), без другого текста."
_PROFILE_FIELDS = ("chat_id", "name", "telegram_contact", "reminder_hours")


def _valid_zoom_query(query):
    if not query:
        return True
    if re.search(r"%(?![0-9a-fA-F]{2})", query):
        return False
    try:
        pairs = parse_qsl(query, keep_blank_values=True, strict_parsing=True,
                          max_num_fields=2, errors="strict")
    except (ValueError, UnicodeError):
        return False
    seen = set()
    for name, value in pairs:
        pattern = _ZOOM_QUERY_VALUES.get(name)
        if name in seen or pattern is None or pattern.fullmatch(value) is None:
            return False
        seen.add(name)
    return bool(pairs)


def validate_session_url(value):
    """Validate direct guest invitations offline; never accept host/start tokens."""
    if not isinstance(value, str) or len(value) > 512:
        raise SessionLinkRejected(_INVALID_URL)
    value = value.strip()
    match = _INVITATION.fullmatch(value)
    if match is not None:
        key = match["key"].lower()
        return f"https://www.remotemdr.com/{match['locale'] or ''}session/{key}", key
    match = _ZOOM_INVITATION.fullmatch(value)
    if match is not None and _valid_zoom_query(match["query"]):
        query = "?" + match["query"] if match["query"] else ""
        # Keep host and passcode intact for joining, but identify the room by
        # meeting ID alone. Region, passcode and occurrence are not new rooms.
        # Namespaced key fits the existing 24-character column; remotEMDR keys
        # stay unchanged, so no migration or rewrite of saved links is needed.
        return f"https://{match['host'].lower()}/j/{match['key']}{query}", "zoom:" + match["key"]
    raise SessionLinkRejected(_INVALID_URL)


def _client_id(value):
    if type(value) is not int or not 0 < value < 2**63:
        raise SessionLinkRejected("Выберите действующего клиента.")


def _authorize(admin_id):
    if type(admin_id) is not int or admin_id not in settings.ADMIN_IDS:
        raise SessionLinkRejected("Эта операция доступна только администратору.")


def _profile(session, client_id):
    _client_id(client_id)
    row = session.get(Client, client_id)
    if row is None:
        raise SessionLinkRejected("Профиль клиента удалён. Откройте базу заново.")
    return {key: getattr(row, key) for key in _PROFILE_FIELDS}


def _begin_write(session):
    connection = session.connection()
    if connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def _available(session, client_id, key):
    if session.query(ClientSessionLink.chat_id).filter(
        ClientSessionLink.session_key == key, ClientSessionLink.chat_id != client_id,
    ).first():
        raise SessionLinkRejected("Эта сессия уже закреплена за другим клиентом. Проверьте клиентскую ссылку.",
                                  code="already_assigned")


def _view(profile, row):
    return {"chat_id": profile["chat_id"], "name": profile["name"], "client": profile,
            "url": row.url, "version": row.version}


class ClientSessionLinkService:
    def __init__(self, db):
        self.db = db

    def view_admin(self, admin_id, client_id):
        _authorize(admin_id)
        try:
            with self.db.get_session() as session, session.begin():
                _begin_write(session)
                profile = _profile(session, client_id)
                row = session.get(ClientSessionLink, client_id)
                if row is None:
                    # Materialize an empty version guard. A deleted/recreated
                    # profile cannot accept an earlier confirmation, even if
                    # its name/contact are identical and it has no link yet.
                    row = ClientSessionLink(chat_id=client_id, version=secrets.token_hex(16),
                                            updated_at=int(time.time()), updated_by=admin_id)
                    session.add(row)
                    session.flush()
                return _view(profile, row)
        except SQLAlchemyError:
            raise SessionLinkRejected("Не удалось прочитать ссылку. Попробуйте позже.") from None

    def preview(self, admin_id, client_id, url):
        _authorize(admin_id)
        url, key = validate_session_url(url)
        result = self.view_admin(admin_id, client_id)
        try:
            with self.db.get_session() as session:
                _available(session, client_id, key)
        except SQLAlchemyError:
            raise SessionLinkRejected("Не удалось проверить ссылку. Попробуйте позже.") from None
        return {**result, "action": "save", "url": url}

    def preview_remove(self, admin_id, client_id):
        result = self.view_admin(admin_id, client_id)
        if not result["url"]:
            raise SessionLinkRejected("Ссылка ещё не добавлена.")
        return {**result, "action": "remove"}

    def _apply(self, admin_id, preview, action):
        _authorize(admin_id)
        if not isinstance(preview, dict) or preview.get("action") != action:
            raise SessionLinkRejected("Откройте настройки ссылки заново.")
        client_id = preview.get("chat_id")
        _client_id(client_id)
        url, key = validate_session_url(preview.get("url")) if action == "save" else (None, None)
        try:
            with self.db.get_session() as session, session.begin():
                _begin_write(session)
                profile = _profile(session, client_id)
                row = session.get(ClientSessionLink, client_id)
                if (profile != preview.get("client") or row is None
                        or row.version != preview.get("version")):
                    raise SessionLinkRejected("Данные изменились. Откройте настройки ссылки заново.")
                if action == "save":
                    _available(session, client_id, key)
                row.url, row.session_key = url, key
                row.version = secrets.token_hex(16)
                row.updated_at, row.updated_by = int(time.time()), admin_id
                session.flush()
                return _view(profile, row)
        except SQLAlchemyError:
            raise SessionLinkRejected("Не удалось сохранить изменение. Откройте настройки ссылки и проверьте результат.") from None

    async def save(self, admin_id, preview):
        # SQLite section contains no await; independent instances/processes
        # serialize using BEGIN IMMEDIATE, not an in-memory-only lock.
        return self._apply(admin_id, preview, "save")

    async def remove(self, admin_id, preview):
        self._apply(admin_id, preview, "remove")
        return True

    def get_for_client(self, client_id):
        _client_id(client_id)
        try:
            with self.db.get_session() as session:
                if session.get(Client, client_id) is None:
                    raise SessionLinkRejected("Профиль не найден. Нажмите /start, чтобы зарегистрироваться.")
                if session.get(BlockedUser, client_id) is not None:
                    raise SessionLinkRejected("Ссылка недоступна.")
                row = session.get(ClientSessionLink, client_id)
                return validate_session_url(row.url)[0] if row is not None and row.url else None
        except SQLAlchemyError:
            raise SessionLinkRejected("Не удалось прочитать ссылку. Попробуйте позже.") from None

    def resolve_first_booking(self, admin_id, token):
        _authorize(admin_id)
        if not isinstance(token, str) or re.fullmatch(r"[0-9a-f]{32}", token) is None:
            raise SessionLinkRejected("Кнопка устарела. Откройте карточку клиента.")
        try:
            with self.db.get_session() as session:
                row = session.query(ClientBookingState).filter_by(setup_token=token).one_or_none()
                if row is None or not row.first_operation:
                    raise SessionLinkRejected("Кнопка устарела. Откройте карточку клиента.")
                _profile(session, row.chat_id)
                return row.chat_id
        except SQLAlchemyError:
            raise SessionLinkRejected("Не удалось проверить кнопку. Попробуйте позже.") from None
