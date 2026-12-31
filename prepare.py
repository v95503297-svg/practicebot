"""Local setup assistant. No command starts the appointment bot."""
import argparse
import asyncio
import logging
from pathlib import Path
import secrets
import sys

from appointment_bot.practice import SetupError, pages, read_public, read_token

ROOT = Path(__file__).resolve().parent
ACCESS = """# Личный Telegram ID владельца. Число без кавычек, замените ноль.
admin_id = 0

# ID отдельного календаря Google. Оставьте кавычки.
calendar_id = ""
"""


def init(root):
    private = root / "secrets"
    private.mkdir(mode=0o700, exist_ok=True)
    (root / "data").mkdir(mode=0o700, exist_ok=True)
    public = (root / "practice.example.toml").read_text(encoding="utf-8")
    for path, content in ((root / "practice.toml", public), (private / "access.toml", ACCESS),
                          (private / "telegram_token.txt", "")):
        try:
            with path.open("x", encoding="utf-8") as file:
                if path.parent == private:
                    path.chmod(0o600)
                file.write(content)
        except FileExistsError:
            print("Сохранён существующий файл", path.name)
        else:
            print("Создан", path.name)
    print("Сначала заполните practice.toml вместе с Codex. Для просмотра выполните python prepare.py preview.")


def preview(root):
    p = read_public(root, preview=True)
    print("ЧЕРНОВИК  ·  Только локальный просмотр\n")
    print("Контакты")
    print(p["name"] or "[укажите имя]")
    print("https://t.me/" + p["telegram"] if p["telegram"] else "[укажите личный Telegram]")
    if p["channel"]:
        print("📢 Telegram-канал:", p["channel"])
    for section in pages(p).values():
        print("\n" + "─" * 28 + "\n")
        print(section)
    print("\n" + "─" * 28)
    print("Для календаря  · ", p["timezone"], " ·  название свободного окна «" + p["slot_title"] + "»")


def matching_owner(updates, challenge):
    ids = set()
    for update in updates:
        msg = update.message
        if not msg or msg.text != challenge or msg.chat.type != "private":
            continue
        sender = msg.from_user
        if (sender and not sender.is_bot and msg.chat.id == sender.id and sender.id > 0
                and not msg.forward_origin and not msg.via_bot):
            ids.add(sender.id)
    if len(ids) != 1:
        raise SetupError("Не нашлось единственного совпадения. Проверьте личный чат и повторите с новым кодом.")
    return ids.pop()


async def owner(root):
    if not sys.stdin.isatty():
        raise SetupError("Запустите owner самостоятельно в обычном терминале на своём компьютере.")
    if (root / "data" / "clients.db").exists():
        raise SetupError("База уже существует. В запущенном боте воспользуйтесь командой /my_id.")
    token = read_token(root)
    from telegram import Bot
    print("Только для вашего нового бота, который ещё нигде не запущен.")
    if input("Для разовой проверки через Telegram введите ДА и нажмите Enter. ").strip() != "ДА":
        return
    logging.disable(logging.CRITICAL)
    try:
        async with Bot(token) as bot:
            challenge = "/owner_" + secrets.token_hex(12)
            print(f"Проверьте имя бота @{bot.username}. Если это ваш новый бот, отправьте ему в личном чате")
            print(challenge)
            input("После отправки нажмите Enter. Для выхода нажмите Ctrl+C. ")
            updates = await bot.get_updates(timeout=0, limit=100)
            owner_id = matching_owner(updates, challenge)
    except SetupError:
        raise
    except Exception:
        raise SetupError("Проверить Telegram не удалось. Проверьте токен, соединение и отсутствие другого запуска.") from None
    print("Ваш личный Telegram ID", owner_id)
    print("Впишите это число в admin_id в secrets/access.toml. Помощник ничего туда не записывает.")


def main():
    parser = argparse.ArgumentParser(description="Начальная настройка бота для записи")
    parser.add_argument("step", choices=("init", "preview", "owner"))
    step = parser.parse_args().step
    try:
        if step == "init":
            init(ROOT)
        elif step == "preview":
            preview(ROOT)
        else:
            asyncio.run(owner(ROOT))
    except SetupError as exc:
        print("Проверьте настройки.", exc)
        return 1
    except ImportError:
        print("Установите зависимости в .venv по инструкции README.md.")
        return 1
    except (OSError, EOFError, KeyboardInterrupt):
        print("Действие прервано. Проверьте доступ к папке и запустите команду в терминале.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
