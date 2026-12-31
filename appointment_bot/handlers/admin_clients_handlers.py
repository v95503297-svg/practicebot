"""Просмотр и подтверждённое удаление клиентов администратором в личном чате."""

import logging
import re
import hmac
import secrets
import time

from dependency_injector.wiring import Provide, inject
from sqlalchemy.exc import SQLAlchemyError
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, LinkPreviewOptions, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import ContextTypes

from ..config import settings
from ..client_search import normalize_name_query
from ..containers import Container
from ..database import Client, Database
from ..access_control import UserAccessRepository
from ..repositories import ClientRepository, DatabaseOperationError
from ..backups import BackupError
from ..client_admin import ClientAdminRepository, ClientDeletionBusyError, ClientListChangedError
from . import constants as c
from .common_utils import answer_callback_safely, clear_admin_workspace_data

logger = logging.getLogger(__name__)
CLIENTS_PAGE_SIZE = 5
CLIENTS_CALLBACK_PATTERN = (
    r"^admin_clients:(?:(?:page|manage|archive):[0-9]{1,9}|close|delete:[0-9a-f]{16}:-?[0-9]{1,19}"
    r"|(?:purge|next|confirm|cancel):[0-9a-f]{16}|search|archive_search"
    r"|search_(?:page|manage):[0-9a-f]{16}:[0-9]{1,9})$"
)
_CONFIRM_TTL = 300
_USAGE = "Использование: /clients или /clients НОМЕР_СТРАНИЦЫ (например, /clients 2)."


def _short_field(value, limit: int, empty: str) -> str:
    # Клиентские строки не интерпретируются как HTML/Markdown или новые строки карточки.
    value = " ".join(str(value or "").split())
    return (value[:limit - 1] + "…" if len(value) > limit else value) or empty


