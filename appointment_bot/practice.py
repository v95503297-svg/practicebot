"""Public practice profile, private connection files and synthetic test settings."""
from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path


class SetupError(ValueError):
    """Only field names and fixed hints are safe to show in a setup report."""


FIELDS = {
    "name": 80, "telegram": 33, "channel": 50, "timezone": 64, "slot_title": 160,
    "fee": 100, "duration": 100, "format": 1800, "cancellation": 1600,
    "about": 3800, "education": 3800, "first_meeting": 1300,
}
_TEST = dict.fromkeys(FIELDS, "") | {
    "name": "Терапевт", "telegram": "unit_test_contact", "slot_title": "Свободно",
    "timezone": "Europe/Moscow", "about": "Описание для проверки.",
    "education": "Информация для проверки.", "format": "По договорённости.",
    "first_meeting": "Ссылка на встречу в разделе «Мой профиль» → «Мои настройки» → «Видеосессия».",
}


def _toml(path: Path) -> dict:
    try:
        return tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        raise SetupError(f"Проверьте файл {path.name}, кодировку UTF-8 и кавычки. Для начала выполните prepare.py init.") from None


def _username(value: str, field: str) -> str:
    if field == "channel":
        value = value.removeprefix("https://t.me/").rstrip("/")
    value = value.removeprefix("@")
    if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{3,30}[a-zA-Z0-9]", value):
        raise SetupError(f"В practice.toml проверьте {field}. Укажите username из 5–32 символов.")
    return value


def read_public(root: Path, *, preview=False) -> dict[str, str]:
    p = _toml(root / "practice.toml")
    if set(p) != set(FIELDS):
        missing = ", ".join(sorted(set(FIELDS) - set(p)))
        raise SetupError("Сверьте названия полей practice.toml с practice.example.toml."
                         + (f" Отсутствуют {missing}." if missing else " Уберите лишние поля."))
    for field, limit in FIELDS.items():
        value = p[field]
        if not isinstance(value, str) or len(value.encode("utf-16-le")) // 2 > limit:
            raise SetupError(f"В practice.toml поле {field} должно содержать текст длиной до {limit} знаков.")
        if re.search(r"\b\d{5,}:[a-zA-Z0-9_-]{20,}|PRIVATE KEY|\.gserviceaccount\.com|@group\.calendar\.google\.com", value, re.I):
            raise SetupError(f"В поле {field} возможны закрытые данные. Уберите их из публичного профиля.")
        p[field] = value.strip()
        if field in {"name", "slot_title", "fee", "duration"} and len(p[field].splitlines()) > 1:
            raise SetupError(f"В practice.toml запишите {field} в одну строку.")
    required = ("timezone", "slot_title", "first_meeting") + (() if preview else ("name", "telegram"))
    blank = [field for field in required if not p[field]]
    if blank:
        raise SetupError("Заполните в practice.toml поля " + ", ".join(blank) + ".")
    if p["telegram"]:
        p["telegram"] = _username(p["telegram"], "telegram")
    if p["channel"]:
        p["channel"] = "https://t.me/" + _username(p["channel"], "channel")
    return p


def pages(p: dict[str, str]) -> dict[str, str]:
    def section(title, text):
        return f"{title}\n\n{text or 'Подробности можно уточнить через «Контакты».'}"

    details = []
    for label, key in (("Стоимость", "fee"), ("Длительность", "duration")):
        if p[key]:
            details.append(f"{label} · {p[key]}")
    if p["format"]:
        details.append(p["format"])
    if p["cancellation"]:
        details.append("Отмена и перенос\n" + p["cancellation"])
    return {
        "about": section("Обо мне", p["about"]),
        "education": section("🎓 Образование", p["education"]),
        "terms": section("Формат и стоимость работы", "\n\n".join(details)),
        "preparation": section("🌿 Перед первой встречей", p["first_meeting"]),
    }


def read_token(root: Path) -> str:
    try:
        token = (root / "secrets" / "telegram_token.txt").read_text(encoding="utf-8-sig").strip()
    except OSError:
        token = ""
    if not re.fullmatch(r"[1-9]\d*:[A-Za-z0-9_-]{25,}", token):
        raise SetupError("Поместите токен нового бота в secrets/telegram_token.txt одной строкой.")
    return token


def runtime_values(root: Path):
    p = read_public(root)
    private = root / "secrets"
    token = read_token(root)
    access = _toml(private / "access.toml")
    if set(access) != {"admin_id", "calendar_id"}:
        raise SetupError("В secrets/access.toml должны быть два поля admin_id и calendar_id.")
    owner = access["admin_id"]
    calendar = access["calendar_id"]
    if type(owner) is not int or not 0 < owner < 2**52 or str(owner) == token.split(":")[0]:
        raise SetupError("Укажите личный числовой Telegram ID в поле admin_id файла secrets/access.toml. См. prepare.py owner.")
    if not isinstance(calendar, str) or not re.fullmatch(r"[^@\s/]+@[^@\s/]+", calendar.strip()):
        raise SetupError("Проверьте calendar_id в secrets/access.toml. Нужен ID отдельного календаря.")
    try:
        key = json.loads((private / "google_service_account.json").read_text(encoding="utf-8"))
        valid = (isinstance(key, dict) and key.get("type") == "service_account"
                 and key.get("token_uri") == "https://oauth2.googleapis.com/token"
                 and str(key.get("client_email", "")).endswith(".gserviceaccount.com")
                 and isinstance(key.get("private_key"), str) and bool(key["private_key"].strip()))
    except (OSError, ValueError):
        valid = False
    if not valid:
        raise SetupError("Проверьте исходный JSON-ключ Google в secrets/google_service_account.json.")
    return p, dict(
        TELEGRAM_TOKEN=token, CALENDAR_ID=calendar.strip(), ADMIN_IDS=[owner], NOTIFY_USER_ID=owner,
        BOT_CONTACT_TG_USERNAME=p["telegram"], BOT_CONTACT_NAME=p["name"],
        FREE_SLOT_SUMMARY=p["slot_title"], DEFAULT_TIMEZONE_STR=p["timezone"],
        GOOGLE_SERVICE_ACCOUNT_FILE="secrets/google_service_account.json",
        DB_FILE_NAME="data/clients.db", BACKUP_DIRECTORY="data/backups",
        HEALTH_STATUS_FILE="data/health.json", BACKUP_ENABLED=True, BACKUP_ON_STARTUP=True,
        BACKUP_REMOTE_ENABLED=False, ALLOW_REMOTE_TERMINATE=False,
    )
