"""Shared goals: synthetic storage, both writers, access and profile lifecycle."""

import secrets
from types import SimpleNamespace
from unittest.mock import Mock
from sqlalchemy import event

import pytest
from sqlalchemy.exc import OperationalError
from scenario_support import _clone_scenario_database

from appointment_bot import therapy_goals as goals
from appointment_bot.client_admin import ClientAdminRepository, ClientListChangedError
from appointment_bot.config import settings
from appointment_bot.database_models import Client, BlockedUser, TherapyGoal, GoalReminderPreference
from appointment_bot.repositories import ClientRepository

ADMIN, CLIENT, OTHER, TECH_ADMIN = 909, 101, 102, 910


@pytest.fixture
def goal_db(tmp_path, monkeypatch, migrated_scenario_template):
    monkeypatch.setattr(settings, "ADMIN_IDS", [ADMIN, TECH_ADMIN])
    monkeypatch.setattr(settings, "NOTIFY_USER_ID", ADMIN)
    db = _clone_scenario_database(migrated_scenario_template, tmp_path / "goals.sqlite3")
    with db.get_session() as session:
        for user in (CLIENT, OTHER):
            ClientRepository(session).save(Client(chat_id=user, name="Synthetic client"))
    yield db
    db.engine.dispose()


def create(db, *, actor=CLIENT, client=CLIENT, admin=False):
    generation = goals.view(db, actor, client, admin=admin)[0]
    saved = goals.save(db, actor, client, generation=generation, goal_id=secrets.token_hex(16),
                       title="Синтетическая цель", description="PRIVATE_GOAL_TEXT <b>не разметка</b>", admin=admin)
    return generation, saved


def test_brief_is_bounded_current_generation_and_never_loads_descriptions(goal_db, monkeypatch):
    for kind in ("goals", "practices"):
        for number in range(3):
            monkeypatch.setattr(goals.time, "time", lambda n=number: 100 + n)
            generation = goals.view(goal_db, CLIENT, CLIENT, kind=kind)[0]
            goals.save(goal_db, CLIENT, CLIENT, kind=kind, generation=generation,
                       goal_id=secrets.token_hex(16), title=f"{kind} {number}", description="SECRET DESCRIPTION")
        model, _ = goals.models_for(kind)
        with goal_db.get_session() as session, session.begin():
            session.add(model(goal_id=secrets.token_hex(16), chat_id=CLIENT, generation="old",
                title="STALE TITLE", description="STALE TEXT", created_by=CLIENT, created_role="client",
                created_at=999, updated_by=CLIENT, updated_at=999, version="v"))
    create(goal_db, client=OTHER, actor=OTHER)
    statements = []

    def capture(_connection, _cursor, statement, _parameters, _context, _many):
        statements.append(statement)

    event.listen(goal_db.engine, "before_cursor_execute", capture)
    try:
        brief = goals.brief(goal_db, ADMIN, CLIENT)
    finally:
        event.remove(goal_db.engine, "before_cursor_execute", capture)
    assert brief == {kind: {"count": 3, "titles": (f"{kind} 2", f"{kind} 1")}
                     for kind in ("goals", "practices")}
    assert len(statements) == 3
    assert not any("description" in sql or "telegram_contact" in sql for sql in statements)
    assert all("LIMIT" in sql for sql in statements[1:])
    for actor in (CLIENT, TECH_ADMIN):
        with pytest.raises(goals.GoalRejected):
            goals.brief(goal_db, actor, CLIENT)


def test_both_can_edit_same_goal_original_author_is_preserved(goal_db):
    generation, goal = create(goal_db, actor=ADMIN, admin=True)
    assert goal.created_role == "therapist" and "PRIVATE" not in repr(goal)
    changed = goals.save(goal_db, CLIENT, CLIENT, generation=generation, goal_id=goal.goal_id,
        version=goal.version, title="Моя формулировка", description="Новый текст")
    assert changed.created_role == "therapist" and changed.version != goal.version
    with pytest.raises(goals.GoalRejected, match="уже изменена"):
        goals.save(goal_db, ADMIN, CLIENT, generation=generation, goal_id=goal.goal_id,
            version=goal.version, title="Устаревшее", description="Не должно затереть", admin=True)
    assert goals.view(goal_db, ADMIN, CLIENT, admin=True)[2][0].title == "Моя формулировка"
    own = create(goal_db)[1]
    assert own.created_role == "client"


