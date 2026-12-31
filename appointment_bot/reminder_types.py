"""Store reminder hours, preserving whole-hour values in existing snapshots."""

from sqlalchemy import Float
from sqlalchemy.types import TypeDecorator


class ReminderHours(TypeDecorator):
    """Support quarter-hour reminders without changing historical Python values."""

    impl = Float
    cache_ok = True

    def process_result_value(self, value, dialect):
        if type(value) is float and value.is_integer():
            return int(value)
        return value
