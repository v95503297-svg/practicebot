"""Time thresholds for technical notifications sent to the administrator."""

from dataclasses import dataclass
from functools import wraps


ALERT_AFTER_SECONDS = 5 * 60
# For errors with no periodic probe, a quiet spell separates unrelated failures.
ACTION_ERROR_GAP_SECONDS = 90


class CheckedFailures:
    """Track independently sampled faults and acknowledge only delivered transitions."""

    def __init__(self):
        self.started = {}
        self.reported = frozenset()

    def observe(self, failed, now, *, scheduled=True):
        self.started = {key: self.started.get(key, now) for key in failed if scheduled or key in self.started}
        confirmed = frozenset(key for key, start in self.started.items() if now - start >= ALERT_AFTER_SECONDS)
        if confirmed - self.reported:
            return confirmed
        if not failed and self.reported:
            return frozenset()
        return None


@dataclass
class ErrorEpisode:
    started: float
    last_seen: float
    max_gap: float
    next_send: float
    announced: bool = False
    ended: bool = False


def callback_origin(callback):
    return (getattr(callback, "__module__", None), getattr(callback, "__qualname__", type(callback).__qualname__))


def record_success(application, source, callback):
    episodes = getattr(application, "bot_data", {}).get("error_notification_episodes")
    if episodes:
        origin = callback_origin(callback)
        for (kind, location, _), episode in episodes.items():
            if kind == source and location == origin:
                episode.ended = True


def observed_job(callback):
    @wraps(callback)
    async def run(context):
        result = await callback(context)
        record_success(getattr(context, "application", None), "job", callback)
        return result
    return run


def reserve_error_notice(episodes, key, now, cooldown, *, max_gap=ACTION_ERROR_GAP_SECONDS, polling=None):
    """A fresh failure confirms persistence. Never replay a client action to test it."""
    for old_key, old in list(episodes.items()):
        if old_key != key and now - old.last_seen > old.max_gap and now >= old.next_send:
            del episodes[old_key]
    previous = episodes.get(key)
    if polling is not None:
        # An empty successful getUpdates also starts a new episode. PTB may have
        # handled earlier retries itself before it dispatches the first exception.
        started = polling.started_at if polling.started_at is not None else now - polling.duration
        max_gap = float("inf")  # getUpdates supplies its own authoritative episode boundary.
        new_episode = previous is None or previous.started != started
    else:
        started = now
        new_episode = previous is None or previous.ended or now - previous.last_seen > max_gap
    if new_episode:
        episode = ErrorEpisode(started, now, max_gap, previous.next_send if previous else now)
        episodes[key] = episode
    else:
        episode = previous
        episode.last_seen = now
    confirmed = polling.persistent if polling is not None else now - episode.started >= ALERT_AFTER_SECONDS
    if not confirmed or episode.announced or now < episode.next_send:
        return None
    # Reserve synchronously so overlapping PTB callbacks cannot send duplicates.
    episode.announced = True
    episode.next_send = now + cooldown
    return episode
