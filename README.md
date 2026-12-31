# PracticeBot · Telegram Appointment Scheduler

**[Попробовать по-русски](https://v95503297-svg.github.io/practicebot/#ru)**　·　[Русская инструкция](README.ru.md)　·　[Try the demo](https://v95503297-svg.github.io/practicebot/#en)　·　[Download ZIP](https://github.com/v95503297-svg/practicebot/archive/refs/tags/v0.1.0.zip)

A client needs to move Wednesday’s appointment to Thursday. They choose a new time in Telegram. Their Wednesday appointment stays on the calendar until they confirm the change. Then PracticeBot moves the meeting in Google Calendar and makes Wednesday available again.

[![Anna picks a new time on Thursday while her original Wednesday appointment is still on the practitioner’s calendar.](docs/booking-en.svg)](https://v95503297-svg.github.io/practicebot/#en)

[Book a session, move it and cancel it](https://v95503297-svg.github.io/practicebot/#en) using a fictional schedule. No sign-in required. You can also open `docs/index.html` offline after extracting the ZIP.

## How it works

1. **Mark your availability.** Create one event per opening in a dedicated Google calendar. The default title is `Свободно`. You can change it in your profile. Gaps between appointments stay private.
2. **Let clients pick a time.** PracticeBot checks availability again when a client confirms. If nothing fits, they can join the waitlist. Notifications leave the decision to book with the client.
3. **Keep the appointment up to date.** Clients can choose a time zone, set reminders and manage upcoming visits. Recurring appointments become available after the first completed session.

Each installation is for one practitioner. The default wording is for a psychology practice. You can edit the public profile, fees, cancellation terms and first-visit message. PracticeBot does not take payments from clients.

## Quick start

**The Telegram interface is in Russian.** The demo and setup guides are in English and Russian. To run the bot you need Python 3.13, your own Telegram bot, a separate Google calendar and a computer or server that stays online.

- **Guided setup with Codex.** [Download](https://github.com/v95503297-svg/practicebot/archive/refs/tags/v0.1.0.zip) and extract the ZIP. Open the folder containing `AGENTS.md` in Codex and paste the request below. Fill in all credentials locally yourself.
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