def _load_page(
        db: Database, page: int, context, *, manage: bool = False, name_query: str | None = None,
        archived: bool = False,
) -> tuple[str, InlineKeyboardMarkup]:
    if archived:
        manage = False
    if name_query is not None:
        name_query = normalize_name_query(name_query)
    search = context.user_data.get(c.UD_ADMIN_CLIENT_SEARCH)
    search_token = (
        search["token"] if isinstance(search, dict) and search.get("query") == name_query
        and search.get("archived", False) == archived
        and isinstance(search.get("token"), str) else secrets.token_hex(8)
    ) if name_query is not None else None
    session = db.get_session()
    try:
        total, page, clients = ClientRepository(session).get_clients_page(
            page, CLIENTS_PAGE_SIZE, **({"name_query": name_query} if name_query is not None else {}),
            **({"archived": True} if archived else {}),
        )
        blocked_ids = (
            UserAccessRepository(session).blocked_ids([client.chat_id for client in clients])
            if clients else set()
        )
        can_purge = manage and name_query is None and bool(total)
        if manage and name_query is None and not total:
            # With every profile archived, full-base deletion must remain
            # reachable. Only this empty management view needs an extra lookup.
            try:
                can_purge = session.query(Client.chat_id).first() is not None
            except SQLAlchemyError:
                raise DatabaseOperationError("Не удалось проверить наличие клиентов в базе.") from None
        if archived:
            lines = [f"📁 Архив клиентов — всего: {total}", "",
                     "Без встреч и новых записей 2 месяца — автоархив раз в неделю. "
                     "Будущие встречи и регулярное расписание защищены.\n"
                     "Новая запись автоматически вернёт клиента в активные. "
                     "Напоминания и доступ к боту сохраняются.", ""]
        elif manage:
            lines = [f"⚙️ Удаление и блокировка · активных клиентов: {total}", "",
                     "Кнопка с корзиной и именем — удалить профиль; соседняя — изменить доступ к боту. "
                     "Оба действия требуют подтверждения.", ""]
        else:
            lines = [f"👥 Активные клиенты — всего: {total}", ""]
        if name_query is not None:
            lines[:1] = [
                f"🔎 Найдено клиентов: {total} · {'Архив' if archived else 'Активные'}" + (" · Управление" if manage else ""),
                f"Имя содержит: «{name_query}»",
            ]
        pages = max(1, (total + CLIENTS_PAGE_SIZE - 1) // CLIENTS_PAGE_SIZE)
        lines.append(f"Страница {page + 1} из {pages}" if total else (
            "Совпадений нет. Попробуйте другое имя или его часть." if name_query is not None
            else "В архиве пока нет клиентов." if archived else "В активном списке пока нет клиентов."
        ))
        visible_clients = {
            str(client.chat_id): (client.chat_id, client.name, client.telegram_contact, client.reminder_hours)
            for client in clients
        }
    finally:
        # Сессия не удерживается, пока Telegram доставляет сообщение.
        session.close()
    # Просмотр не выдаёт токены удаления и отменяет прежние подтверждения.
    _clear_admin_view(context)
    if name_query is not None:
        context.user_data[c.UD_ADMIN_CLIENT_SEARCH] = {
            "token": search_token, "query": name_query, "page": page, "manage": manage, "archived": archived,
        }
    elif archived:
        # Preserve the area for the next typed name, including an empty archive.
        context.user_data[c.UD_ADMIN_CLIENT_SEARCH] = {"archived": True}
    route = "archive" if archived and name_query is None else "manage" if manage else "page"
    def page_callback(mode, target_page):
        return (
            f"admin_clients:search_{mode}:{search_token}:{target_page}" if name_query is not None
            else f"admin_clients:{mode}:{target_page}"
        )
    keyboard = []
    if not manage and visible_clients:
        token = secrets.token_hex(8)
        context.user_data[c.UD_ADMIN_BOOKING_VIEW] = {
            "token": token, "expires": time.monotonic() + _CONFIRM_TTL,
            "page": page, "name_query": name_query, "archived": archived,
            "clients": {key: dict(zip(
                ("chat_id", "name", "telegram_contact", "reminder_hours"), client,
            )) for key, client in visible_clients.items()},
        }
        context.user_data[c.UD_ADMIN_CLIENT_CARD_VIEW] = {
            **context.user_data[c.UD_ADMIN_BOOKING_VIEW], "token": secrets.token_hex(8), "archived": archived,
        }
        card_token = context.user_data[c.UD_ADMIN_CLIENT_CARD_VIEW]["token"]
        lines.extend(["", "Выберите клиента: записи, контакты и другие сведения — в карточке."])
        if blocked_ids:
            lines.append("⛔ — доступ к боту заблокирован.")
        for index, (chat_id, client) in enumerate(visible_clients.items(), start=page * CLIENTS_PAGE_SIZE + 1):
            keyboard.append([InlineKeyboardButton(
                f"{'⛔' if client[0] in blocked_ids else '👤'} {index}. {_short_field(client[1], 40, 'Без имени')}",
                callback_data=f"admin_card:open:{card_token}:{chat_id}",
            )])
    if manage:
        token = secrets.token_hex(8)
        context.user_data[c.UD_ADMIN_CLIENTS_VIEW] = {
            "token": token, "expires": time.monotonic() + _CONFIRM_TTL,
            "page": page, "clients": visible_clients, "manage": True,
            **({"name_query": name_query} if name_query is not None else {}),
        }
        for index, (chat_id, client) in enumerate(visible_clients.items(), start=page * CLIENTS_PAGE_SIZE + 1):
            keyboard.append([InlineKeyboardButton(
                f"🗑 {index}. {_short_field(client[1], 28, 'Без имени')}",
                callback_data=f"admin_clients:delete:{token}:{chat_id}",
            )])
            if client[0] not in settings.ADMIN_IDS:
                blocked = client[0] in blocked_ids
                keyboard[-1].append(InlineKeyboardButton(
                    "🔓 Разблокировать" if blocked else "⛔ Заблокировать",
                    callback_data=f"admin_access:{'unblock' if blocked else 'block'}:{chat_id}",
                ))
    navigation = []
    if page > 0:
        navigation.append(InlineKeyboardButton("⬅️ Предыдущие", callback_data=page_callback(route, page - 1)))
    if page + 1 < pages:
        navigation.append(InlineKeyboardButton("Следующие ➡️", callback_data=page_callback(route, page + 1)))
    if navigation:
        keyboard.append(navigation)
    if can_purge:
        keyboard.append([InlineKeyboardButton("⚠️ Удалить все профили", callback_data=f"admin_clients:purge:{token}")])
    if name_query is not None:
        # Keep the selected filter when switching modes; the parent section owns
        # unfiltered view/manage/search entry points.
        if not archived:
            keyboard.append([InlineKeyboardButton(
                "👁 Посмотреть найденных" if manage else "⚙️ Удалить или заблокировать",
                callback_data=page_callback('page' if manage else 'manage', page),
            )])
        keyboard.append([InlineKeyboardButton(
            "📁 Весь архив" if archived else "👥 Все активные клиенты",
            callback_data="admin_clients:archive:0" if archived else "admin_clients:page:0",
        )])
    if archived:
        keyboard.append([InlineKeyboardButton("🔎 Поиск в архиве", callback_data="admin_clients:archive_search")])
    keyboard.append([InlineKeyboardButton("⬅️ Клиентская база", callback_data="admin_panel:clients")])
    return "\n".join(lines), InlineKeyboardMarkup(keyboard)


@inject
async def list_clients(
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        db: Database = Provide[Container.db],
        *, manage: bool = False, name_query: str | None = None,
        archived: bool = False,
) -> None:
    user, chat, query = update.effective_user, update.effective_chat, update.callback_query
    if not user:
        return
    denial = None
    if user.id not in settings.ADMIN_IDS:
        denial = "У вас нет прав для выполнения этой команды."
    elif not chat or chat.type != "private" or chat.id != user.id:
        denial = "Список клиентов доступен только в личном чате с ботом. Отправьте там /clients."
    if denial:
        if query:
            await query.answer(denial, show_alert=True)
        elif update.message:
            await update.message.reply_text(denial)
        return

    if name_query is not None:
        try:
            name_query = normalize_name_query(name_query)
        except ValueError:
            if query:
                await query.answer("Введите имя заново через поиск.", show_alert=True)
            elif update.message:
                await update.message.reply_text("Введите непустое имя или его часть — до 100 символов.")
            return

    if query:
        if not query.message or not re.fullmatch(CLIENTS_CALLBACK_PATTERN, query.data or ""):
            await query.answer("Откройте список заново командой /clients.", show_alert=True)
            return
        await answer_callback_safely(query)
        if query.data == "admin_clients:close":
            _clear_admin_view(context)
            await _edit_list(query, "Список клиентов закрыт.", None)
            return
        if query.data in {"admin_clients:search", "admin_clients:archive_search"}:
            from .admin_panel_handlers import start_client_search
            await start_client_search(update, context,
                                      **({"archived": True} if query.data == "admin_clients:archive_search" else {}))
            return
        if query.data.startswith(("admin_clients:search_page:", "admin_clients:search_manage:")):
            _, route, token, raw_page = query.data.split(":")
            search = context.user_data.get(c.UD_ADMIN_CLIENT_SEARCH)
            if (not isinstance(search, dict) or not isinstance(search.get("token"), str)
                    or not hmac.compare_digest(search["token"], token)
                    or not isinstance(search.get("query"), str)):
                _clear_admin_view(context)
                await _edit_list(query, "Этот поиск устарел. Нажмите «Поиск по имени» и введите имя заново.", None)
                return
            name_query = search["query"]
            archived = search.get("archived") is True
            if archived and route == "search_manage":
                await _edit_list(query, "Действия с архивным клиентом доступны в его карточке. Откройте архив заново.", None)
                return
            manage, page = route == "search_manage", int(raw_page)
        elif query.data.startswith(("admin_clients:page:", "admin_clients:manage:", "admin_clients:archive:")):
            name_query = None
            archived = query.data.startswith("admin_clients:archive:")
            manage = query.data.startswith("admin_clients:manage:")
            page = int(query.data.rsplit(":", 1)[1])
        else:
            await _handle_delete_action(update, context, db)
            return
    else:
        if not update.message:
            return
        args = [] if name_query is not None else (context.args or [])
        if len(args) > 1 or (args and not re.fullmatch(r"[1-9][0-9]{0,8}", args[0])):
            await update.message.reply_text(_USAGE)
            return
        page = int(args[0]) - 1 if args else 0

    try:
        text, keyboard = _load_page(db, page, context, manage=manage, name_query=name_query,
                                    **({"archived": True} if archived else {}))
    except DatabaseOperationError:
        _clear_admin_view(context)
        logger.exception("Не удалось показать администратору список клиентов.")
        text, keyboard = "Не удалось прочитать базу клиентов. Попробуйте /clients немного позже.", None
    if query:
        await _edit_list(query, text, keyboard)
    else:
        await update.message.reply_text(
            text, reply_markup=keyboard, parse_mode=None,
            link_preview_options=LinkPreviewOptions(is_disabled=True), protect_content=True,
        )


async def _edit_list(query, text: str, keyboard: InlineKeyboardMarkup | None) -> None:
    try:
        await query.edit_message_text(
            text, reply_markup=keyboard, parse_mode=None,
            link_preview_options=LinkPreviewOptions(is_disabled=True),
        )
    except BadRequest as error:
        if "message is not modified" not in str(error).lower():
            raise


def _clear_admin_view(context) -> None:
    # A previously sent list button may leave another admin dialog directly.
    # Its hidden confirmations must not remain usable after the list replaces it.
    clear_admin_workspace_data(context)


def _valid_confirmation(state, token: str) -> bool:
    return bool(
        isinstance(state, dict) and isinstance(state.get("token"), str)
        and hmac.compare_digest(state["token"], token)
        and state.get("expires", 0) > time.monotonic()
    )


async def _show_delete_confirmation(query, context, pending: dict) -> None:
    token = secrets.token_hex(8)
    pending.update(token=token, expires=time.monotonic() + _CONFIRM_TTL)
    context.user_data[c.UD_ADMIN_CLIENT_DELETE] = pending
    snapshot = pending["snapshot"]
    if snapshot.target_chat_id is None:
        title = f"⚠️ Удалить всех клиентов из базы ({snapshot.count})?"
        if pending["ready"]:
            title = f"Последнее подтверждение: удалить всех клиентов ({snapshot.count})?"
        title += "\nВключая активных клиентов и всех клиентов в архиве."
    else:
        title = f"Удалить клиента из базы?\n\n{pending['name']}\nID: {snapshot.target_chat_id}"
    text = (
        title + "\n\nУдалятся профили, цели, практики, видеоссылки, настройки, регулярные правила и служебные данные. "
        "Встречи в Google Calendar останутся; автопродление прекратится.\n\n"
        "Перед удалением создаётся резерв. Сервер, история рассылок, старые копии и блокировки сохранятся. "
        "Без блокировки возможна новая регистрация."
    )
    action = "confirm" if pending["ready"] else "next"
    label = "Да, удалить клиента" if snapshot.target_chat_id is not None else (
        f"Да, удалить всех ({snapshot.count})" if pending["ready"] else "Продолжить очистку"
    )
    await _edit_list(query, text, InlineKeyboardMarkup([
        [InlineKeyboardButton("Нет, вернуться к списку", callback_data=f"admin_clients:cancel:{token}")],
        [InlineKeyboardButton(label, callback_data=f"admin_clients:{action}:{token}")],
    ]))


async def _handle_delete_action(update, context, db) -> None:
    query = update.callback_query
    _, action, token, *arguments = query.data.split(":")
    try:
        if action in {"delete", "purge"}:
            view = context.user_data.get(c.UD_ADMIN_CLIENTS_VIEW)
            if not _valid_confirmation(view, token) or not view.get("manage"):
                raise ClientListChangedError()
            # A filtered result must never authorize clearing the entire database.
            if action == "purge" and view.get("name_query") is not None:
                raise ClientListChangedError()
            client = view["clients"].get(arguments[0]) if action == "delete" else None
            if action == "delete" and client is None:
                raise ClientListChangedError()
            session = db.get_session()
            try:
                if client:
                    current = ClientRepository(session).get_by_id(client[0])
                    if current is None or (current.chat_id, current.name, current.telegram_contact, current.reminder_hours) != client:
                        raise ClientListChangedError()
                snapshot = ClientAdminRepository(session).snapshot(client[0] if client else None)
            finally:
                session.close()
            if not snapshot.count:
                raise ClientListChangedError()
            _clear_admin_view(context)
            await _show_delete_confirmation(query, context, {
                "snapshot": snapshot, "page": view["page"], "ready": client is not None,
                "name_query": view.get("name_query"),
                "name": _short_field(client[1], 80, "Без имени") if client else "",
            })
            return

        pending = context.user_data.get(c.UD_ADMIN_CLIENT_DELETE)
        if not _valid_confirmation(pending, token):
            raise ClientListChangedError()
        context.user_data.pop(c.UD_ADMIN_CLIENT_DELETE, None)
        if action == "cancel":
            text, keyboard = _load_page(db, pending["page"], context, manage=True, name_query=pending.get("name_query"))
            await _edit_list(query, "Удаление отменено.\n\n" + text, keyboard)
            return
        if action == "next" and not pending["ready"]:
            pending["ready"] = True
            await _show_delete_confirmation(query, context, pending)
            return
        if action != "confirm" or not pending["ready"]:
            raise ClientListChangedError()
        scheduler = context.bot_data.get("scheduler_service")
        broadcast = context.bot_data.get("broadcast_service")
        if scheduler is None:
            raise ClientDeletionBusyError()
        try:
            await _edit_list(query, "Создаю резервную копию и проверяю данные перед удалением…", None)
        except TelegramError:
            # Progress is optional; the confirmed operation still requires the
            # scheduler's verified backup and snapshot checks before deletion.
            pass
        result = await scheduler.delete_client_profiles(pending["snapshot"], broadcast)
    except ClientListChangedError:
        _clear_admin_view(context)
        await _edit_list(query, "Список или подтверждение устарели. Данные не удалены. Откройте /clients заново.", None)
        return
    except ClientDeletionBusyError:
        _clear_admin_view(context)
        await _edit_list(query, "Удаление не начато: выполняется фоновая операция или активна рассылка. "
                         "Дождитесь её завершения (рассылку можно отменить через /broadcast_cancel) и повторите /clients.", None)
        return
    except (BackupError, OSError):
        logger.exception("Не удалось создать резервную копию перед удалением клиентов.")
        _clear_admin_view(context)
        await _edit_list(query, "Резервная копия не создана или не прошла проверку. Данные не удалены. Попробуйте позднее.", None)
        return
    except DatabaseOperationError:
        logger.exception("Не удалось удалить клиентские данные.")
        _clear_admin_view(context)
        await _edit_list(query, "Не удалось безопасно выполнить удаление. Изменения базы не сохранены. Повторите /clients позднее.", None)
        return

    # После commit не повторяем удаление даже при ошибке доставки результата.
    for user_data in list(context.application.user_data.values()):
        user_data.pop(c.UD_ADMIN_CLIENTS_VIEW, None)
        user_data.pop(c.UD_ADMIN_CLIENT_DELETE, None)
        user_data.pop(c.UD_ADMIN_CLIENT_SEARCH, None)
    for chat_id in result.chat_ids:
        user_data = context.application.user_data.get(chat_id)
        if user_data is not None:
            user_data.clear()
        context.application.drop_user_data(chat_id)
    _clear_admin_view(context)
    logger.info("Администратор %s удалил клиентов: %s. Резервная копия: %s.",
                update.effective_user.id, len(result.chat_ids), result.backup_path.name)
    success = (
        f"✅ Удалено клиентов: {len(result.chat_ids)}. Встречи в календаре сохранены.\n"
        f"Копия для восстановления на сервере: {result.backup_path.name}\n\n"
    )
    try:
        text, keyboard = _load_page(db, pending["page"], context, manage=True, name_query=pending.get("name_query"))
    except DatabaseOperationError:
        text, keyboard = "Обновить список можно командой /clients.", None
    await _edit_list(query, success + text, keyboard)
