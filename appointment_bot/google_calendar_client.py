"""OAuth, HTTP transport and error mapping for Google Calendar."""

import asyncio
import logging
import random
import time
from typing import Any, NoReturn, Optional
from urllib.parse import quote

import httpx
from google.auth.transport.requests import Request
from google.oauth2 import service_account

from .config import SERVICE_ACCOUNT_FILE_PATH, settings
from .runtime_metrics import observe


logger = logging.getLogger(__name__)

MAX_HTTP_ATTEMPTS = 3
HTTP_TIMEOUT = httpx.Timeout(15.0, connect=5.0)
HTTP_LIMITS = httpx.Limits(max_connections=20, max_keepalive_connections=10)
RETRYABLE_HTTP_METHODS = frozenset({"get", "head", "options"})
GOOGLE_CALENDAR_SCOPES = (
    "https://www.googleapis.com/auth/calendar.events",
)

CREDENTIALS: Optional[service_account.Credentials] = None
_HTTP_CLIENT: Optional[httpx.AsyncClient] = None
_TOKEN_REFRESH_LOCK = asyncio.Lock()
_TOKEN_REFRESH_TASK: asyncio.Task[str] | None = None


class CalendarServiceError(RuntimeError):
    """Базовая ошибка работы с Google Calendar."""


class CalendarUnavailableError(CalendarServiceError):
    """Календарь временно недоступен или отклонил запрос."""


class CalendarWriteUncertainError(CalendarUnavailableError):
    """Calendar мог применить изменение, но подтвердить результат не удалось."""


class CalendarConflictError(CalendarServiceError):
    """Событие изменилось после того, как пользователь увидел его в боте."""


def initialize_credentials() -> service_account.Credentials:
    """Загружает Google-ключ при запуске приложения или первом API-запросе."""
    global CREDENTIALS
    if CREDENTIALS is not None:
        return CREDENTIALS
    if not SERVICE_ACCOUNT_FILE_PATH.is_file():
        raise CalendarUnavailableError(
            "Файл сервисного аккаунта не найден."
        )
    try:
        CREDENTIALS = service_account.Credentials.from_service_account_file(
            SERVICE_ACCOUNT_FILE_PATH,
            scopes=GOOGLE_CALENDAR_SCOPES,
        )
        logger.info("Учетные данные Google успешно загружены.")
        return CREDENTIALS
    except Exception as e:
        logger.critical("Ошибка загрузки учетных данных Google: error_type=%s", type(e).__name__)
        raise CalendarUnavailableError(
            "Не удалось загрузить учетные данные Google Calendar."
        ) from None


def initialize_http_client() -> httpx.AsyncClient:
    """Создаёт один HTTP-клиент для всех запросов Google Calendar."""
    global _HTTP_CLIENT
    if _HTTP_CLIENT is None or _HTTP_CLIENT.is_closed:
        _HTTP_CLIENT = httpx.AsyncClient(
            timeout=HTTP_TIMEOUT,
            limits=HTTP_LIMITS,
        )
    return _HTTP_CLIENT


def get_http_client() -> httpx.AsyncClient:
    """Возвращает общий клиент, лениво создавая его при первом запросе."""
    return initialize_http_client()


async def close_http_client() -> None:
    """Закрывает общий HTTP-клиент при остановке приложения."""
    global _HTTP_CLIENT
    client = _HTTP_CLIENT
    _HTTP_CLIENT = None
    if client is not None and not client.is_closed:
        await client.aclose()


def events_url(event_id: str | None = None) -> str:
    """Строит URL коллекции событий или одного события рабочего календаря."""
    calendar_id = quote(settings.CALENDAR_ID, safe="")
    base_url = f"https://www.googleapis.com/calendar/v3/calendars/{calendar_id}/events"
    return f"{base_url}/{quote(event_id, safe='')}" if event_id else base_url


def raise_calendar_error(
    operation: str,
    error: httpx.HTTPError,
    conflict_statuses: frozenset[int] = frozenset({409, 410, 412}),
) -> NoReturn:
    """Преобразует транспортную ошибку в исключение уровня Calendar-сервиса."""
    status_code = (
        error.response.status_code
        if isinstance(error, httpx.HTTPStatusError)
        else None
    )
    logger.error(
        "Ошибка Google Calendar при операции '%s': status=%s error_type=%s",
        operation,
        status_code or "нет ответа",
        type(error).__name__,
    )
    # HTTP exceptions contain full request URLs (including Calendar/client IDs)
    # and may include provider response bodies. Keep these out of downstream
    # logger.exception calls too, without changing domain error classification.
    if status_code in conflict_statuses:
        raise CalendarConflictError(
            "Событие было изменено другим пользователем. Обновите список и попробуйте снова."
        ) from None
    raise CalendarUnavailableError("Google Calendar временно недоступен.") from None


