from __future__ import annotations

import json
import re
import traceback
from collections import OrderedDict, deque
from typing import Any

from .wire import encode_json

Report = dict[str, Any]


class Limiter:
    def __init__(self) -> None:
        self.keys: OrderedDict[str, tuple[list[int], int]] = OrderedDict()

    def admit(self, key: str, now: int) -> int | None:
        cutoff = now - 60000
        times, repeats = self.keys.pop(key, ([], 0))
        if len(self.keys) >= 1000:
            for old, (sent, _) in list(self.keys.items()):
                if sent[-1] <= cutoff:
                    del self.keys[old]
            if len(self.keys) >= 1000:
                self.keys.popitem(last=False)
        times = [t for t in times if t > cutoff]
        if len(times) >= 5:
            self.keys[key] = (times, repeats + 1)
            return None
        self.keys[key] = (times + [now], 0)
        return repeats


def cut(value: str, limit: int = 1024) -> str:
    return value[:limit].encode(errors="replace")[:limit].decode(errors="ignore")


def position(frame: traceback.FrameSummary) -> dict[str, int]:
    result = {}
    if isinstance(frame.lineno, int) and frame.lineno >= 1:
        result["line"] = frame.lineno
    column = getattr(frame, "colno", None)
    if column is not None:
        result["column"] = column
    return result


def device_file(name: str, module: object) -> str | None:
    if name.lower().startswith(("http:", "https:")):
        return name
    path = name.replace("\\", "/")
    if isinstance(module, str) and all(
        part.isidentifier() for part in module.split(".")
    ):
        base = module.replace(".", "/")
        for suffix in (base + ".py", base + "/__init__.py"):
            if path.endswith("/" + suffix):
                return suffix
    clean = path.split("?", 1)[0].split("#", 1)[0]
    leaf = clean.rsplit("/", 1)[-1]
    if not leaf:
        return None
    if re.match(r"(?i)^(file:|[a-z]:/|/)", path) or ".." in clean.split("/"):
        return "/" + leaf
    return name


def report_for(
    exc: BaseException,
    context: object,
    trail: list[Report],
    fields: Report,
    *,
    device: bool = False,
) -> Report:
    frames = []
    modules: deque[object] = deque(maxlen=100)
    if device:
        modules.extend(
            f.f_globals.get("__name__") for f, _ in traceback.walk_tb(exc.__traceback__)
        )
    for frame in reversed(traceback.extract_tb(exc.__traceback__, limit=-100)):
        item: Report = {
            "function": cut(frame.name),
            **position(frame),
            "in_app": "site-packages" not in frame.filename
            and not frame.filename.startswith("<frozen "),
        }
        filename = (
            device_file(frame.filename, modules.pop()) if device else frame.filename
        )
        if filename is not None:
            item["file"] = cut(filename)
        frames.append(item)
    report: Report = {
        **fields,
        "$mechanism": "exception",
        "$error_type": cut(type(exc).__name__),
        "$error_message": cut(str(exc), 8192),
        "$handled": True,
        "$fatal": False,
        "$frames": frames,
        "$trail": trail,
        "$repeats": 0,
    }
    if context is not None:
        if not isinstance(context, dict):
            raise TypeError
        report["$context"] = context
    snapshot: Report = json.loads(encode_json(report))
    return snapshot


def normalize(report: Report) -> str:
    for field in (
        "$error_type",
        "$environment",
        "$release",
        "$debug_id",
        "$update_id",
        "$error_message",
    ):
        if field in report:
            report[field] = cut(
                report[field], 8192 if field == "$error_message" else 1024
            )
    if not isinstance(report.get("$context", {}), dict):
        raise TypeError
    frames = report["$frames"][:100]
    for frame in frames:
        for field in ("file", "function"):
            if field in frame:
                frame[field] = cut(frame[field])
    report["$frames"] = frames
    report["$trail"] = [
        c for c in report["$trail"][-100:] if len(encode_json(c)) <= 2048
    ]
    top = next((f for f in frames if f.get("in_app")), None)
    return json.dumps(
        [report["$error_type"], report["$error_message"], top],
        sort_keys=True,
        ensure_ascii=False,
    )


def fit(report: Report, registered: Report) -> Report:
    combined = {**registered, **report}
    if len(encode_json(combined)) <= 65536:
        return combined
    excess = len(encode_json(report)) - 65536
    for name, index in (("$trail", 0), ("$frames", -1)):
        items = report[name]
        while excess > 0 and items:
            excess -= len(encode_json(items.pop(index))) + int(bool(items))
    if excess > 0:
        report.pop("$context", None)
        if len(encode_json(report)) > 65536:
            raise TypeError
    return report