@pytest.mark.parametrize("kind", ["goals", "practices"])
@pytest.mark.parametrize("by_therapist", [False, True])
def test_original_creation_timestamp_is_returned_and_never_replaced_on_edit(goal_db, monkeypatch, kind, by_therapist):
    now = [1_790_549_100]
    monkeypatch.setattr(goals, "time", SimpleNamespace(time=lambda: now[0]))
    generation = goals.view(goal_db, CLIENT, CLIENT, kind=kind)[0]
    saved = goals.save(goal_db, ADMIN if by_therapist else CLIENT, CLIENT, kind=kind, admin=by_therapist,
                       generation=generation, goal_id=secrets.token_hex(16), title="Название", description="Описание")
    assert saved.created_at == now[0]
    now[0] += 5 * 86400
    changed = goals.save(goal_db, CLIENT if by_therapist else ADMIN, CLIENT, kind=kind, admin=not by_therapist,
                         generation=generation, goal_id=saved.goal_id, version=saved.version,
                         title="Новое название", description="Новое описание")
    assert changed.created_at == saved.created_at
    assert changed.created_role == saved.created_role
    assert changed.version != saved.version
    assert goals.view(goal_db, CLIENT, CLIENT, kind=kind)[2][0].created_at == saved.created_at
    assert goals.view(goal_db, ADMIN, CLIENT, admin=True, kind=kind)[2][0].created_at == saved.created_at


@pytest.mark.parametrize("actor,client,admin", [(OTHER, CLIENT, False), (TECH_ADMIN, CLIENT, True),
    (CLIENT, CLIENT, True), (True, CLIENT, False), (CLIENT, True, False)])
def test_unauthorized_calls_fail_before_database(goal_db, monkeypatch, actor, client, admin):
    monkeypatch.setattr(goal_db, "get_session", Mock(side_effect=AssertionError("database accessed")))
    with pytest.raises(goals.GoalRejected):
        goals.view(goal_db, actor, client, admin=admin)
    with pytest.raises(goals.GoalRejected):
        goals.read_card(goal_db, actor, client, admin=admin, generation="a" * 32, goal_id="b" * 32, version="c" * 32)


def test_duplicate_create_and_foreign_id_never_overwrite(goal_db):
    generation, goal = create(goal_db)
    for client in (CLIENT, OTHER):
        own_generation = goals.view(goal_db, client, client)[0]
        with pytest.raises(goals.GoalRejected):
            goals.save(goal_db, client, client, generation=own_generation, goal_id=goal.goal_id,
                       title="Duplicate", description="Should not save")
    assert len(goals.view(goal_db, CLIENT, CLIENT)[2]) == 1
    assert goals.view(goal_db, OTHER, OTHER)[2] == ()
    with pytest.raises(goals.GoalRejected):
        goals.read_card(goal_db, OTHER, OTHER, generation=goals.view(goal_db, OTHER, OTHER)[0],
                        goal_id=goal.goal_id, version=goal.version)


@pytest.mark.parametrize("mode", ["self", "admin_one", "admin_all"])
def test_delete_profile_cleans_goals_and_preferences_and_old_generation(goal_db, mode):
    from appointment_bot.goal_reminders import read_preference, set_preference
    generation, goal = create(goal_db)
    pref = read_preference(goal_db, CLIENT)
    set_preference(goal_db, CLIENT, generation=generation, version=pref["version"], mask=0, minute=660)
    with goal_db.get_session() as session:
        if mode == "self":
            assert ClientRepository(session).delete_all_user_data(CLIENT)
        else:
            repository = ClientAdminRepository(session)
            repository.delete_confirmed(repository.snapshot(CLIENT if mode == "admin_one" else None))
    with goal_db.get_session() as session:
        assert session.query(TherapyGoal).filter_by(chat_id=CLIENT).count() == 0
        assert session.get(GoalReminderPreference, CLIENT) is None
        ClientRepository(session).save(Client(chat_id=CLIENT, name="Synthetic client"))
    with pytest.raises(goals.GoalRejected, match="Профиль изменился"):
        goals.save(goal_db, CLIENT, CLIENT, generation=generation, goal_id=secrets.token_hex(16), title="Old", description="Old")
    assert goals.view(goal_db, CLIENT, CLIENT)[2] == ()