def _is_retryable_response(response: httpx.Response) -> bool:
    if response.status_code in {429, 500, 502, 503, 504}:
        return True
    if response.status_code == 403:
        response_text = response.text
        return (
            "rateLimitExceeded" in response_text
            or "userRateLimitExceeded" in response_text
        )
    return False


async def request_with_retry(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    **kwargs: Any,
) -> httpx.Response:
    """Повторяет только безопасные запросы чтения при временных ошибках."""
    normalized_method = method.lower()
    request_method = getattr(client, normalized_method)
    max_attempts = (
        MAX_HTTP_ATTEMPTS
        if normalized_method in RETRYABLE_HTTP_METHODS
        else 1
    )
    last_error: httpx.RequestError | None = None

    for attempt in range(max_attempts):
        try:
            started = time.monotonic()
            try:
                response = await request_method(url, **kwargs)
            finally:
                observe("calendar_read" if normalized_method in RETRYABLE_HTTP_METHODS else "calendar_write",
                        time.monotonic() - started)
            if not _is_retryable_response(response) or attempt == max_attempts - 1:
                return response
        except httpx.RequestError as e:
            last_error = e
            if attempt == max_attempts - 1:
                raise

        delay = min(0.5 * (2 ** attempt) + random.uniform(0, 0.25), 4.0)
        logger.warning(
            "Временная ошибка Google Calendar, повтор %s/%s через %.2f с.",
            attempt + 2,
            max_attempts,
            delay,
        )
        await asyncio.sleep(delay)

    if last_error:
        raise last_error
    raise CalendarUnavailableError("Не удалось выполнить запрос к Google Calendar.")


def is_uncertain_write_error(error: httpx.HTTPError) -> bool:
    """Определяет ошибки, при которых сервер мог успеть применить изменение."""
    if isinstance(error, httpx.RequestError):
        return True
    return (
        isinstance(error, httpx.HTTPStatusError)
        and error.response.status_code >= 500
    )


def raise_uncertain_write(operation: str, error: httpx.HTTPError) -> NoReturn:
    """Сообщает, что результат записи нельзя безопасно определить."""
    logger.error(
        "Не удалось подтвердить результат операции Google Calendar '%s': error_type=%s.",
        operation,
        type(error).__name__,
    )
    raise CalendarWriteUncertainError(
        "Google Calendar мог применить изменение, но результат не удалось подтвердить."
    ) from None


async def get_valid_token() -> str:
    """Проверяет токен доступа и асинхронно обновляет его при необходимости."""
    global _TOKEN_REFRESH_TASK
    if CREDENTIALS and CREDENTIALS.valid and CREDENTIALS.token:
        return CREDENTIALS.token

    task = _TOKEN_REFRESH_TASK
    if task is None or task.done():
        task = asyncio.create_task(_refresh_valid_token(), name="google-calendar-token-refresh")
        _TOKEN_REFRESH_TASK = task
        task.add_done_callback(_token_refresh_done)
    return await asyncio.shield(task)


def _token_refresh_done(task: asyncio.Task[str]) -> None:
    global _TOKEN_REFRESH_TASK
    if _TOKEN_REFRESH_TASK is task:
        _TOKEN_REFRESH_TASK = None
    if not task.cancelled():
        # All waiters may have timed out. Retrieve even an unobserved failure
        # without logging provider exception contents or leaving a Task warning.
        task.exception()


async def _refresh_valid_token() -> str:
    """The shared task owns the lock until initialization and refresh finish."""
    global CREDENTIALS
    async with _TOKEN_REFRESH_LOCK:
        if CREDENTIALS is None:
            CREDENTIALS = await asyncio.to_thread(initialize_credentials)
        if not CREDENTIALS.valid:
            logger.info("Токен Google API истек или отсутствует, обновляем...")
            try:
                await asyncio.to_thread(CREDENTIALS.refresh, Request())
                logger.info("Токен успешно обновлен.")
            except Exception as e:
                logger.error("Не удалось обновить токен: error_type=%s", type(e).__name__)
                raise CalendarUnavailableError(
                    "Не удалось обновить доступ к Google Calendar."
                ) from None

        if not CREDENTIALS.token:
            raise CalendarUnavailableError("Google не вернул токен доступа.")
        return CREDENTIALS.token
