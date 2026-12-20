"""How old the newest scan may be before the UI warns that the score is stale (#1413)."""

from src.core.app_config import get_config

KEY = "stale_scan_days"
DEFAULT_DAYS = 7
MAX_DAYS = 365


def stale_after_days() -> int:
    """The instance's ``stale_scan_days``, clamped to [1, 365] (the value is DB-editable and only the PUT route
    validates it), 7 when unset or malformed."""
    try:
        days = int(get_config(KEY, str(DEFAULT_DAYS)))
    except ValueError:
        days = DEFAULT_DAYS
    return min(MAX_DAYS, max(1, days))
