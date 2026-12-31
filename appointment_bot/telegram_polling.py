"""Observe polling failures without changing Telegram's retry semantics."""

from dataclasses import dataclass
import time

from telegram.error import BadRequest, NetworkError, TelegramError
from telegram.ext import ExtBot

from .admin_alerts import ALERT_AFTER_SECONDS


@dataclass(frozen=True)
class PollingFailure:
    transient: bool
    count: int
    duration: float
    started_at: float | None = None

    @property
    def persistent(self) -> bool:
        return self.count >= 2 and self.duration >= ALERT_AFTER_SECONDS


def polling_failure(error: BaseException | None) -> PollingFailure | None:
    failure = getattr(error, "_appointment_polling_failure", None)
    return failure if isinstance(failure, PollingFailure) else None


class PollingBot(ExtBot):
    """Tag only getUpdates errors; a successful empty poll also ends an outage.

    Reraise the original exception: PTB treats TimedOut, RetryAfter and invalid
    credentials differently. Never retry writes or infer polling from update=None.
    """

    __slots__ = ("_polling_failure_count", "_polling_failure_started", "_polling_failure_kind")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._polling_failure_count = 0
        self._polling_failure_started = None
        self._polling_failure_kind = None

    async def get_updates(self, *args, **kwargs):
        try:
            updates = await super().get_updates(*args, **kwargs)
        except TelegramError as error:
            # BadRequest inherits NetworkError, but is not a transient outage.
            transient = isinstance(error, NetworkError) and not isinstance(error, BadRequest)
            kind = NetworkError if transient else type(error)
            now = time.monotonic()
            if self._polling_failure_kind is not kind:
                self._polling_failure_kind = kind
                self._polling_failure_started = now
                self._polling_failure_count = 0
            self._polling_failure_count += 1
            error._appointment_polling_failure = PollingFailure(
                transient, self._polling_failure_count, now - self._polling_failure_started, self._polling_failure_started,
            )
            raise
        self._polling_failure_count = 0
        self._polling_failure_started = None
        self._polling_failure_kind = None
        return updates
