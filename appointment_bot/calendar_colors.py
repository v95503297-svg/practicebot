"""Calendar styling shared by bookings, moves and maintenance."""

# Google Calendar calls event color 4 Flamingo:
# https://developers.google.com/apps-script/reference/calendar/event-color
BOOKING_COLOR_ID = "4"
FREE_COLOR_PROPERTY = "bot_free_color_id"
DEFAULT_COLOR = "default"


def remember_free_color(color_id):
    """Extended properties are strings; distinguish calendar default from a color."""
    return color_id if (isinstance(color_id, str) and color_id.isascii()
                        and color_id.isdigit() and len(color_id) <= 32) else DEFAULT_COLOR


def restored_color(event):
    """PUT without colorId restores calendar default, including legacy bookings."""
    saved = (event.get("extendedProperties") or {}).get("private", {}).get(FREE_COLOR_PROPERTY)
    color = remember_free_color(saved)
    return {"colorId": color} if color != DEFAULT_COLOR else {}


def current_color(event):
    """Snapshot a free slot's explicit color for transfer rollback."""
    color = remember_free_color(event.get("colorId"))
    return {"colorId": color} if color != DEFAULT_COLOR else {}
