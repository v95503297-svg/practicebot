"""Rank published slots by proximity to existing appointments, without reserving them."""

from .calendar_event_types import appointment_source, event_interval


def recommend_nearby_slots(slots: list[dict], events: list[dict]) -> list[dict]:
    """Mark equally closest slots in each local day; keep every slot and its ETag.

    Only client appointments count, not other free slots or personal calendar
    events. Overlaps and malformed intervals cannot become recommendations.
    Client identities never enter the returned slot dictionaries.
    """
    appointments = {}
    for event in events:
        if event.get("status") == "cancelled" or not appointment_source(event.get("summary")):
            continue
        interval = event_interval(event.get("start"), event.get("end"))
        if interval is not None:
            appointments.setdefault(interval[0].date(), []).append(interval)

    distances = []
    for slot in slots:
        interval = event_interval(slot.get("start_obj"), slot.get("end_obj"))
        score = None
        if interval is not None:
            start, end = interval
            neighbors = appointments.get(start.date(), [])
            if neighbors and not any(start < stop and end > begin for begin, stop in neighbors):
                score = (start.date(), min(
                    (start - stop).total_seconds() if start >= stop else (begin - end).total_seconds()
                    for begin, stop in neighbors
                ))
        distances.append(score)

    best = {}
    for score in distances:
        if score is not None:
            day, gap = score
            best[day] = min(best.get(day, gap), gap)
    return [
        {**slot, "recommended": score is not None and score[1] == best[score[0]]}
        for slot, score in zip(slots, distances)
    ]
