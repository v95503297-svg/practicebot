"""Validate secret heartbeat endpoints without exposing their values in errors."""

from urllib.parse import urlsplit


def normalize_heartbeat_url(value: str | None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("Адрес heartbeat должен быть строкой HTTP(S).")
    value = value.strip()
    if not value:
        return None
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in value):
        raise ValueError("Адрес heartbeat содержит пробельный или управляющий символ.")
    try:
        parts = urlsplit(value)
        valid = (parts.scheme in ("http", "https") and parts.hostname
                 and parts.username is None and parts.password is None and not parts.fragment)
        # Accessing port also checks malformed/out-of-range port numbers.
        if parts.port is not None and parts.port < 1:
            valid = False
    except ValueError:
        valid = False
    if not valid:
        raise ValueError("Нужен полный адрес heartbeat HTTP(S) без логина, пароля и фрагмента.")
    return value
