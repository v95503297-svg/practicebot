from appointment_bot.handlers import (
    appointment_handlers,
    booking_handlers,
    cancellation_handlers,
    profile_deletion_handlers,
    profile_edit_handlers,
    profile_registration_handlers,
    reminder_handlers,
    user_profile_handlers,
)
from appointment_bot import (
    broadcast_delivery,
    broadcast_models,
    broadcast_repository,
    broadcast_service,
    broadcasts,
)


def test_appointment_handler_facade_keeps_public_callbacks_compatible():
    assert appointment_handlers.handle_date_callback is booking_handlers.handle_date_callback
    assert appointment_handlers.handle_time_callback is booking_handlers.handle_time_callback
    assert (
        appointment_handlers.initiate_date_selection_for_booking
        is booking_handlers.initiate_date_selection_for_booking
    )
    assert (
        appointment_handlers.handle_cancel_callback
        is cancellation_handlers.handle_cancel_callback
    )
    assert (
        appointment_handlers.initiate_cancel_flow
        is cancellation_handlers.initiate_cancel_flow
    )
    assert (
        appointment_handlers.handle_reminder_hour_selection
        is reminder_handlers.handle_reminder_hour_selection
    )
    assert (
        appointment_handlers.handle_reminder_hour_text_input
        is reminder_handlers.handle_reminder_hour_text_input
    )


def test_user_profile_handler_facade_keeps_public_callbacks_compatible():
    assert (
        user_profile_handlers._display_user_info_menu
        is profile_edit_handlers._display_user_info_menu
    )
    assert (
        user_profile_handlers.handle_edit_info_menu_choice
        is profile_edit_handlers.handle_edit_info_menu_choice
    )
    assert (
        user_profile_handlers.handle_name
        is profile_registration_handlers.handle_name
    )
    assert (
        user_profile_handlers.handle_tg_username_input
        is profile_registration_handlers.handle_tg_username_input
    )
    assert (
        user_profile_handlers.handle_delete_confirmation
        is profile_deletion_handlers.handle_delete_confirmation
    )


def test_broadcast_facade_keeps_public_types_compatible():
    assert broadcasts.BroadcastService is broadcast_service.BroadcastService
    assert broadcasts.BroadcastRepository is broadcast_repository.BroadcastRepository
    assert broadcasts.BroadcastDelivery is broadcast_delivery.BroadcastDelivery
    assert broadcasts.BroadcastProgress is broadcast_models.BroadcastProgress
    assert (
        broadcasts.format_broadcast_progress
        is broadcast_models.format_broadcast_progress
    )
