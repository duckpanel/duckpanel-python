from __future__ import annotations

import atexit
import hashlib
import json
import locale
import math
import platform
import random
import sys
import threading
import time
from collections import deque
from contextlib import suppress
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from types import MethodType, TracebackType
from typing import Any
from uuid import uuid4

from . import errors, storage, transport
from .endpoint import resolve_endpoint
from .ttl import event_ttl_days, valid_ttl
from .validation import (
    drop_reserved,
    elapsed_ms,
    valid_group_type,
    valid_groups,
    valid_track,
)
from .wire import batch_body, batch_path, build_event, encode_json


@dataclass(eq=False)
class Batch:
    body: bytes
    count: int
    attempts: int = 0
    due: float = 0


def now_ms() -> int:
    return time.time_ns() // 1000000


def _host_version() -> str | None:
    try:
        package = getattr(sys.modules.get("__main__"), "__package__", None)
        if package:
            names = metadata.packages_distributions().get(package.split(".")[0], [])
            if len(names) == 1 and names[0].lower() != "duckpanel":
                return metadata.version(names[0])
    except (ImportError, OSError, ValueError, TypeError, AttributeError):
        return None
    return None


def automatic_properties(version: object) -> dict[str, object]:
    system = platform.system().lower()
    os_name = "macos" if system == "darwin" else system or "python"
    props: dict[str, object] = {
        "$platform": os_name,
        "$os": os_name,
        "$os_version": platform.mac_ver()[0] or platform.release()
        if os_name == "macos"
        else platform.release(),
    }
    if not isinstance(version, str) or not version.strip():
        version = _host_version()
    if isinstance(version, str) and version.strip():
        props["$app_version"] = version
    try:
        language = locale.getlocale()[0]
        if language and language not in {"C", "POSIX"}:
            props["$locale"] = language.split("@")[0].replace("_", "-")
    except (ValueError, locale.Error):
        pass
    return props


class _Warnings:
    _logger: Any

    def _warn(self, message: str) -> None:
        try:
            if callable(self._logger):
                self._logger(message)
            else:
                print(message, file=sys.stderr)
        except Exception:  # noqa: BLE001 - logger failures must stay isolated
            return


