"""Only the profile of this installation is used in the public pages."""
from .config import public_profile
from .practice import pages

_sections = pages(public_profile)
TELEGRAM_CHANNEL_URL = public_profile["channel"]
FIRST_SESSION_PREPARATION_TEXT = _sections["preparation"]
FORMAT_AND_COST_TEXT = _sections["terms"]
ABOUT_TEXT = _sections["about"]
EDUCATION_TEXT = _sections["education"]
