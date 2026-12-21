import json
from urllib.parse import urlencode
from uuid import uuid4

from . import SDK_NAME, __version__


def encode_json(value: object) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode()


def batch_path(project_key: str) -> str:
    return "/v1/batch?" + urlencode({"key": project_key})


def build_event(
    event: str,
    time: int,
    distinct_id: str,
    props: dict[str, object],
    ttl_days: int | None = None,
) -> dict[str, object]:
    item: dict[str, object] = {
        "event": event,
        "time": time,
        "distinct_id": distinct_id,
        "props": props,
    }
    if ttl_days is not None:
        item["ttl_days"] = ttl_days
    return item


def batch_body(events: list[dict[str, object]], dropped: int = 0) -> bytes:
    if not 1 <= len(events) <= 500:
        raise ValueError("batch must contain 1 to 500 events")
    if type(dropped) is not int or dropped < 0:
        raise ValueError("invalid dropped count")
    sdk: dict[str, object] = {"name": SDK_NAME, "version": __version__}
    if dropped:
        sdk["dropped"] = dropped
    return encode_json({"batch_id": str(uuid4()), "sdk": sdk, "events": events})
