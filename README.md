# PracticeBot · Telegram Appointment Scheduler

**[Download English ZIP](https://github.com/v95503297-svg/practicebot/releases/download/v0.2.0/PracticeBot-0.2.0-en.zip)**　·　[Try the demo](https://v95503297-svg.github.io/practicebot/#en)　·　[Installation](SETUP.md)

**[Скачать русскую версию](https://github.com/v95503297-svg/practicebot/archive/refs/tags/v0.2.0.zip)**　·　[Демо на русском](https://v95503297-svg.github.io/practicebot/#ru)　·　[О проекте](README.ru.md)

A client needs to move Wednesday’s appointment to Thursday. They choose a new time in Telegram. Their Wednesday appointment stays on the calendar until they confirm the change. Then PracticeBot moves the meeting in Google Calendar and makes Wednesday available again.

[![Anna picks a new time on Thursday while her original Wednesday appointment is still on the practitioner’s calendar.](docs/booking-en.svg)](https://v95503297-svg.github.io/practicebot/#en)

[Book a session, move it and cancel it](https://v95503297-svg.github.io/practicebot/#en) using a fictional schedule. No sign-in required. You can also open `docs/index.html` offline after extracting the ZIP.

## How it works

1. **Mark your availability.** Create one event per opening in a dedicated Google calendar. The English edition looks for `Available` by default. You can change the title in your profile. Gaps between appointments stay private.
2. **Let clients pick a time.** PracticeBot checks availability again when a client confirms. If nothing fits, they can join the waitlist. Notifications leave the decision to book with the client.
3. **Keep the appointment up to date.** Clients can choose a time zone, set reminders and manage upcoming visits. Recurring appointments become available after the first completed session.

Each installation is for one practitioner. The default wording is for a psychology practice. You can edit the public profile, fees, cancellation terms and first-visit message. PracticeBot does not take payments from clients.

## Quick start

**Choose the language before installing.** The [English ZIP](https://github.com/v95503297-svg/practicebot/releases/download/v0.2.0/PracticeBot-0.2.0-en.zip) includes English client menus, reminders, practitioner tools and setup. The [Russian ZIP](https://github.com/v95503297-svg/practicebot/archive/refs/tags/v0.2.0.zip) and the repository source use Russian. Each installation uses one language. Start with a fresh folder, your own Telegram bot and a separate Google calendar. The editions use different calendar titles, so keep existing calendars and databases with their original edition.

You need Python 3.13 and a computer or server that stays online. You can also [build the English edition from source](https://github.com/v95503297-svg/practicebot/tree/v0.2.0/localization).

- **Guided setup with Codex.** Extract the English ZIP. Open the folder containing `AGENTS.md` in Codex and paste the request below. Fill in all credentials locally yourself.
- **Manual setup.** Follow the [installation guide](SETUP.md) for Windows, macOS or Linux. It also covers Docker Compose on Linux.

> Read AGENTS.md and SETUP.md. Help me set up my own PracticeBot installation, one question at a time. Start with my public profile and show me the offline preview. I will enter credentials locally. Ask me before making any online checks or starting the bot.

To preview the profile offline, run these commands from the extracted folder. On Windows replace `python3.13` with `py -3.13`.

```sh
python3.13 -X utf8 prepare.py init
python3.13 -X utf8 prepare.py preview
```

Edit `practice.toml` and run `preview` again. No Telegram or Google credentials are needed for this step.

## Before using it

**Free to customize and run for your own practice, including paid consultations.** Resale, redistribution and operating a service for other practitioners are prohibited. Please share the repository link. See the [individual practice license](LICENSE.md).

Each installation stores its own SQLite database. The database, backups and calendar can contain personal information. Optional goals and practice notes have no separate field encryption. Start with fictional data and read [data handling](SECURITY.md#english). Keep your configured folder private.

## About and support

I’m Vitaliy Volkov, a psychologist who also writes fiction and loves cinema. I built PracticeBot so clients could choose an available time and move their own appointments without having to wait for a reply.

**[Support PracticeBot via Tribute](https://web.tribute.tg/d/XWM)**　·　[Open in Telegram](https://t.me/tribute/app?startapp=dXWM)

[Report an issue](https://github.com/v95503297-svg/practicebot/issues) in English or Russian. Describe the steps with fictional data. Please leave out client messages, private links, keys and logs.

[Telegram channel](https://t.me/HelpMeGreyWolff)　·　[Threads](https://www.threads.com/@helpmegreywolf)　·　[Instagram](https://www.instagram.com/helpmegreywolf/)