class _Delivery(_Warnings):
    def _setting(
        self,
        options: dict[str, Any],
        name: str,
        default: float,
        low: float,
        high: float,
    ) -> float:
        value = options.get(name, default)
        if type(value) not in (float, int) or (
            isinstance(value, float) and not math.isfinite(value)
        ):
            self._warn(f"duckpanel: invalid {name}, using default")
            return default
        if not low <= value <= high:
            self._warn(f"duckpanel: {name} clamped to {low}–{high}")
        return min(high, max(low, value))

    def __init__(self, project_key: str, **options: Any) -> None:
        self._logger = options.get("logger")

        self.flush_at = int(self._setting(options, "flush_at", 50, 1, 500))
        self.flush_interval = self._setting(options, "flush_interval", 10, 1, 600)
        self.max_queued_events = int(
            self._setting(options, "max_queued_events", 10000, 100, 100000)
        )
        self.request_timeout = self._setting(
            options, "request_timeout", 30, 0.001, threading.TIMEOUT_MAX
        )
        self._ttl = valid_ttl(options.get("ttl"), now_ms(), self._warn)
        self._lock = threading.Condition()
        self._closed = False
        self._queue: list[dict[str, object]] = []
        self._outbox: list[Batch] = []
        self._dropped = 0
        self._before_send = options.get("before_send")
        self._limiter = errors.Limiter()
        self._error_fields = {"$environment": "production"}
        for name in ("environment", "release", "debug_id", "update_id"):
            value = options.get(name)
            if isinstance(value, str) and value:
                self._error_fields["$" + name] = errors.cut(value)
        self._release_fields = {
            key: value
            for key, value in self._error_fields.items()
            if key in ("$release", "$update_id")
            or (key == "$environment" and value != "production")
        }
        self._deadline = time.monotonic()
        self._snapshot_deadline: float | None = None
        endpoint = resolve_endpoint(options.get("endpoint"), self._warn)
        if endpoint is None:
            self._closed = True
            return
        try:
            if not isinstance(project_key, str) or not project_key:
                raise ValueError
            self._url = endpoint + batch_path(project_key)
        except ValueError:
            self._warn("duckpanel: project_key required")
            self._closed = True
            return

    def _save(self) -> None:
        """Device clients persist delivery changes here."""

    def _trim(self) -> None:
        excess = (
            len(self._queue)
            + sum(b.count for b in self._outbox)
            - self.max_queued_events
        )
        while excess > 0 and self._outbox:
            count = self._outbox.pop(0).count
            self._dropped += count
            excess -= count
        if excess > 0:
            del self._queue[:excess]
            self._dropped += excess

    def _build(self) -> None:
        while self._queue:
            events = self._queue[: self.flush_at]
            del self._queue[: self.flush_at]
            self._outbox.append(Batch(batch_body(events, self._dropped), len(events)))
            self._dropped = 0

    def _run(self) -> None:
        while True:
            with self._lock:
                if self._closed:
                    return
                now = time.monotonic()
                if self._queue and self._deadline <= now:
                    self._build()
                    self._save()
                elif (
                    self._snapshot_deadline is not None
                    and self._snapshot_deadline <= now
                ):
                    self._save()
                batch = min(self._outbox, key=lambda b: b.due, default=None)
                if batch is None or batch.due > now:
                    deadlines = [self._deadline] if self._queue else []
                    if self._snapshot_deadline is not None:
                        deadlines.append(self._snapshot_deadline)
                    if batch:
                        deadlines.append(batch.due)
                    self._lock.wait(min(deadlines) - now if deadlines else None)
                    continue
            retry = transport.should_retry(self._url, batch.body, self.request_timeout)
            with self._lock:
                if self._closed:
                    return
                if batch in self._outbox:
                    if retry:
                        delay = min(300, 2 ** min(9, batch.attempts)) * random.uniform(
                            0.8, 1.2
                        )
                        batch.due = time.monotonic() + delay
                        batch.attempts += 1
                    else:
                        self._outbox.remove(batch)
                    self._save()
                self._lock.notify_all()

    def flush(self, timeout: float | None = None) -> bool:
        """Wait for one attempt per currently due batch, leaving retries scheduled."""
        with self._lock:
            if self._closed:
                return False
            if timeout is not None and (
                type(timeout) not in (int, float)
                or not 0 <= timeout <= threading.TIMEOUT_MAX
            ):
                self._warn("duckpanel: invalid flush timeout")
                return False
            if self._queue:
                self._build()
                self._save()
            now = time.monotonic()
            pending = {b: b.attempts for b in self._outbox if b.due <= now}
            self._lock.notify_all()
            return self._lock.wait_for(
                lambda: (
                    self._closed
                    or not any(pending.get(b) == b.attempts for b in self._outbox)
                ),
                timeout,
            )


