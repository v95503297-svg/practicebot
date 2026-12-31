from __future__ import annotations

import argparse
import asyncio
import datetime
import json
import logging
import os
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Optional
from urllib.parse import urlsplit

from .admin_alerts import CheckedFailures
from .heartbeat_urls import normalize_heartbeat_url
from .runtime_metrics import snapshot as metric_snapshot

if TYPE_CHECKING:
    from .backup_status import RemoteBackupStatus
    from .database import Database

logger = logging.getLogger(__name__)

COMPONENT_NAMES = {
    "database": "база данных",
    "calendar": "Google Calendar",
    "telegram": "Telegram API",
    "status_file": "файл состояния",
    "remote_backup_status": "учёт внешних резервных копий",
}


@dataclass(frozen=True)
class HealthReport:
    checked_at: datetime.datetime
    components: dict[str, bool]
    metrics: dict | None = None

    @property
    def healthy(self) -> bool:
        return all(self.components.values())

    @property
    def failed_components(self) -> tuple[str, ...]:
        return tuple(name for name, healthy in self.components.items() if not healthy)

    def as_dict(self) -> dict:
        return {
            "checked_at": self.checked_at.astimezone(datetime.timezone.utc).isoformat(),
            "healthy": self.healthy,
            "components": self.components,
            **({"metrics": self.metrics} if self.metrics else {}),
        }


class HealthStatusError(RuntimeError):
    """Файл состояния отсутствует, устарел или сообщает о сбое."""


class HealthMonitor:
    def __init__(
        self,
        db: Database,
        status_file: Path,
        admin_id: Optional[int] = None,
        notify_admin: bool = True,
        heartbeat_url: Optional[str] = None,
        failure_heartbeat_url: Optional[str] = None,
        remote_backup_status: Optional[RemoteBackupStatus] = None,
        backup_reports_errors: bool = False,
    ):
        self.db = db
        self.status_file = Path(status_file)
        self.admin_id = admin_id
        self.notify_admin = notify_admin
        self.heartbeat_url = heartbeat_url or None
        self.failure_heartbeat_url = failure_heartbeat_url or None
        self.remote_backup_status = remote_backup_status
        self.backup_reports_errors = backup_reports_errors
        self.last_report: Optional[HealthReport] = None
        self._component_failures = CheckedFailures()
        self._heartbeat_failures = CheckedFailures()
        self._check_lock = asyncio.Lock()

    async def run_check(
        self,
        bot,
        *,
        send_notifications: bool = True,
        send_heartbeat: bool = True,
    ) -> HealthReport:
        """Проверяет зависимости, записывает статус и обрабатывает переходы состояния."""
        # A manual /health and the scheduled job may overlap. Apply observations
        # in order so an older failed probe cannot undo a later recovery.
        async with self._check_lock:
            return await self._run_check(bot, send_notifications, send_heartbeat)

    async def _run_check(self, bot, send_notifications, send_heartbeat):
        component_names = ("database", "calendar", "telegram")
        results = await asyncio.gather(
            self._check_database(),
            self._check_calendar(),
            self._check_telegram(bot),
        )
        components = dict(zip(component_names, results))
        if self.remote_backup_status is not None:
            components["remote_backup_status"] = self.remote_backup_status.write_healthy
        report = HealthReport(datetime.datetime.now(datetime.timezone.utc), components, metric_snapshot())

        try:
            await asyncio.to_thread(self._write_status_file, report)
        except OSError as e:
            logger.error("Не удалось обновить файл состояния: %s", e, exc_info=True)
            components["status_file"] = False
            report = HealthReport(report.checked_at, components, report.metrics)

        if send_heartbeat:
            heartbeat_ok = await self._send_external_heartbeat(report)
            if send_notifications:
                await self._notify_heartbeat_transition(bot, heartbeat_ok)

        await self._notify_health_transition(bot, report, send=send_notifications)

        self.last_report = report
        return report

    async def _check_database(self) -> bool:
        def execute_query() -> None:
            from sqlalchemy import text

            with self.db.engine.connect() as connection:
                connection.execute(text("SELECT 1")).scalar_one()

        try:
            await asyncio.to_thread(execute_query)
            return True
        except Exception as e:
            logger.error("Проверка базы данных завершилась ошибкой: %s", e, exc_info=True)
            return False

    async def _check_calendar(self) -> bool:
        from . import google_calendar_gateway

        try:
            return await google_calendar_gateway.check_calendar_access()
        except Exception as e:
            logger.error("Проверка Google Calendar завершилась ошибкой: %s", e)
            return False

    @staticmethod
    async def _check_telegram(bot) -> bool:
        try:
            await bot.get_me()
            return True
        except Exception as e:
            logger.error("Проверка Telegram API завершилась ошибкой: %s", e)
            return False

    def _write_status_file(self, report: HealthReport) -> None:
        self.status_file.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = self.status_file.parent / (
            f".{self.status_file.name}.{uuid.uuid4().hex}.tmp"
        )
        try:
            temporary_path.write_text(
                json.dumps(report.as_dict(), ensure_ascii=False, sort_keys=True),
                encoding="utf-8",
            )
            os.chmod(temporary_path, 0o600)
            temporary_path.replace(self.status_file)
        finally:
            if temporary_path.exists():
                temporary_path.unlink()

    async def _send_external_heartbeat(self, report: HealthReport) -> Optional[bool]:
        import httpx

        url = self.heartbeat_url if report.healthy else self.failure_heartbeat_url
        if not url:
            # Если failure URL не задан, отсутствие обычного heartbeat само по себе
            # является сигналом сбоя для внешнего dead-man monitor.
            return None

        try:
            url = normalize_heartbeat_url(url)
            if url is None:
                return None
            endpoint_name = urlsplit(url).hostname
            async with httpx.AsyncClient(timeout=10, follow_redirects=True) as client:
                response = await client.get(url)
                response.raise_for_status()
            logger.info("Внешний heartbeat отправлен: %s", endpoint_name)
            return True
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as error:
            # HTTP errors include the full URL, which contains a bearer secret.
            # A bad endpoint must not prevent local state/admin notifications.
            logger.error("Не удалось отправить внешний heartbeat (%s).", type(error).__name__)
            return False

    async def _notify_health_transition(self, bot, report: HealthReport, *, send=True) -> None:
        failed = report.failed_components
        if self.backup_reports_errors:
            # The backup job confirms this fault with a real retry and sends the specific message.
            failed = tuple(key for key in failed if key != "remote_backup_status")
        ready = self._component_failures.observe(failed, time.monotonic(), scheduled=send)
        if ready is None or not send or not self.notify_admin or not self.admin_id:
            return
        components = ", ".join(COMPONENT_NAMES.get(key, key) for key in report.components if key in ready)
        message = (f"❗️ Сбой длится не менее 5 минут: {components}." if ready
                   else "✅ Работа бота и его зависимостей восстановлена.")
        await self._deliver_transition(bot, self._component_failures, ready, message)

    async def _notify_heartbeat_transition(self, bot, heartbeat_ok: Optional[bool]) -> None:
        if heartbeat_ok is None:
            # No endpoint was checked. This is neither a success nor evidence
            # that an earlier delivery failure is still happening.
            self._heartbeat_failures.started.clear()
            return
        ready = self._heartbeat_failures.observe(() if heartbeat_ok else ("heartbeat",), time.monotonic())
        if ready is None or not self.notify_admin or not self.admin_id:
            return
        message = ("⚠️ Бот не может связаться с внешним мониторингом уже 5 минут или дольше." if ready
                   else "✅ Связь с внешним мониторингом восстановлена.")
        await self._deliver_transition(bot, self._heartbeat_failures, ready, message)

    async def _deliver_transition(self, bot, tracker, ready, message):
        from telegram.error import TelegramError

        try:
            await bot.send_message(self.admin_id, message)
        except TelegramError as e:
            logger.error("Не удалось отправить уведомление мониторинга (%s).", type(e).__name__)
            return
        tracker.reported = ready


