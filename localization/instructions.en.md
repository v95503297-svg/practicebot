# PracticeBot · English edition

Work from this directory. Reply in the user's language and guide them one step at a time. The bot runs independently. It needs no access to the author's server, accounts or files.

## Guided setup

Only start setup when requested. Read README.md and SETUP.md. Check the OS, Python 3.13 and a local .venv. Use the following sequence.

1. Use `python -X utf8 prepare.py init` to create missing files. Profile preview uses the standard library. Read practice.example.toml and the public practice.toml only. Preserve previously filled fields.
2. Ask for the public name and Telegram contact, time zone, session format, duration, fee, cancellation terms and an optional channel. Help draft a bio, training and first-meeting notes based on the user's own words. Do not invent qualifications or terms.
3. Edit practice.toml and run `python -X utf8 prepare.py preview`. Show the client view, time zone, availability title and booking limits. Confirm these with the user. Descriptions alone do not change the scheduling rules.
4. Create the project virtual environment, install requirements-dev.txt, run pip check and pytest as in SETUP.md. Diagnose installation issues before changing pinned versions.
5. Help set up a new Telegram bot and a dedicated Google calendar. Use the links in SETUP.md. The user enters credentials privately in a local editor. If needed, show the user how to run `prepare.py owner` themselves in a terminal. Keep the challenge and account ID private.
6. Run the local preflight. Ask before connecting to external services with `--online`. Report stages and errors without secrets. Distinguish simulated checks from live ones.
7. Start the bot only on request. Ensure there is a single process or container using this token. Test with an empty separate calendar and fictional data. Explain stopping, restarting and hosting. Obtain explicit permission before live use, publishing, sending messages, changing a calendar or deploying to a server.

## Privacy and development

Never read out secrets/, data/, .env, logs, databases or backups. Do not send credentials via commands, screenshots, chat or Git. Do not package configured installations. Protect data, including database copies. See SECURITY.md.

Start with appointment_bot/main.py. Profile settings live in practice.py, config.py and therapist_profile.py. Use offline test adapters for Telegram and Google, temporary databases, and `python -X utf8 -m pytest -q`. Preserve local changes, ownership and ETag checks. Keep the original booking until the new one is confirmed. Reconcile uncertain calendar writes before retrying. Preserve recovery queues and operation logs. Back up before migrations and plan rollback.
