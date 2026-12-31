"""Совместимый фасад обработчиков профиля пользователя.

Новая реализация разделена по сценариям, а этот модуль сохраняет прежние
импорты для внешнего кода и старых обработчиков.
"""

from .profile_deletion_handlers import handle_delete_confirmation
from .profile_edit_handlers import _display_user_info_menu, handle_edit_info_menu_choice
from .profile_registration_handlers import handle_name, handle_tg_username_input

__all__ = [
    "_display_user_info_menu",
    "handle_delete_confirmation",
    "handle_edit_info_menu_choice",
    "handle_name",
    "handle_tg_username_input",
]