class Client(_Delivery):
    def __init__(
        self, project_key: str, *, endpoint: str | None = None, **options: Any
    ) -> None:
        super().__init__(project_key, endpoint=endpoint, **options)
        self._performance = dict.fromkeys(
            ("app_start", "screen_load", "web_vitals", "hangs", "frames", "network"),
            True,
        )
        performance = options.get("performance")
        if performance is not None:
            if isinstance(performance, dict) and all(
                key in self._performance and isinstance(value, bool)
                for key, value in performance.items()
            ):
                self._performance.update(performance)
            else:
                self._warn("duckpanel: invalid performance, using defaults")

        rate = options.get("performance_sample_rate", 1)
        if type(rate) not in (float, int) or (
            isinstance(rate, float) and math.isnan(rate)
        ):
            self._warn("duckpanel: invalid performance_sample_rate, using 1")
            rate = 1
        elif not 0 <= rate <= 1:
            self._warn("duckpanel: performance_sample_rate clamped to 0–1")
            rate = min(1, max(0, rate))
        self._performance_sample_rate = rate
        self._sample: float | None = None

        self._distinct_id = str(uuid4())
        self._anon_id = self._distinct_id
        self._session = str(uuid4())
        self._marked: str | None = None
        self._last: int | None = None
        self._groups: dict[str, str] = {}
        self._super: dict[str, object] = {}
        self._auto = automatic_properties(options.get("app_version"))
        self._auto.update(self._release_fields)
        self._clock = time.monotonic
        self._timers: dict[str, float] = {}
        self._screen: str | None = None
        self._trail: deque[dict[str, object]] = deque(maxlen=100)
        self._hooks_enabled = options.get("capture_errors") is True
        self._choice: bool | None = None
        self._out = options.get("opt_out_by_default") is True
        self._journal_seq = 0
        self._path: Path | None = None
        if self._closed:
            return
        try:
            directory = options.get("storage_directory")
            root = (
                Path(directory)
                if directory is not None
                else storage.default_directory()
            )
            self._path = root / (
                hashlib.sha256(project_key.encode()).hexdigest() + ".json"
            )
            self._restore()
        except (OSError, TypeError, ValueError, RuntimeError, KeyError, AttributeError):
            self._warn("duckpanel: cannot load state, starting empty")
        if self._sample is None:
            self._sample = random.random()
        if self._out:
            self._discard()
        self._trim()
        self._build()
        self._save()
        self._worker = threading.Thread(target=self._run, daemon=True)
        self._worker.start()
        atexit.register(self.close)
        if self._hooks_enabled:
            self._previous = sys.excepthook
            self._previous_thread = threading.excepthook
            self._hook = self._uncaught
            self._thread_hook = self._uncaught_thread
            sys.excepthook = self._hook
            threading.excepthook = self._thread_hook

    def _uncaught(
        self, kind: type[BaseException], exc: BaseException, tb: TracebackType | None
    ) -> Any:
        with suppress(Exception):
            if isinstance(exc, Exception):
                self._capture(exc, None, handled=False, fatal=True)
        return self._previous(kind, exc, tb)

    def _uncaught_thread(self, args: threading.ExceptHookArgs) -> Any:
        with suppress(Exception):
            if isinstance(args.exc_value, Exception):
                self._capture(args.exc_value, None, handled=False)
        return self._previous_thread(args)

    def _restore_hooks(self) -> None:
        # An earlier client may have closed while this client was on top.
        if sys.excepthook is self._hook:
            main = self._previous
            while (
                isinstance(main, MethodType)
                and main.__func__ is Client._uncaught
                and isinstance(main.__self__, Client)
                and main.__self__._closed
            ):
                main = main.__self__._previous
            sys.excepthook = main
        if threading.excepthook is self._thread_hook:
            thread = self._previous_thread
            while (
                isinstance(thread, MethodType)
                and thread.__func__ is Client._uncaught_thread
                and isinstance(thread.__self__, Client)
                and thread.__self__._closed
            ):
                thread = thread.__self__._previous_thread
            threading.excepthook = thread

    def _restore(self) -> None:
        if self._path is None:
            return
        if self._path.exists():
            self._restore_snapshot(self._path)
        journal = self._path.with_suffix(".journal")
        if not journal.exists():
            return
        warned = False
        with journal.open("rb") as stream:
            for line in stream:
                try:
                    entry = json.loads(line)
                except (ValueError, RecursionError):
                    if not line.endswith(b"\n"):
                        break
                    entry = None
                try:
                    seq = entry["seq"]
                    item = entry["event"]
                    if (
                        type(seq) is not int
                        or seq < 1
                        or not isinstance(item, dict)
                        or not isinstance(item.get("event"), str)
                        or not item["event"]
                        or type(item.get("time")) is not int
                        or not isinstance(item.get("distinct_id"), str)
                        or not isinstance(item.get("props"), dict)
                        or ("ttl_days" in item and type(item["ttl_days"]) is not int)
                    ):
                        raise ValueError
                    encode_json(item)
                except (TypeError, KeyError, ValueError, RecursionError):
                    if not warned:
                        self._warn("duckpanel: unreadable journal entry")
                        warned = True
                    continue
                if seq > self._journal_seq:
                    self._journal_seq = seq
                    self._queue.append(item)
                    self._trim()

    def _restore_snapshot(self, path: Path) -> None:
        state = json.loads(path.read_bytes())
        seq = state.get("journal_seq", 0)
        if type(seq) is not int or seq < 0:
            raise ValueError
        self._journal_seq = seq
        choice = state.get("opt_out")
        if choice is not None:
            if not isinstance(choice, bool):
                raise ValueError
            self._choice = self._out = choice
        queue = state["queue"]
        dropped = state["dropped"]
        identity = state["distinct_id"]
        if (
            not isinstance(identity, str)
            or not identity
            or type(dropped) != int
            or dropped < 0
            or not isinstance(queue, list)
            or not all(isinstance(e, dict) for e in queue)
        ):
            raise ValueError
        batches = []
        for entry in state["outbox"]:
            body = entry["body"].encode()
            events = json.loads(body)["events"]
            attempts = entry["attempts"]
            if (
                not isinstance(events, list)
                or not 1 <= len(events) <= 500
                or type(attempts) != int
                or attempts < 0
            ):
                raise ValueError
            batches.append(Batch(body, len(events), attempts))
        anon = state.get("anon_id", identity)
        registered = state.get("super", {})
        if not isinstance(anon, str) or not anon or not isinstance(registered, dict):
            raise ValueError
        groups = state.get("groups", {})
        if not valid_groups(groups):
            raise ValueError
        encode_json([queue, registered, anon, identity, groups])
        sample = state.get("sample")
        if isinstance(sample, float) and 0 <= sample < 1:
            self._sample = sample
        self._anon_id = anon
        self._super = drop_reserved(registered, lambda _: None)
        self._groups = groups
        self._queue, self._outbox, self._dropped, self._distinct_id = (
            queue,
            batches,
            dropped,
            identity,
        )

    def _save(self) -> None:
        self._snapshot_deadline = None
        if self._path is None:
            return
        try:
            storage.save(
                self._path,
                encode_json(
                    {
                        "journal_seq": self._journal_seq,
                        "sample": self._sample,
                        "queue": self._queue,
                        "anon_id": self._anon_id,
                        "super": self._super,
                        "groups": self._groups,
                        "opt_out": self._choice,
                        "dropped": self._dropped,
                        "distinct_id": self._distinct_id,
                        "outbox": [
                            {"body": b.body.decode(), "attempts": b.attempts}
                            for b in self._outbox
                        ],
                    }
                ),
            )
            journal = self._path.with_suffix(".journal")
            if journal.exists():
                journal.write_bytes(b"")
        except (OSError, ValueError):
            self._save_failed()

    def _append(self, item: dict[str, object]) -> None:
        if self._path is None:
            return
        self._journal_seq += 1
        try:
            line = encode_json({"seq": self._journal_seq, "event": item})
            with self._path.with_suffix(".journal").open("ab") as journal:
                journal.write(line + b"\n")
        except (OSError, ValueError):
            self._save_failed()

    def _save_failed(self) -> None:
        self._path = None
        self._warn("duckpanel: cannot save state, continuing in memory")

    @property
    def distinct_id(self) -> str:
        with self._lock:
            return self._distinct_id

    def identify(self, user_id: str) -> None:
        with self._lock:
            if self._closed or self._out:
                return
            if (
                not isinstance(user_id, str)
                or not user_id.strip()
                or user_id.encode(errors="replace").decode() != user_id
            ):
                self._warn("duckpanel: invalid user id")
                return
            if user_id == self._distinct_id:
                return
            self._distinct_id = user_id
            self.track("$identify", {"$anon_distinct_id": self._anon_id})
            self._save()

    def register(self, properties: dict[str, object]) -> None:
        with self._lock:
            if self._closed or self._out:
                return
            if isinstance(properties, dict):
                properties = drop_reserved(properties, self._warn)
            if valid_track("register", properties, self._warn):
                self._super.update(json.loads(encode_json(properties)))
                self._save()

    def _update(self, event: str, properties: dict[str, object]) -> None:
        with self._lock:
            if self._closed or self._out:
                return
            if not isinstance(properties, dict):
                self._warn("duckpanel: properties must be an object")
                return
            self.track(event, {event: properties})

    def set_user_properties(self, properties: dict[str, object]) -> None:
        self._update("$set", properties)

    def set_once(self, properties: dict[str, object]) -> None:
        self._update("$set_once", properties)

    def increment(self, name: str, by: float = 1) -> None:
        with self._lock:
            if self._closed or self._out:
                return
            if not isinstance(name, str) or not name or type(by) not in (int, float):
                self._warn("duckpanel: invalid increment")
                return
            self._update("$add", {name: by})

    def reset(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._distinct_id = self._anon_id = str(uuid4())
            self._session = str(uuid4())
            self._last = None
            self._super.clear()
            self._groups.clear()
            self._trail.clear()
            self._save()

    def has_opted_out(self) -> bool:
        with self._lock:
            return self._out

    def _discard(self) -> None:
        self._timers.clear()
        self._limiter = errors.Limiter()
        self._queue.clear()
        self._outbox.clear()
        self._dropped = 0
        self._trail.clear()

    def opt_out(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._choice = self._out = True
            self._discard()
            self._save()
            self._lock.notify_all()

    def opt_in(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._choice = self._out = False
            self._trail.clear()
            self._save()

    def _session_for(self, stamp: int) -> str:
        if self._last is not None and stamp - self._last > 1800000:
            return str(uuid4())
        return self._session

    def screen(self, name: str) -> None:
        with self._lock:
            if self._closed:
                return
            if not isinstance(name, str) or not name:
                self._warn("duckpanel: screen name required")
                return
            if len(name) > 200:
                name = name[:200]
                self._warn("duckpanel: screen name cut to 200 characters")
            self._screen = name
            if not self._out:
                self._trail.append({"t": now_ms(), "kind": "screen", "message": name})

    def _valid_timer(self, name: str) -> bool:
        if self._closed or self._out:
            return False
        if not isinstance(name, str) or not 1 <= len(name) <= 255:
            self._warn("duckpanel: timer name must contain 1 to 255 characters")
            return False
        return True

    def time(self, name: str) -> None:
        with self._lock:
            if not self._valid_timer(name):
                return
            if name in self._timers:
                self._warn(f"duckpanel: timer {name} restarted")
            elif len(self._timers) >= 100:
                self._warn("duckpanel: too many timers")
                return
            self._timers[name] = self._clock()

    def time_end(self, name: str, props: dict[str, object] | None = None) -> None:
        with self._lock:
            if not self._valid_timer(name):
                return
            start = self._timers.pop(name, None)
            if start is None:
                self._warn(f"duckpanel: timer {name} not running")
                return
            try:
                ms = elapsed_ms(start, self._clock())
                stamp = now_ms()
                session = self._session_for(stamp)
                if props is None:
                    props = {}
                if not isinstance(props, dict) or any(
                    isinstance(k, str) and k.startswith("$") for k in props
                ):
                    raise ValueError
                allowed = {
                    "$platform",
                    "$os",
                    "$os_version",
                    "$app_version",
                    "$device_model",
                    "$release",
                    "$update_id",
                    "$environment",
                }
                merged = {
                    **{k: v for k, v in self._auto.items() if k in allowed},
                    "$session_id": session,
                    **props,
                    "$name": name,
                    "$duration_ms": ms,
                }
                if session != self._marked:
                    merged["$session_start"] = True
                if not valid_track("$timing", merged, self._warn, internal=True):
                    return
                days = event_ttl_days(self._ttl, stamp) if self._ttl else None
                item = build_event(
                    "$timing",
                    stamp,
                    self._distinct_id,
                    json.loads(encode_json(merged)),
                    days,
                )
            except (ValueError, TypeError, RuntimeError, OverflowError):
                self._warn("duckpanel: invalid timing")
                return
            self._enqueue(item, None, session, stamp)

    def group(
        self,
        type: str,
        group_id: str | None = None,
        properties: dict[str, object] | None = None,
    ) -> None:
        with self._lock:
            if self._closed or self._out:
                return
            if not valid_group_type(type):
                self._warn("duckpanel: invalid group type")
                return
            groups = self._groups.copy()
            if group_id is None:
                groups.pop(type, None)
            else:
                groups[type] = group_id
            if not valid_groups(groups):
                self._warn("duckpanel: invalid group id or more than five groups")
                return
            if properties is not None:
                fields: dict[str, object] = {
                    "$group_type": type,
                    "$group_id": group_id,
                    "$set": properties,
                }
                if not valid_track("group", properties, self._warn) or not valid_track(
                    "$group_set", fields, self._warn, internal=True
                ):
                    return
            self._groups = groups
            self._save()
            if group_id is not None and properties is not None:
                self._track("$group_set", fields, None, internal=True)

    def track(
        self,
        event: str,
        properties: dict[str, object] | None = None,
        ttl: object = None,
    ) -> None:
        self._track(event, properties, ttl, internal=False)

    def _track(
        self,
        event: str,
        properties: dict[str, object] | None,
        ttl: object,
        *,
        internal: bool,
    ) -> None:
        with self._lock:
            if self._closed or self._out:
                return
            try:
                stamp = now_ms()
                session = self._session_for(stamp)
                if properties is not None and not isinstance(properties, dict):
                    self._warn("duckpanel: properties must be an object")
                    return
                properties = drop_reserved(properties or {}, self._warn)
                props = {
                    **self._super,
                    **self._auto,
                    "$session_id": session,
                }
                if self._screen is not None:
                    props["$screen_name"] = self._screen
                props.update(properties)
                if self._groups:
                    props["$groups"] = self._groups.copy()
                if session != self._marked:
                    props["$session_start"] = True
                if not valid_track(event, props, self._warn, internal=internal):
                    return
                override = (
                    None if event.startswith("$") else valid_ttl(ttl, stamp, self._warn)
                )
                days = min(
                    (event_ttl_days(t, stamp) for t in (self._ttl, override) if t),
                    default=None,
                )
                snapshot = json.loads(encode_json(props))
                crumb: dict[str, object] = {
                    "t": stamp,
                    "kind": "event",
                    "message": event,
                }
                if properties:
                    crumb["data"] = {key: snapshot[key] for key in properties}
                    if len(encode_json(crumb)) > 2048:
                        del crumb["data"]
                item = build_event(
                    event,
                    stamp,
                    self._distinct_id,
                    snapshot,
                    days,
                )
            except (ValueError, TypeError, RuntimeError, OverflowError):
                self._warn("duckpanel: invalid event")
                return
            self._enqueue(item, crumb, session, stamp)

    def capture_error(
        self, exc: BaseException, context: dict[str, object] | None = None
    ) -> None:
        self._capture(exc, context)

    def _capture(
        self,
        exc: BaseException,
        context: dict[str, object] | None,
        *,
        handled: bool = True,
        fatal: bool = False,
    ) -> None:
        with self._lock:
            if self._closed or self._out:
                return
            try:
                limiter = self._limiter
                fields = self._error_fields
                if self._screen is not None:
                    fields = {**fields, "$screen_name": self._screen}
                report = errors.report_for(
                    exc, context, list(self._trail), fields, device=True
                )
                report["$handled"] = handled
                report["$fatal"] = fatal
                if self._before_send is not None:
                    edited = self._before_send(report)
                    if edited is None:
                        return
                    report = json.loads(encode_json(edited))
                key = errors.normalize(report)
                if self._closed or self._out or limiter is not self._limiter:
                    return
                stamp = now_ms()
                session = self._session_for(stamp)
                repeats = self._limiter.admit(key, stamp)
                if repeats is None:
                    return
                report["$repeats"] = repeats
                if session != self._marked:
                    report["$session_start"] = True
                if self._groups:
                    report["$groups"] = self._groups.copy()
                props = errors.fit(
                    {**self._auto, "$session_id": session, **report}, self._super
                )
                if len(props) > 255:
                    self._warn("duckpanel: more than 255 properties")
                    return
                days = event_ttl_days(self._ttl, stamp) if self._ttl else None
                item = build_event("$error", stamp, self._distinct_id, props, days)
                self._enqueue(
                    item,
                    {"t": stamp, "kind": "event", "message": "$error"},
                    session,
                    stamp,
                )
            except Exception:  # noqa: BLE001 - isolate app hooks and exception formatting
                self._warn("duckpanel: invalid error report or before_send failure")

    def _enqueue(
        self,
        item: dict[str, object],
        crumb: dict[str, object] | None,
        session: str,
        stamp: int,
    ) -> None:
        if not self._queue:
            self._deadline = time.monotonic() + self.flush_interval
        self._session, self._last = session, stamp
        self._marked = session
        if crumb is not None:
            self._trail.append(crumb)
        self._queue.append(item)
        self._trim()
        self._append(item)
        if len(self._queue) >= self.flush_at:
            self._build()
            self._save()
        elif item["event"] == "$error":
            self._save()
        elif self._path is not None and self._snapshot_deadline is None:
            self._snapshot_deadline = time.monotonic() + 0.1
        self._lock.notify_all()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self.flush(5)
            self._closed = True
            self._lock.notify_all()
            if self._hooks_enabled:
                self._restore_hooks()
            atexit.unregister(self.close)


_default: Client | None = None
_init_lock = threading.Lock()


def init(project_key: str, **options: Any) -> Client:
    global _default
    with _init_lock:
        if _default is None:
            client = Client(project_key, **options)
            if not client._closed:
                _default = client
            return client
        else:
            _default._warn("duckpanel: already initialized")
        return _default


class _Uninitialized(_Warnings):
    def __init__(self, logger: Any) -> None:
        self._logger = logger

    def _ignore(self, *args: object, **kwargs: object) -> bool:
        self._warn("duckpanel: call init before using the client")
        return False

    def time(self, name: str) -> None:
        self._ignore()

    def time_end(self, name: str, props: dict[str, object] | None = None) -> None:
        self._ignore()

    group = _ignore
    screen = time
    track = identify = register = set_user_properties = set_once = increment = _ignore
    reset = opt_in = opt_out = has_opted_out = capture_error = flush = close = _ignore


def default_client(*, logger: Any = None) -> Client | _Uninitialized:
    """Get the current client, or a warning-only placeholder before init."""
    with _init_lock:
        return _default if _default is not None else _Uninitialized(logger)
