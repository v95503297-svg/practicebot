import os


# python-telegram-bot 22.2 поддерживает будущий тип timedelta для RetryAfter.
os.environ.setdefault("PTB_TIMEDELTA", "true")
