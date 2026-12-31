# Building the English edition

For a ready-to-use copy, [download the English ZIP](https://github.com/v95503297-svg/practicebot/releases/download/v0.2.0/PracticeBot-0.2.0-en.zip) and follow SETUP.md. For the Russian edition use the [repository archive](https://github.com/v95503297-svg/practicebot/archive/refs/tags/v0.2.0.zip). Keep each installation in a separate directory, with its own calendar and database.

## Rebuild from the source archive

Use Python 3.13 in a clean checkout. Choose an output directory that does not yet exist.

```sh
python -B -X utf8 build_english.py ../practicebot-en
```

The builder reads the source files listed in `sources.json` and static installation templates. It substitutes English text from `en.json` at build time. No translation service is involved. Client input, profile text and existing bookings are never sent for translation. Some diagnostic logs, comments and docstrings retain their original language.

The builder checks for missing and unused translations, changed placeholders and invalid syntax. It compares the resulting Python syntax tree with the expected localized tree. The English package includes offline tests for setup, navigation, reminders and calendar operations. To run them, use the steps in [SETUP.md](../SETUP.md) from inside the generated directory.

When adding a module, update `sources.json`. Keep new static messages in the translation catalog, preserve formatting fields and test both editions. Calendar markers and some input labels differ between editions. This builder is for fresh installations and does not migrate existing calendars.

The [individual practice license](../LICENSE.md) also applies to the English build.
