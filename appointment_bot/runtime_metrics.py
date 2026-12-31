"""Bounded process-lifetime timings; never store identities, URLs or messages."""

import threading


NAMES = frozenset({"queue_wait", "calendar_read", "calendar_write"})
_lock = threading.Lock()
_samples = {}


def observe(name, seconds):
    if (not isinstance(name, str) or name not in NAMES or type(seconds) not in (int, float)
            or not 0 <= seconds <= 10**18):
        return
    with _lock:
        sample = _samples.setdefault(name, {"count": 0, "total_seconds": 0.0, "max_seconds": 0.0})
        sample["count"] += 1
        sample["total_seconds"] += seconds
        sample["max_seconds"] = max(sample["max_seconds"], seconds)


def snapshot():
    with _lock:
        return {name: {"count": value["count"], "total_seconds": round(value["total_seconds"], 3),
                       "max_seconds": round(value["max_seconds"], 3)} for name, value in _samples.items()}
