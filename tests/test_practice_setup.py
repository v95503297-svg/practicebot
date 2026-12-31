"""First-run checks. Only synthetic settings in pytest's private temporary directory."""
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

import prepare
from appointment_bot import practice, preflight

EXAMPLE = Path(__file__).resolve().parents[1] / "practice.example.toml"


@pytest.fixture
def kit(tmp_path):
    (tmp_path / "practice.example.toml").write_bytes(EXAMPLE.read_bytes())
    prepare.init(tmp_path)
    return tmp_path


def edit(root, **values):
    profile = root / "practice.toml"
    content = practice._toml(profile)
    content.update(values)
    profile.write_text("\n".join(f"{key} = {json.dumps(value, ensure_ascii=False)}"
                                for key, value in content.items()), encoding="utf-8")


def configured(root):
    edit(root, name="Тестовый профиль", telegram="@test_owner", timezone="Asia/Tbilisi", slot_title="Приём",
         about="О моём подходе", education="Мой курс", format="Видеосвязь", fee="40 у.е.",
         duration="45 минут", cancellation="Согласуем лично.")
    local = root / "secrets"
    (local / "telegram_token.txt").write_text("7331:" + "x" * 34, encoding="utf-8")
    (local / "access.toml").write_text('admin_id=2345\ncalendar_id="example@calendar.invalid"\n', encoding="utf-8")
    (local / "google_service_account.json").write_text(json.dumps({
        "type": "service_account", "client_email": "synthetic@" + "demo.iam.gserviceaccount.com",
        "token_uri": "https://oauth2.googleapis.com/token", "private_key": "SYNTHETIC",
    }), encoding="utf-8")
    return local


def test_preview_needs_no_private_files_and_defaults_cannot_launch(kit, capsys):
    prepare.preview(kit)
    preview = capsys.readouterr().out
    assert "укажите имя" in preview and "Перед первой встречей" in preview
    assert "Telegram-канал" not in preview
    with pytest.raises(practice.SetupError, match="telegram"):
        practice.runtime_values(kit)


def test_second_init_preserves_private_settings_and_profile(kit, capsys):
    local = configured(kit)
    before = {p: p.read_bytes() for p in (kit / "practice.toml", *local.iterdir())}
    prepare.init(kit)
    assert all(p.read_bytes() == data for p, data in before.items())
    prepare.preview(kit)
    output = capsys.readouterr().out
    for part in ("Тестовый профиль", "https://t.me/test_owner", "40 у.е.", "45 минут", "Согласуем лично.",
                 "Видеосвязь", "Мой курс", "О моём подходе", "Приём", "Asia/Tbilisi"):
        assert part in output
    assert not any(secret in output for secret in ("7331", "2345", "SYNTHETIC", "example@calendar.invalid"))


def test_only_this_owner_and_calendar_and_no_remote_storage(kit, monkeypatch):
    configured(kit)
    monkeypatch.setenv("ADMIN_IDS", "[999]")
    monkeypatch.setenv("BACKUP_REMOTE_ENABLED", "true")
    monkeypatch.setenv("TELEGRAM_TOKEN", "foreign")
    p, values = practice.runtime_values(kit)
    assert values["ADMIN_IDS"] == [values["NOTIFY_USER_ID"]] == [2345]
    assert values["TELEGRAM_TOKEN"].startswith("7331:") and values["CALENDAR_ID"] == "example@calendar.invalid"
    assert values["FREE_SLOT_SUMMARY"] == "Приём" and values["DEFAULT_TIMEZONE_STR"] == "Asia/Tbilisi"
    assert not values["BACKUP_REMOTE_ENABLED"] and not values["ALLOW_REMOTE_TERMINATE"]
    assert values["BOT_CONTACT_TG_USERNAME"] == "test_owner" and p["channel"] == ""


@pytest.mark.parametrize("admin", ["0", "-1", "true", '"2345"', "7331", str(2**52)])
def test_wrong_admin_does_not_enable_bot(kit, admin):
    local = configured(kit)
    (local / "access.toml").write_text(f'admin_id={admin}\ncalendar_id="PRIVATE@calendar.invalid"\n', encoding="utf-8")
    with pytest.raises(practice.SetupError) as error:
        practice.runtime_values(kit)
    assert "PRIVATE" not in str(error.value)


@pytest.mark.parametrize("field,value", [
    ("name", ""), ("telegram", "https://t.me/user"), ("channel", "https://example.invalid/path"),
    ("about", "🌿" * 2100), ("fee", "a\nb"), ("slot_title", " "), ("first_meeting", ""),
    ("education", "PRIVATE KEY"), ("format", "999999:" + "s" * 35),
])
def test_bad_public_fields_are_redacted(kit, field, value):
    configured(kit)
    edit(kit, **{field: value})
    with pytest.raises(practice.SetupError) as error:
        practice.read_public(kit)
    assert field in str(error.value)
    if len(value) > 2:
        assert value not in str(error.value)


@pytest.mark.parametrize("channel", ["@test_news", "test_news", "https://t.me/test_news"])
def test_optional_channel_and_plain_text_pages(kit, channel):
    configured(kit)
    edit(kit, channel=channel)
    p = practice.read_public(kit)
    assert p["channel"] == "https://t.me/test_news"
    assert "45 минут" in practice.pages(p)["terms"]
    assert all(0 < len(text.encode("utf-16-le")) // 2 <= 4096 for text in practice.pages(p).values())


def test_bad_key_is_not_exposed(kit):
    local = configured(kit)
    (local / "google_service_account.json").write_text('{"private_key": "SECRET", "token_uri": "invalid"}', encoding="utf-8")
    with pytest.raises(practice.SetupError) as error:
        practice.runtime_values(kit)
    assert "SECRET" not in str(error.value)


def update(owner=15, chat="private", text="one_time", forwarded=False, bot=False):
    return SimpleNamespace(message=SimpleNamespace(
        chat=SimpleNamespace(type=chat, id=owner), text=text, from_user=SimpleNamespace(id=owner, is_bot=bot),
        forward_origin=forwarded, via_bot=None))


def test_owner_check_requires_unique_matching_private_message():
    ignored = [update(chat="group"), update(forwarded=True), update(bot=True), update(text="other")]
    with pytest.raises(practice.SetupError):
        prepare.matching_owner(ignored, "one_time")
    assert prepare.matching_owner(ignored + [update()], "one_time") == 15
    with pytest.raises(practice.SetupError):
        prepare.matching_owner([update(), update(16)], "one_time")


@pytest.mark.asyncio
@pytest.mark.parametrize("role,ok", [("reader", False), ("writer", True), ("owner", True), (None, False)])
async def test_calendar_preflight_reads_role_without_returning_events(monkeypatch, role, ok):
    from appointment_bot import google_calendar_client as client
    fake = Mock()
    fake.json.return_value = {"accessRole": role}
    get = AsyncMock(return_value=fake)
    monkeypatch.setattr(client, "get_valid_token", AsyncMock(return_value="SYNTHETIC"))
    monkeypatch.setattr(client, "get_http_client", Mock())
    monkeypatch.setattr(client, "request_with_retry", get)
    monkeypatch.setattr(client, "close_http_client", AsyncMock())
    result = await preflight.check_calendar_access()
    assert result.ok is ok and "SYNTHETIC" not in result.message
    assert get.await_count == 1 and get.await_args.args[1] == "get"
    assert get.await_args.kwargs["params"] == {"maxResults": 1, "fields": "accessRole"}
