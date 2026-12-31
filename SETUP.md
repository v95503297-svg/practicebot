# PracticeBot setup

[Overview](README.md) · [По-русски](SETUP.ru.md) · [Try the demo](https://v95503297-svg.github.io/practicebot/#en)

Start with the [English ZIP](https://github.com/v95503297-svg/practicebot/releases/download/v0.2.0/PracticeBot-0.2.0-en.zip). GitHub’s **Code → Download ZIP** contains the Russian bot and the English build tools. The English edition has `slot_title = "Available"` in `practice.example.toml`. Some developer comments and diagnostic logs are in Russian.

Use a new Telegram bot, a separate private Google calendar and a new local folder. A single installation serves one practitioner. Keep existing data with the original language edition. Read the [use terms](LICENSE.md) and [data handling notes](SECURITY.md) before inviting anyone.

## 1. Preview your profile offline

Extract the ZIP. Open a terminal in the folder that contains `prepare.py`. Use [Python 3.13](https://www.python.org/downloads/). This step uses only the standard library.

**Windows PowerShell**

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -X utf8 prepare.py init
.\.venv\Scripts\python.exe -X utf8 prepare.py preview
```

**macOS or Linux**

```sh
python3.13 -m venv .venv
.venv/bin/python -X utf8 prepare.py init
.venv/bin/python -X utf8 prepare.py preview
```

For the remaining commands, replace `python` with `.\.venv\Scripts\python.exe` on Windows or `.venv/bin/python` on macOS and Linux. Activation is optional.

Edit `practice.toml` in a text editor and keep the quotes. Run `python -X utf8 prepare.py preview` again. The preview shows the client-facing text locally. It never reads keys. Running `init` again preserves the files you have filled in.

| Field | What to enter |
| --- | --- |
| `name`, `telegram` | Your public name and personal Telegram username. Clients can use this contact. The bot has its own username. |
| `channel` | Optional Telegram channel username |
| `timezone`, `slot_title` | Change `Etc/UTC` to your calendar’s time zone, e.g. `Europe/London`. The default title for an opening is `Available`. |
| `about`, `education` | Optional plain text |
| `fee`, `duration`, `format`, `cancellation` | Your terms, including currency and time units. Actual durations come from calendar events. |
| `first_meeting` | A message sent after the first booking. Keep private meeting links out of it. |

Profile text does not change the scheduling rules. The bot does not collect payments. Restart the bot after updating your public text.

## 2. Install and test

```sh
python -m pip install -r requirements-dev.txt
python -m pip check
python -X utf8 -m pytest -q
```

The English ZIP includes offline tests for setup, menus and booking flows. They use temporary databases, fake accounts and simulated API responses. The complete source test suite is in the repository. Runtime-only installations use `requirements.txt` with `constraints.txt` alongside it.

## 3. Connect your own Telegram bot

1. In [BotFather](https://t.me/BotFather), use `/newbot` and follow the [Telegram instructions](https://core.telegram.org/bots/tutorial#obtain-your-bot-token).
2. In a local editor, paste only the token into `secrets/telegram_token.txt`. Keep tokens out of chat, screenshots, shell commands and Git.
3. Open your new bot in a private chat and press **Start**. It will not reply until you start the program.
4. In `secrets/access.toml`, set `admin_id` to your **personal numeric Telegram ID** without quotes. This account gets administrative rights and notifications. The number in the bot token belongs to the bot.

If you need your ID, run `python -X utf8 prepare.py owner` yourself in an interactive terminal while the new bot is stopped and before a database exists. Type `YES` when prompted. Check the bot name and send it the generated challenge in a private chat. Press Enter in the terminal. The helper reads [pending updates](https://core.telegram.org/bots/api#getupdates) once. It shows the ID only for a unique match. You must enter it into `admin_id` yourself.

## 4. Connect Google Calendar

1. [Create a separate calendar](https://support.google.com/calendar/answer/37095?hl=en), keep it private and match the time zone to `practice.toml`.
2. [Enable the Calendar API](https://developers.google.com/workspace/calendar/api/quickstart/python#enable_the_api) in your Google Cloud project. [Create a service account](https://developers.google.com/workspace/guides/create-credentials#service-account) for that calendar. It needs neither a project owner role nor domain-wide delegation.
3. [Create a JSON key](https://docs.cloud.google.com/iam/docs/keys-create-delete) for this account and put it in `secrets/google_service_account.json`. If your organization disallows keys, contact your administrator.
4. From the new calendar’s [sharing settings](https://support.google.com/calendar/answer/37082?hl=en), add the service account email with permission to change events and see event details. Keep control of sharing with the owner.
5. In **Integrate calendar**, copy the **Calendar ID**. Place it between quotes in `calendar_id` in `secrets/access.toml`. This ID differs from the service account email.

These three files in `secrets/` are all you need for credentials. The app does not need an `.env` file.

## 5. Check before going live

Run the local check first. Run the online check only when ready to connect your accounts.

```sh
python -X utf8 -m appointment_bot.preflight
python -X utf8 -m appointment_bot.preflight --online
```

The online check calls [Telegram getMe](https://core.telegram.org/bots/api#getme) and requests only the [calendar access role](https://developers.google.com/workspace/calendar/api/v3/reference/events/list#response). Neither check books meetings or sends client messages.

For a trial, create two ordinary timed events of equal length in your new calendar a few days ahead. Use the exact `slot_title`, initially `Available`. Avoid guests, overlapping appointments and all-day events. One event corresponds to one available session. Empty gaps alone never appear in the bot.

1. Start exactly one instance with `python -X utf8 -m appointment_bot.main`. It creates a database and starts polling. Keep the terminal open. To stop, press Ctrl+C and wait for shutdown.
2. Send `/start` from the administrator account and check the profile, time zone and menu. Use a separate test account to try the client flow. Use a fictional name and test events only.
3. Select **Book a session** → **Single appointment**. Pick a day and time and confirm. Check **My appointments** and the calendar. Move the appointment to the second event, then cancel and check that the time is available again.

By default, booking covers 31 days including today, with at least 14 hours’ notice. Clients can hold one future appointment until their first completed meeting, then up to four. Recurring bookings unlock after that meeting. A client can make up to six bookings and reschedules combined per hour.

## 6. Plan for ongoing use

Keep the host online. Confirm who can access the private calendar, database and backup files. Review [data handling](SECURITY.md) and agree on a retention policy before inviting clients. Stop the first copy before moving to another machine. A clean install starts without existing bookings or profiles in its local database.

### Optional Linux container

Docker Compose mounts the same `practice.toml`, `secrets/` and `data/`. Use a dedicated non-root account with appropriate Docker access. On Linux without user namespace remapping, run these in the same shell.

```sh
export BOT_UID="$(id -u)" BOT_GID="$(id -g)"
docker compose build bot
docker compose run --rm --no-deps bot python -m appointment_bot.preflight --online
```

For remapped users, first check that the container can read the configuration and write to the data directory. Keep secrets private. Once all other instances are stopped, run `docker compose up -d --no-build bot`. Check `docker compose ps` and the response to `/ping`. Stop with `docker compose stop bot`.