@pytest.mark.parametrize("change", ["goal", "preference"])
def test_deletion_preview_invalidated_by_goal_or_setting_change(goal_db, change):
    generation, goal = create(goal_db)
    with goal_db.get_session() as session:
        snapshot = ClientAdminRepository(session).snapshot(CLIENT)
    if change == "goal":
        goals.save(goal_db, CLIENT, CLIENT, generation=generation, goal_id=goal.goal_id,
                   version=goal.version, title="Changed", description="Changed")
    else:
        from appointment_bot.goal_reminders import set_preference
        set_preference(goal_db, CLIENT, generation=generation, version=None, mask=1, minute=660)
    with goal_db.get_session() as session, pytest.raises(ClientListChangedError):
        ClientAdminRepository(session).delete_confirmed(snapshot)


def test_bounded_card_count_and_revoked_therapist_access(goal_db, monkeypatch):
    for _ in range(goals.MAX_GOALS):
        create(goal_db)
    with pytest.raises(goals.GoalRejected, match="до 20 целей"):
        create(goal_db)
    assert len(goals.view(goal_db, CLIENT, CLIENT)[2]) == goals.MAX_GOALS
    monkeypatch.setattr(settings, "NOTIFY_USER_ID", 0)
    with pytest.raises(goals.GoalRejected):
        goals.view(goal_db, ADMIN, CLIENT, admin=True)


def test_block_and_missing_profile_fail_closed_admin_can_still_manage(goal_db):
    generation, goal = create(goal_db)
    with goal_db.get_session() as session, session.begin():
        session.add(BlockedUser(chat_id=CLIENT, blocked_by=ADMIN))
    with pytest.raises(goals.GoalRejected):
        goals.view(goal_db, CLIENT, CLIENT)
    with pytest.raises(goals.GoalRejected):
        goals.read_card(goal_db, CLIENT, CLIENT, generation=generation, goal_id=goal.goal_id, version=goal.version)
    goals.remove(goal_db, ADMIN, CLIENT, admin=True, generation=generation, goal_id=goal.goal_id, version=goal.version)
    assert goals.view(goal_db, ADMIN, CLIENT, admin=True)[2] == ()
    with pytest.raises(goals.GoalRejected):
        goals.view(goal_db, 555, 555)


@pytest.mark.parametrize("value,title", [("", False), ("   ", True), ("x" * 81, True),
    ("x" * 2501, False), ("😀" * 41, True), ("bad\x00text", False), (None, False)])
def test_input_limits(value, title):
    with pytest.raises(goals.GoalRejected):
        goals.text_value(value, title=title)


def test_db_failure_is_not_empty_success_or_private_exception(goal_db, monkeypatch, caplog):
    monkeypatch.setattr(goal_db, "get_session", Mock(side_effect=OperationalError("PRIVATE_GOAL_TEXT", {}, Exception("SECRET"))))
    with pytest.raises(goals.GoalRejected) as error:
        goals.view(goal_db, CLIENT, CLIENT)
    assert "PRIVATE" not in str(error.value) + caplog.text and "SECRET" not in str(error.value) + caplog.text
    with pytest.raises(goals.GoalRejected) as error:
        goals.read_card(goal_db, CLIENT, CLIENT, generation="a" * 32, goal_id="b" * 32, version="c" * 32)
    assert "PRIVATE" not in str(error.value) + caplog.text and "SECRET" not in str(error.value) + caplog.text
