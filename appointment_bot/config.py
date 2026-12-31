import logging
import os
import pytz
import shutil
from typing import Annotated, List, Optional, Any
from pydantic import ConfigDict
from pydantic import BaseModel, AliasChoices, Field, ValidationError, field_validator
from pathlib import Path
from dotenv import dotenv_values
import json
from .heartbeat_urls import normalize_heartbeat_url
from .practice import runtime_values, _TEST, SetupError

# Определяем корневую директорию проекта на основе расположения этого файла
PROJECT_ROOT = Path(__file__).parent.parent
class Settings(BaseModel):
    """
    Класс для управления конфигурацией через Pydantic.
    Проверяет только переданные значения. Источники читает явный initialize().
    """
    model_config = ConfigDict(
        env_file=None,
        env_file_encoding='utf-8',
        extra='ignore',
        hide_input_in_errors=True,
    )

    @field_validator("ADMIN_IDS", "STATISTICS_EXCLUDED_CHAT_IDS", mode="before")
    @classmethod
    def parse_lists(cls, value):
        return json.loads(value) if isinstance(value, str) else value

    # --- Обязательные переменные: бот не запустится, если не заполнены настройки ---
    TELEGRAM_TOKEN: str
    CALENDAR_ID: str
    ADMIN_IDS: List[int]
    NOTIFY_USER_ID: int
    BOT_CONTACT_TG_USERNAME: str

    # --- Необязательные переменные (со значениями по умолчанию) ---
    STATISTICS_EXCLUDED_CHAT_IDS: List[Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]] = Field(
        default_factory=list, max_length=100,
    )
    GOOGLE_SERVICE_ACCOUNT_FILE: str = Field(
        default="service_account.json",
        validation_alias=AliasChoices("GOOGLE_SERVICE_ACCOUNT_FILE", "SERVICE_ACCOUNT_FILE")
    )
    BOT_CONTACT_NAME: str = "Терапевт"
    DB_FILE_NAME: str = "clients.db"
    BACKUP_DIRECTORY: str = "data/backups"
    BACKUP_ENABLED: bool = True
    BACKUP_ON_STARTUP: bool = True
    BACKUP_RETENTION_DAYS: int = Field(default=30, ge=1, le=3650)
    BACKUP_HOUR: int = Field(default=3, ge=0, le=23)
    BACKUP_MINUTE: int = Field(default=15, ge=0, le=59)
    BACKUP_REMOTE_ENABLED: bool = False
    BACKUP_REMOTE_DESTINATION: Optional[str] = None
    BACKUP_REMOTE_TIMEOUT_SECONDS: int = Field(default=300, ge=10, le=3600)
    BACKUP_REMOTE_MAX_ATTEMPTS: int = Field(default=3, ge=1, le=10)
    RCLONE_EXECUTABLE: str = "rclone"
    RCLONE_CONFIG_FILE: Optional[str] = None
    MONITORING_ENABLED: bool = True
    # Docker accepts health evidence for 600s and heartbeat evidence for 660s.
    # Keep at least two scheduled checks inside those fixed operational windows;
    # slower monitoring must be a separately coordinated policy change.
    MONITORING_INTERVAL_SECONDS: int = Field(default=300, ge=60, le=300)
    MONITORING_NOTIFY_ADMIN: bool = True
    ERROR_NOTIFICATION_COOLDOWN_SECONDS: int = Field(default=900, ge=60, le=86400)
    HEALTH_STATUS_FILE: str = "data/health.json"
    EXTERNAL_HEARTBEAT_URL: Optional[str] = None
    EXTERNAL_HEARTBEAT_FAILURE_URL: Optional[str] = None

    @field_validator("EXTERNAL_HEARTBEAT_URL", "EXTERNAL_HEARTBEAT_FAILURE_URL", mode="before")
    @classmethod
    def validate_heartbeat_url(cls, value):
        return normalize_heartbeat_url(value)

    DEFAULT_TIMEZONE_STR: str = 'Europe/Moscow'
    FREE_SLOT_SUMMARY: str = 'Свободно'
    ALLOW_REMOTE_TERMINATE: bool = False
    BROADCAST_DELAY_SECONDS: float = Field(default=0.05, ge=0.03, le=10)
    BROADCAST_MAX_ATTEMPTS: int = Field(default=3, ge=1, le=10)
    RECURRING_BOOKING_INTERVAL_MINUTES: int = Field(default=15, ge=5, le=1440)

    # --- Необязательные переменные, которые могут отсутствовать ---
    BOT_CONTACT_BUTTON_TEXT: Optional[str] = None
    BOT_CONTACT_MESSAGE_TEXT: Optional[str] = None


