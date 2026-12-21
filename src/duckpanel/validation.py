from collections.abc import Callable, Iterable

from .wire import encode_json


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


def _reason(name: object, props: object) -> str | None:
    if not isinstance(name, str) or not 1 <= len(name) <= 255:
        return "event name must contain 1 to 255 characters"
    if name == "$error":
        return "$error is reserved for error capture"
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
    name: object, merged_props: object, warn: Callable[[str], None]
) -> bool:
    reason = _reason(name, merged_props)
    if reason:
        warn(f"duckpanel: {reason}")
        return False
    return True
