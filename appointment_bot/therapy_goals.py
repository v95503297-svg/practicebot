"""Shared goals: explicit ownership, optimistic edits, no clinical interpretation."""

from dataclasses import dataclass
import re
import secrets
import time

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from .config import settings
from .database_models import (
    BlockedUser, Client, MeetingHistoryProfile, TherapyGoal, TherapyPractice,
    GoalReminderPreference, PracticeReminderPreference,
)

MAX_GOALS = 20
MAX_TITLE = 80
MAX_DESCRIPTION = 2500


class GoalRejected(ValueError):
    """Only safe, static user-facing messages; never database/private payloads."""


def models_for(kind):
    """Closed category set, never a table name supplied by a callback."""
    if kind == "goals":
        return TherapyGoal, GoalReminderPreference
    if kind == "practices":
        return TherapyPractice, PracticeReminderPreference
    raise GoalRejected("Этот раздел недоступен.")


@dataclass(frozen=True, repr=False)
class Goal:
    goal_id: str
    title: str
    description: str
    created_role: str
    version: str
    created_at: int


def therapist_allowed(actor_id):
    # Infrastructure administrators are not automatically recipients of therapy text.
    return (type(actor_id) is int and actor_id > 0 and actor_id == settings.NOTIFY_USER_ID
            and actor_id in settings.ADMIN_IDS)


def authorize(actor_id, client_id, *, admin=False):
    if (type(actor_id) is not int or type(client_id) is not int
            or not 0 < actor_id < 2**63 or not 0 < client_id < 2**63
            or (not therapist_allowed(actor_id) if admin else actor_id != client_id)):
        raise GoalRejected("Этот раздел недоступен.")


def begin_write(session):
    connection = session.connection()
    if connection.dialect.name == "sqlite" and not connection.connection.driver_connection.in_transaction:
        connection.exec_driver_sql("BEGIN IMMEDIATE")


def profile(session, client_id, *, admin=False, expected=None):
    # One fresh owner snapshot; no full Client/BlockedUser objects or therapy
    # text. Reminder preferences reuse this zone within the same transaction.
    blocked = select(BlockedUser.chat_id).where(BlockedUser.chat_id == client_id).exists()
    row = session.query(Client.name, Client.timezone_name, MeetingHistoryProfile.generation,
                        blocked.label("blocked")).join(
        MeetingHistoryProfile, Client.chat_id == MeetingHistoryProfile.chat_id,
    ).filter(Client.chat_id == client_id).one_or_none()
    if row is None:
        raise GoalRejected("Сначала сохраните имя: Мой профиль → Мои настройки → Мои данные. Или укажите его при записи.")
    if expected is not None and row.generation != expected:
        raise GoalRejected("Профиль изменился. Откройте раздел заново.")
    if not admin and row.blocked:
        raise GoalRejected("Этот раздел недоступен.")
    return row


def text_value(value, *, title=False):
    limit = MAX_TITLE if title else MAX_DESCRIPTION
    if not isinstance(value, str):
        raise GoalRejected("Пришлите текст одним сообщением.")
    value = value.strip()
    if title:
        value = " ".join(value.split())
    try:
        valid = bool(value) and len(value.encode("utf-16-le")) // 2 <= limit
    except UnicodeError:
        valid = False
    if not valid or any(ord(char) < 32 and char not in "\n\t\r" for char in value):
        raise GoalRejected(f"Пришлите непустой текст до {limit} знаков; эмодзи могут занимать два знака.")
    return value


def view(db, actor_id, client_id, *, admin=False, expected=None, kind="goals"):
    authorize(actor_id, client_id, admin=admin)
    model, _ = models_for(kind)
    try:
        with db.get_session() as session:
            owner = profile(session, client_id, admin=admin, expected=expected)
            rows = session.query(model).filter_by(chat_id=client_id, generation=owner.generation).order_by(
                model.created_at, model.goal_id).limit(MAX_GOALS).all()
            return owner.generation, owner.name, tuple(
                Goal(row.goal_id, row.title, row.description, row.created_role, row.version, row.created_at) for row in rows)
    except SQLAlchemyError:
        raise GoalRejected("Не удалось прочитать карточки. Попробуйте позже.") from None


