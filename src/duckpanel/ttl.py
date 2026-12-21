from calendar import monthrange
from collections.abc import Callable
from datetime import date, datetime, timezone

TTL_WARNING = "duckpanel: ttl must be { months, weeks, days } in whole numbers, adding up to 1 to 3650 days; ignored"
MAX_DAYS = 3650


def ttl_days(ttl: dict[str, int], time_ms: int) -> int:
    start = datetime.fromtimestamp(time_ms // 1000, timezone.utc).date()
    years, month_index = divmod(start.month - 1 + ttl.get("months", 0), 12)
    year, month = start.year + years, month_index + 1
    end = date(year, month, min(start.day, monthrange(year, month)[1]))
    return (end - start).days + 7 * ttl.get("weeks", 0) + ttl.get("days", 0)


def event_ttl_days(ttl: dict[str, int], time_ms: int) -> int:
    return min(MAX_DAYS, max(1, ttl_days(ttl, time_ms)))


def valid_ttl(
    value: object, now_ms: int, warn: Callable[[str], None]
) -> dict[str, int] | None:
    if value is None:
        return None
    if (
        isinstance(value, dict)
        and value
        and value.keys() <= {"months", "weeks", "days"}
    ):
        ttl: dict[str, int] = {}
        for key, part in value.items():
            if (
                type(part) not in (int, float)
                or not 0 <= part <= MAX_DAYS
                or int(part) != part
            ):
                break
            ttl[key] = int(part)
        else:
            if 1 <= ttl_days(ttl, now_ms) <= MAX_DAYS:
                return ttl
    warn(TTL_WARNING)
    return None