def read_health_status(status_file: Path, max_age_seconds: int) -> HealthReport:
    """Читает health-файл для Docker и отклоняет устаревшее состояние."""
    path = Path(status_file)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        checked_at = datetime.datetime.fromisoformat(payload["checked_at"])
        raw_components = payload["components"]
        if not isinstance(raw_components, dict) or not raw_components:
            raise TypeError("список компонентов отсутствует")
        if not {"database", "calendar", "telegram"}.issubset(raw_components):
            raise TypeError("отсутствуют обязательные компоненты database/calendar/telegram")
        if any(not isinstance(value, bool) for value in raw_components.values()):
            raise TypeError("состояние компонента должно быть true или false")
        components = {str(key): value for key, value in raw_components.items()}
    except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError) as e:
        raise HealthStatusError(f"Не удалось прочитать файл состояния: {e}") from e

    if checked_at.tzinfo is None:
        raise HealthStatusError("В файле состояния отсутствует часовой пояс.")
    age = (datetime.datetime.now(datetime.timezone.utc) - checked_at).total_seconds()
    if age < -300 or age > max_age_seconds:
        raise HealthStatusError(f"Файл состояния устарел: {age:.0f} секунд.")

    report = HealthReport(checked_at, components)
    if not report.healthy:
        failed = ", ".join(report.failed_components)
        raise HealthStatusError(f"Компоненты недоступны: {failed}")
    return report


def format_health_report(report: HealthReport) -> str:
    status = "✅ работает" if report.healthy else "❌ обнаружен сбой"
    component_lines = [
        f"{'✅' if healthy else '❌'} {COMPONENT_NAMES.get(name, name)}"
        for name, healthy in report.components.items()
    ]
    checked_at = report.checked_at.astimezone(datetime.timezone.utc).strftime("%d.%m.%Y %H:%M UTC")
    return "\n".join([f"Состояние: {status}", *component_lines, f"Проверено: {checked_at}"])


def _run_cli() -> int:
    parser = argparse.ArgumentParser(description="Проверка health-файла бота.")
    parser.add_argument("command", choices=("check-file",))
    parser.add_argument("status_file", type=Path)
    parser.add_argument("--max-age", type=int, default=600)
    args = parser.parse_args()

    try:
        report = read_health_status(args.status_file, args.max_age)
    except HealthStatusError as e:
        print(f"UNHEALTHY: {e}")
        return 1
    print(f"HEALTHY: {report.checked_at.isoformat()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_run_cli())