def setup_logging():
    """Настраивает базовую конфигурацию логирования для проекта."""
    logging.basicConfig(
        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
        level=logging.INFO
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    # DEBUG-логи python-telegram-bot содержат полный URL Bot API, а значит и
    # секретный токен бота. В рабочем режиме оставляем только безопасный уровень.
    logging.getLogger("telegram").setLevel(logging.INFO)
    logging.getLogger("telegram.ext").setLevel(logging.INFO)
    return logging.getLogger(__name__)

logger = logging.getLogger(__name__)
_mode = None


def initialize(*, values=None, production=False, env_file=None, environ=None):
    """Explicit bootstrap before importing configured application services."""
    global _mode
    mode = 'production' if production else 'test'
    if _mode is not None:
        if _mode != mode:
            raise RuntimeError('Configuration mode is already fixed for this process.')
        return globals()['settings']
    profile = _TEST.copy()
    if production and env_file is None:
        profile, values = runtime_values(PROJECT_ROOT)
    elif production:
        # Explicit source for isolated configuration tests only.
        sources = dict(dotenv_values(env_file, interpolate=False))
        sources.update(environ or {})
        if not sources.get('TELEGRAM_TOKEN') and sources.get('TELEGRAM_TOKEN_FILE'):
            try:
                sources['TELEGRAM_TOKEN'] = Path(sources['TELEGRAM_TOKEN_FILE']).read_text(encoding='utf-8').strip()
            except OSError:
                raise EnvironmentError('Cannot read TELEGRAM_TOKEN_FILE.') from None
        values = sources
    elif values is None:
        values = dict(TELEGRAM_TOKEN='123456:UNIT_TEST_TOKEN',
            CALENDAR_ID='unit-test-calendar@example.invalid', ADMIN_IDS=[1001],
            NOTIFY_USER_ID=1001, BOT_CONTACT_TG_USERNAME='unit_test_contact',
            GOOGLE_SERVICE_ACCOUNT_FILE='missing-in-unit-tests.json',
            DB_FILE_NAME='missing-in-unit-tests.sqlite3', BACKUP_REMOTE_ENABLED=False,
            EXTERNAL_HEARTBEAT_URL=None, EXTERNAL_HEARTBEAT_FAILURE_URL=None)
    try:
        configured = Settings(**values)
        tz = pytz.timezone(configured.DEFAULT_TIMEZONE_STR)
    except pytz.exceptions.UnknownTimeZoneError:
        raise SetupError("Проверьте timezone в practice.toml, например Europe/Moscow.") from None
    except ValidationError:
        raise EnvironmentError('Проверьте настройки в practice.toml и secrets/access.toml.') from None
    paths = dict(SERVICE_ACCOUNT_FILE_PATH='GOOGLE_SERVICE_ACCOUNT_FILE',
                 DATABASE_FILE_PATH='DB_FILE_NAME', BACKUP_DIRECTORY_PATH='BACKUP_DIRECTORY',
                 HEALTH_STATUS_FILE_PATH='HEALTH_STATUS_FILE', RCLONE_CONFIG_FILE_PATH='RCLONE_CONFIG_FILE')
    globals().update({key: _resolve_project_path(getattr(configured, field))
                      if getattr(configured, field) else None for key, field in paths.items()})
    globals().update(settings=configured, DEFAULT_TIMEZONE=tz, public_profile=profile,
                     SCHEDULE_LABEL="МСК" if tz.zone == "Europe/Moscow" else tz.zone)
    _mode = mode
    return configured


def initialize_runtime():
    return initialize(production=os.environ.get('APPOINTMENT_BOT_TEST_MODE') != '1')


def __getattr__(name):
    if name in {'settings', 'DEFAULT_TIMEZONE', 'SERVICE_ACCOUNT_FILE_PATH', 'DATABASE_FILE_PATH',
                'BACKUP_DIRECTORY_PATH', 'HEALTH_STATUS_FILE_PATH', 'RCLONE_CONFIG_FILE_PATH'}:
        # Child tests inherit an explicit synthetic mode, never a production fallback.
        if os.environ.get('APPOINTMENT_BOT_TEST_MODE') == '1':
            initialize()
            return globals()[name]
        raise RuntimeError('Call config.initialize_runtime() at the application entry point first.')
    raise AttributeError(name)


def _resolve_project_path(configured_path: str) -> Path:
    """Возвращает абсолютный путь, сохраняя переносимость локального запуска."""
    path = Path(configured_path).expanduser()
    return path if path.is_absolute() else PROJECT_ROOT / path


def validate_runtime_configuration() -> None:
    """Проверяет файлы, обязательные именно для запуска, а не для unit-тестов."""
    if not SERVICE_ACCOUNT_FILE_PATH.is_file():
        error_message = f"Файл сервисного аккаунта '{SERVICE_ACCOUNT_FILE_PATH}' не найден."
        logger.critical(error_message)
        raise EnvironmentError(error_message)
    if not settings.BACKUP_REMOTE_ENABLED:
        return
    if not settings.BACKUP_ENABLED:
        raise EnvironmentError(
            "BACKUP_ENABLED должен быть включён для внешнего резервного копирования."
        )
    if not settings.BACKUP_REMOTE_DESTINATION or not settings.BACKUP_REMOTE_DESTINATION.strip():
        raise EnvironmentError(
            "BACKUP_REMOTE_DESTINATION обязателен при включённом внешнем бэкапе."
        )
    if RCLONE_CONFIG_FILE_PATH and not RCLONE_CONFIG_FILE_PATH.is_file():
        raise EnvironmentError(
            f"Файл конфигурации rclone '{RCLONE_CONFIG_FILE_PATH}' не найден."
        )
    if shutil.which(settings.RCLONE_EXECUTABLE) is None:
        raise EnvironmentError(
            f"Программа rclone не найдена: {settings.RCLONE_EXECUTABLE}"
        )


# --- Технические константы бота ---
MIN_NAME_LENGTH: int = 3
MAX_NAME_LENGTH: int = 35
DAYS_TO_SHOW_FOR_BOOKING: int = 14
MAX_MANUAL_BOOKING_DAYS_AHEAD: int = 31
BOOKING_LEAD_TIME_HOURS: int = 14
MAX_ACTIVE_BOOKINGS: int = 4