def brief(db, actor_id, client_id):
    """Therapist-only counts and two latest titles; never load descriptions."""
    authorize(actor_id, client_id, admin=True)
    try:
        with db.get_session() as session:
            owner = session.execute(select(Client.chat_id, MeetingHistoryProfile.generation).outerjoin(
                MeetingHistoryProfile, Client.chat_id == MeetingHistoryProfile.chat_id,
            ).where(Client.chat_id == client_id)).one_or_none()
            if owner is None:
                raise GoalRejected("Профиль изменился. Откройте раздел заново.")
            result = {}
            for kind in ("goals", "practices"):
                model, _ = models_for(kind)
                rows = session.execute(select(model.title, func.count().over().label("total")).where(
                    model.chat_id == client_id, model.generation == owner.generation,
                ).order_by(model.created_at.desc(), model.goal_id.desc()).limit(2)).all() if owner.generation else []
                result[kind] = {"count": rows[0].total if rows else 0,
                                "titles": tuple(row.title for row in rows)}
            return result
    except SQLAlchemyError:
        raise GoalRejected("Не удалось прочитать цели и практики. Откройте карточку позже.") from None


def read_card(db, actor_id, client_id, *, generation, goal_id, version, admin=False, kind="goals"):
    """Revalidate one editable snapshot without loading the whole card collection."""
    authorize(actor_id, client_id, admin=admin)
    model, _ = models_for(kind)
    try:
        with db.get_session() as session:
            profile(session, client_id, admin=admin, expected=generation)
            row = session.query(model).filter_by(
                goal_id=goal_id, chat_id=client_id, generation=generation).one_or_none()
            if row is None or row.version != version:
                raise GoalRejected("Карточка уже изменена или удалена. Откройте её заново перед редактированием.")
            return Goal(row.goal_id, row.title, row.description, row.created_role, row.version, row.created_at)
    except SQLAlchemyError:
        raise GoalRejected("Не удалось прочитать карточку. Попробуйте позже.") from None


def save(db, actor_id, client_id, *, generation, goal_id, title, description, version=None, admin=False, kind="goals"):
    authorize(actor_id, client_id, admin=admin)
    model, _ = models_for(kind)
    title, description = text_value(title, title=True), text_value(description)
    if not isinstance(goal_id, str) or not re.fullmatch(r"[a-f0-9]{32}", goal_id):
        raise GoalRejected("Откройте карточку заново.")
    try:
        with db.get_session() as session, session.begin():
            begin_write(session)
            profile(session, client_id, admin=admin, expected=generation)
            row = session.get(model, goal_id)
            if row is None and version is None:
                if session.query(model.goal_id).filter_by(chat_id=client_id).count() >= MAX_GOALS:
                    limit_text = "Можно сохранить до 20 целей." if kind == "goals" else "Можно сохранить до 20 практик."
                    raise GoalRejected(limit_text + " Удалите ненужную перед добавлением новой.")
                row = model(goal_id=goal_id, chat_id=client_id, generation=generation,
                    created_by=actor_id, created_role="therapist" if admin else "client", created_at=int(time.time()))
                session.add(row)
            elif row is None or row.chat_id != client_id or row.generation != generation or row.version != version:
                raise GoalRejected("Карточка уже изменена или удалена. Откройте её заново перед редактированием.")
            row.title, row.description = title, description
            row.updated_by, row.updated_at, row.version = actor_id, int(time.time()), secrets.token_hex(16)
            session.flush()
            return Goal(row.goal_id, row.title, row.description, row.created_role, row.version, row.created_at)
    except SQLAlchemyError:
        raise GoalRejected("Не удалось подтвердить сохранение. Откройте раздел и проверьте результат.") from None


def remove(db, actor_id, client_id, *, generation, goal_id, version, admin=False, kind="goals"):
    authorize(actor_id, client_id, admin=admin)
    model, _ = models_for(kind)
    try:
        with db.get_session() as session, session.begin():
            begin_write(session)
            profile(session, client_id, admin=admin, expected=generation)
            row = session.get(model, goal_id)
            if row is None or (row.chat_id, row.generation, row.version) != (client_id, generation, version):
                raise GoalRejected("Карточка уже изменена или удалена. Откройте её заново.")
            session.delete(row)
    except SQLAlchemyError:
        raise GoalRejected("Не удалось подтвердить удаление. Откройте раздел и проверьте результат.") from None
