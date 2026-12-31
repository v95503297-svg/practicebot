from appointment_bot import database, database_models, repositories


def test_database_facade_keeps_model_and_repository_imports_compatible():
    assert database.Base is database_models.Base
    assert database.Client is database_models.Client
    assert database.RecurringBooking is database_models.RecurringBooking
    assert database.Broadcast is database_models.Broadcast
    assert database.BroadcastRecipient is database_models.BroadcastRecipient
    assert database.ClientRepository is repositories.ClientRepository
    assert (
        database.RecurringBookingRepository
        is repositories.RecurringBookingRepository
    )
    assert database.SentReminderRepository is repositories.SentReminderRepository
    assert database.DatabaseOperationError is repositories.DatabaseOperationError
