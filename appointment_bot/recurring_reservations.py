"""Check continuing reservations independently of individual skipped or paused dates."""

import json

from sqlalchemy import select

from .database_models import BlockedUser, Client, PendingRecurringOperation, RecurringBooking
from .recurrence import recurring_times
from .repositories import DatabaseOperationError


def other_recurring_times(session, chat_id, *, rules=None):
    if rules is None:
        rules = session.scalars(select(RecurringBooking).join(Client, Client.chat_id == RecurringBooking.chat_id)
            .where(RecurringBooking.chat_id != chat_id, ~RecurringBooking.chat_id.in_(select(BlockedUser.chat_id))))
    keys = set()
    try:
        for rule in rules:
            if rule.chat_id != chat_id:
                keys.update(recurring_times(rule))
        # A replacement can be awaiting Calendar reconciliation after a restart.
        # Its proposed schedule is already spoken for, even before the rule commits.
        for payload in session.scalars(select(PendingRecurringOperation.payload).where(
                PendingRecurringOperation.chat_id != chat_id, PendingRecurringOperation.kind == "replacement")):
            keys.update(recurring_times(json.loads(payload)["new_rule"]))
    except (ValueError, TypeError, KeyError, AttributeError) as error:
        raise DatabaseOperationError("Не удалось проверить занятость регулярного времени.") from error
    return keys
