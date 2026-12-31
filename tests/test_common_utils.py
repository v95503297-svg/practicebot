# Файл: tests/test_common_utils.py
import pytest
from types import SimpleNamespace

from appointment_bot.handlers import common_utils, constants as c
# --- ИЗМЕНЕНО: импорт теперь начинается с имени пакета ---
from appointment_bot.handlers.common_utils import is_valid_telegram_username

@pytest.mark.parametrize("username, expected", [
    ("valid_user", True),
    ("user_123", True),
    ("short", True),
    ("_leading_underscore", False),
    ("trailing_underscore_", False),
    ("invalid-char", False),
    ("a" * 33, False), # Длиннее 32 символов
])
def test_is_valid_telegram_username(username, expected):
    """Проверяет валидацию юзернейма Telegram."""
    assert is_valid_telegram_username(username) == expected


def test_user_data_keys_have_an_explicit_non_overlapping_lifecycle():
    """New dialog keys require an explicit cleanup/preservation decision."""
    declared = {value for name, value in vars(c).items() if name.startswith('UD_')}
    categories = (c.CONVERSATION_KEYS, c.PROFILE_KEYS, c.SESSION_KEYS)
    combined = [key for group in categories for key in group]
    assert len(combined) == len(set(combined)), 'Lifecycle categories must not overlap'
    assert declared == set(combined) - {'broadcast_message'}
    assert set(c.ADMIN_WORKSPACE_KEYS) <= set(c.CONVERSATION_KEYS)
    # Menu markers are intentionally not part of an inline workspace reset.
    assert {c.UD_ADMIN_ACTION, c.UD_ADMIN_SECTION, c.UD_ADMIN_PARENT_MENU}.isdisjoint(
        c.ADMIN_WORKSPACE_KEYS,
    )


@pytest.mark.parametrize('full_clear', [False, True])
def test_menu_reset_clears_all_drafts_but_keeps_session_and_unknown_data(full_clear):
    keys = (*c.CONVERSATION_KEYS, *c.PROFILE_KEYS, *c.SESSION_KEYS, 'extension_state')
    data = {key: object() for key in keys}
    preserved = (*c.SESSION_KEYS, 'extension_state', *(() if full_clear else c.PROFILE_KEYS))
    expected = {key: data[key] for key in preserved}
    context = SimpleNamespace(user_data=data)
    for _ in range(2):
        common_utils.clear_user_conversation_data(context, full_clear=full_clear)
        assert context.user_data is data
        assert data == expected


def test_admin_workspace_reset_preserves_other_dialogs_and_parent_navigation():
    keys = (*c.CONVERSATION_KEYS, *c.PROFILE_KEYS, *c.SESSION_KEYS, 'admin_extension')
    data = {key: object() for key in keys}
    expected = {key: value for key, value in data.items() if key not in c.ADMIN_WORKSPACE_KEYS}
    context = SimpleNamespace(user_data=data)
    for _ in range(2):
        common_utils.clear_admin_workspace_data(context)
        assert context.user_data is data
        assert data == expected


@pytest.mark.parametrize('context', [SimpleNamespace(), SimpleNamespace(user_data=None)])
def test_resets_tolerate_missing_user_data(context):
    common_utils.clear_admin_workspace_data(context)
    common_utils.clear_user_conversation_data(context)
    common_utils.clear_user_conversation_data(context, full_clear=True)


def test_legacy_list_exit_uses_the_same_workspace_reset():
    from appointment_bot.handlers.admin_clients_handlers import _clear_admin_view

    data = {key: object() for key in c.ADMIN_WORKSPACE_KEYS}
    data[c.UD_ADMIN_SECTION] = 'clients'
    _clear_admin_view(SimpleNamespace(user_data=data))
    assert data == {c.UD_ADMIN_SECTION: 'clients'}
