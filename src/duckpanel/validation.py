import math
import re
from collections.abc import Callable, Iterable

from .wire import encode_json

RESERVED = {
    "$error",
    "$group_set",
    "$timing",
    "$app_start",
    "$screen_load",
    "$web_vitals",
    "$hang",
    "$frame_stats",
    "$network_stats",
}


_RESERVED_PROPS = {
    "$session_start",
    "$groups",
    "$referrer_host",
    "$utm_source",
    "$utm_medium",
    "$utm_campaign",
    "$utm_term",
    "$utm_content",
}


def valid_group_type(name: object) -> bool:
    return isinstance(name, str) and re.fullmatch(r"[a-z0-9_]{1,40}", name) is not None


def valid_group(name: object, group_id: object) -> bool:
    return (
        valid_group_type(name)
        and isinstance(group_id, str)
        and 1 <= len(group_id) <= 255
    )


def valid_groups(groups: object) -> bool:
    return (
        isinstance(groups, dict)
        and len(groups) <= 5
        and all(valid_group(k, v) for k, v in groups.items())
    )


def drop_reserved(
    props: dict[str, object], warn: Callable[[str], None]
) -> dict[str, object]:
    clean = props.copy()
    for name in props:
        if name in _RESERVED_PROPS:
            warn(f"duckpanel: {name} is reserved")
            del clean[name]
    return clean


def _within_depth(value: object, remaining: int = 3) -> bool:
    children: Iterable[object]
    if isinstance(value, dict):
        children = value.values()
    elif isinstance(value, (list, tuple)):
        children = value
    else:
        return True
    return remaining > 0 and all(
        _within_depth(child, remaining - 1) for child in children
    )


def _reason(name: object, props: object, internal: bool) -> str | None:
    if not isinstance(name, str) or not 1 <= len(name) <= 255:
        return "event name must contain 1 to 255 characters"
    if not internal and name in RESERVED:
        return f"{name} is reserved"
    if not isinstance(props, dict):
        return "properties must be an object"
    if len(props) > 255:
        return "more than 255 properties"
    try:
        name.encode()
        for key, value in props.items():
            if not isinstance(key, str):
                return "property names must be strings"
            key.encode()
            if not _within_depth(value):
                return "property value exceeds depth 3"
            if len(encode_json(value)) > 8192:
                return "property value exceeds 8192 bytes"
    except (TypeError, ValueError, OverflowError, RecursionError):
        return "event cannot be encoded as JSON"
    return None


def valid_track(
    name: object,
    merged_props: object,
    warn: Callable[[str], None],
    *,
    internal: bool = False,
) -> bool:
    reason = _reason(name, merged_props, internal)
    if reason:
        warn(f"duckpanel: {reason}")
        return False
    return True


def elapsed_ms(start: float, end: float) -> int:
    elapsed = (end - start) * 1000
    if not 0 <= elapsed <= 86_400_000:
        raise ValueError
    return math.floor(elapsed + 0.5)
