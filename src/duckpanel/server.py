from __future__ import annotations

import atexit
import json
import platform
import signal
import sys
import threading
import time as clock
import traceback
from typing import Any

from . import errors
from .client import _Delivery, _host_version, _Warnings, now_ms
from .ttl import event_ttl_days, valid_ttl
from .validation import (
    drop_reserved,
    elapsed_ms,
    valid_group,
    valid_groups,
    valid_track,
)
from .wire import build_event, encode_json

_MISSING = object()
_DEVICE = {
    "$session_id",
    "$session_start",
    "$screen_name",
    "$os",
    "$os_version",
    "$locale",
    "$screen",
    "$device",
    "$device_id",
    "$browser",
    "$device_model",
}
Props = dict[str, Any]


class Timer:
    def __init__(
        self, client: ServerClient | None = None, name: str = "", uid: str = ""
    ):
        self._client = client
        self._name = name
        self._uid = uid
        self._start = client._clock() if client else 0.0
        self._ended = False

    def __enter__(self) -> Timer:  # noqa: PYI034 - Python 3.10
        return self

    def __exit__(self, *args: object) -> None:
        if not self._ended:
            self.end()

    def end(self, props: Props | None = None) -> None:
        client = self._client
        if client is None:
            return
        with client._lock:
            if self._ended:
                client._warn("duckpanel: timer already ended")
                return
            self._ended = True
            if not client._active():
                return
            try:
                ms = elapsed_ms(self._start, client._clock())
                stamp = now_ms()
                if props is None:
                    props = {}
                if not isinstance(props, dict) or any(
                    isinstance(k, str) and k.startswith("$") for k in props
                ):
                    raise ValueError
                merged = {
                    **client._auto,
                    **props,
                    "$name": self._name,
                    "$duration_ms": ms,
                }
                if not valid_track("$timing", merged, client._warn, internal=True):
                    return
                days = event_ttl_days(client._ttl, stamp) if client._ttl else None
                item = build_event("$timing", stamp, self._uid, merged, days)
                client._queue_event(json.loads(encode_json(item)))
            except (ValueError, TypeError, RuntimeError, OverflowError, OSError):
                client._warn("duckpanel: invalid timing")


class Context:
    def __init__(self, client: ServerClient, distinct_id: object, props: Props):
        self._client = client
        self._id = distinct_id
        self._props = props

    def _resolve(self, value: object) -> object:
        return self._id if value is _MISSING else value

    def time(self, name: str, *, distinct_id: object = _MISSING) -> Timer:
        return self._client.time(name, self._resolve(distinct_id))

    def track(
        self,
        event: str,
        props: Props | None = None,
        *,
        distinct_id: object = _MISSING,
        time: int | None = None,
        ttl: object = None,
        groups: dict[str, str] | None = None,
    ) -> None:
        self._client._track(
            self._resolve(distinct_id), event, props, self._props, time, ttl, groups
        )

    def set_user_properties(
        self,
        properties: Props,
        *,
        distinct_id: object = _MISSING,
        groups: dict[str, str] | None = None,
    ) -> None:
        self._client._update(
            self._resolve(distinct_id), "$set", properties, self._props, groups
        )

    def set_once(
        self,
        properties: Props,
        *,
        distinct_id: object = _MISSING,
        groups: dict[str, str] | None = None,
    ) -> None:
        self._client._update(
            self._resolve(distinct_id), "$set_once", properties, self._props, groups
        )

    def increment(
        self,
        name: str,
        by: float = 1,
        *,
        distinct_id: object = _MISSING,
        groups: dict[str, str] | None = None,
    ) -> None:
        self._client._increment(
            self._resolve(distinct_id), name, by, self._props, groups
        )

    def capture_error(
        self,
        exc: BaseException,
        context: Props | None = None,
        *,
        distinct_id: object = _MISSING,
    ) -> None:
        self._client._capture(exc, self._resolve(distinct_id), context, self._props)


class ServerClient(_Delivery):
    def __init__(
        self, project_key: str, *, endpoint: str | None = None, **options: Any
    ) -> None:
        super().__init__(project_key, endpoint=endpoint, **options)
        self._clock = clock.monotonic
        self._closing = False
        self.shutdown_timeout_ms = self._setting(
            options, "shutdown_timeout_ms", 5000, 0, 60000
        )
        if self._closed:
            return
        self._defaults = self._snapshot(options.get("default_props"))
        self._auto: Props = {
            **self._release_fields,
            "$platform": "server",
            "$runtime": "python",
            "$runtime_version": platform.python_version(),
        }
        version = options.get("app_version")
        if not isinstance(version, str) or not version.strip():
            version = _host_version()
        if version:
            self._auto["$app_version"] = version
        self._worker = threading.Thread(target=self._run, daemon=True)
        self._worker.start()
        atexit.register(self.shutdown)
        _install(self, options.get("capture_errors") is True)

    def _snapshot(self, props: object) -> Props:
        if props is None or not valid_track("properties", props, self._warn):
            return {}
        result: Props = json.loads(encode_json(props))
        return result

    def _active(self) -> bool:
        if self._closed or self._closing:
            self._warn("duckpanel: client shut down")
            return False
        return True

    def _valid_id(self, value: object) -> bool:
        if not self._active():
            return False
        if (
            not isinstance(value, str)
            or not value.strip()
            or value.encode(errors="replace").decode() != value
        ):
            self._warn("duckpanel: invalid distinct_id")
            return False
        return True

    def time(self, name: str, distinct_id: object = None) -> Timer:
        with self._lock:
            if not self._valid_id(distinct_id) or not isinstance(distinct_id, str):
                return Timer()
            if not valid_track(name, {}, self._warn, internal=True):
                return Timer()
            return Timer(self, name, distinct_id)

    def context(
        self, distinct_id: object = None, props: Props | None = None
    ) -> Context:
        with self._lock:
            if not self._valid_id(distinct_id):
                return Context(self, None, self._snapshot(props))
            return Context(self, distinct_id, self._snapshot(props))

    def track(
        self,
        distinct_id: object = None,
        event: str = "",
        props: Props | None = None,
        *,
        time: int | None = None,
        ttl: object = None,
        groups: dict[str, str] | None = None,
    ) -> None:
        self._track(distinct_id, event, props, {}, time, ttl, groups)

    def set_user_properties(
        self,
        distinct_id: object = None,
        properties: Props | None = None,
        *,
        groups: dict[str, str] | None = None,
    ) -> None:
        self._update(distinct_id, "$set", properties, {}, groups)

    def set_once(
        self,
        distinct_id: object = None,
        properties: Props | None = None,
        *,
        groups: dict[str, str] | None = None,
    ) -> None:
        self._update(distinct_id, "$set_once", properties, {}, groups)

    def increment(
        self,
        distinct_id: object = None,
        name: str = "",
        by: float = 1,
        *,
        groups: dict[str, str] | None = None,
    ) -> None:
        self._increment(distinct_id, name, by, {}, groups)

    def _increment(
        self, uid: object, name: str, by: float, bound: Props, groups: object
    ) -> None:
        valid = isinstance(name, str) and name and type(by) in (int, float)
        self._update(uid, "$add", {name: by} if valid else None, bound, groups)

    def _update(
        self,
        uid: object,
        event: str,
        properties: Props | None,
        bound: Props,
        groups: object,
    ) -> None:
        if not isinstance(properties, dict):
            if self._valid_id(uid):
                self._warn("duckpanel: invalid user update")
            return
        self._track(uid, event, {event: properties}, bound, None, None, groups)

    def group(
        self,
        distinct_id: object = None,
        type: str = "",
        group_id: str | None = None,
        properties: Props | None = None,
    ) -> None:
        if not self._valid_id(distinct_id):
            return
        if not valid_group(type, group_id):
            self._warn("duckpanel: invalid group type or id")
            return
        if properties is None:
            return
        if not valid_track("group", properties, self._warn) or not properties:
            return
        fields = {"$group_type": type, "$group_id": group_id, "$set": properties}
        self._track(
            distinct_id, "$group_set", fields, {}, None, None, None, internal=True
        )

    def _merge(self, bound: Props, caller: Props) -> Props:
        props = drop_reserved(
            {**self._defaults, **self._auto, **bound, **caller}, self._warn
        )
        for key in _DEVICE:
            props.pop(key, None)
        return props

    def _track(
        self,
        uid: object,
        event: str,
        props: Props | None,
        bound: Props,
        stamp: int | None,
        ttl: object,
        groups: object,
        *,
        internal: bool = False,
    ) -> None:
        with self._lock:
            if not self._valid_id(uid) or not isinstance(uid, str):
                return
            try:
                if stamp is None:
                    stamp = now_ms()
                if type(stamp) is not int or (
                    props is not None and not isinstance(props, dict)
                ):
                    raise TypeError
                merged = self._merge(bound, props or {})
                if groups is not None:
                    if valid_groups(groups):
                        merged["$groups"] = groups
                    else:
                        self._warn("duckpanel: invalid groups")
                if not valid_track(event, merged, self._warn, internal=internal):
                    return
                override = (
                    None if event.startswith("$") else valid_ttl(ttl, stamp, self._warn)
                )
                days = min(
                    (event_ttl_days(t, stamp) for t in (self._ttl, override) if t),
                    default=None,
                )
                item = build_event(event, stamp, uid, merged, days)
                self._queue_event(json.loads(encode_json(item)))
            except (ValueError, TypeError, RuntimeError, OverflowError, OSError):
                self._warn("duckpanel: invalid event")

    def capture_error(
        self,
        exc: BaseException,
        context: Props | None = None,
        *,
        distinct_id: object = "$server",
    ) -> None:
        self._capture(exc, distinct_id, context, {})

    def _capture(
        self,
        exc: BaseException,
        uid: object,
        context: Props | None,
        bound: Props,
        *,
        automatic: bool = False,
        fatal: bool = False,
    ) -> None:
        if not self._valid_id(uid) or not isinstance(uid, str):
            return
        try:
            report = errors.report_for(exc, context, [], self._error_fields)
            if not report["$frames"]:
                stack = traceback.extract_stack()[:-1]
                while stack and stack[-1].filename == __file__:
                    stack.pop()
                report["$frames"] = [
                    {
                        "file": f.filename,
                        "function": f.name,
                        **errors.position(f),
                        "in_app": "site-packages" not in f.filename,
                    }
                    for f in reversed(stack[-100:])
                ]
            report.update({"$handled": not automatic, "$fatal": fatal})
            if self._before_send is not None:
                edited = self._before_send(report)
                if edited is None:
                    return
                report = json.loads(encode_json(edited))
            report["$trail"] = []
            key = errors.normalize(report)
            with self._lock:
                if not self._active():
                    return
                stamp = now_ms()
                repeats = self._limiter.admit(key, stamp)
                if repeats is None:
                    return
                report["$repeats"] = repeats
                props = errors.fit(
                    {**self._auto, **drop_reserved(bound, self._warn), **report},
                    drop_reserved(self._defaults, self._warn),
                )
                for field in _DEVICE:
                    props.pop(field, None)
                if len(props) > 255:
                    self._warn("duckpanel: more than 255 properties")
                    return
                days = event_ttl_days(self._ttl, stamp) if self._ttl else None
                self._queue_event(build_event("$error", stamp, uid, props, days))
        except Exception:  # noqa: BLE001 - isolate application hooks
            self._warn("duckpanel: invalid error report or before_send failure")

    def _queue_event(self, item: Props) -> None:
        if not self._queue:
            self._deadline = clock.monotonic() + self.flush_interval
        self._queue.append(item)
        self._trim()
        if len(self._queue) >= self.flush_at:
            self._build()
        self._lock.notify_all()

    def flush(self, timeout: float | None = None) -> bool:
        with self._lock:
            return self._active() and super().flush(timeout)

    def shutdown(self) -> None:
        with self._lock:
            if not self._active():
                return
            self._closing = True
            deadline = clock.monotonic() + self.shutdown_timeout_ms / 1000
            self._build()
            self._lock.notify_all()
            self._lock.wait_for(
                lambda: not self._outbox, max(0, deadline - clock.monotonic())
            )
            pending = sum(b.count for b in self._outbox)
            self._closed = True
            self._outbox.clear()
            self._lock.notify_all()
        atexit.unregister(self.shutdown)
        _remove(self)
        if pending:
            self._warn(f"duckpanel: {pending} undelivered events")

    def __enter__(self) -> ServerClient:  # noqa: PYI034 - Python 3.10
        return self

    def __exit__(self, *args: object) -> None:
        self.shutdown()


_clients: set[ServerClient] = set()
_hooks: set[ServerClient] = set()
_registry = threading.RLock()
_previous: Any = None
_thread_previous: Any = None


def _terminate(*args: Any) -> None:
    try:
        for client in _clients.copy():
            client.shutdown()
    finally:
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        signal.raise_signal(signal.SIGTERM)


def _uncaught(kind: Any, exc: BaseException, tb: Any) -> Any:
    previous = _previous
    if not isinstance(exc, Exception):
        return previous(kind, exc, tb)
    try:
        for client in _hooks.copy():
            client._capture(exc, "$server", None, {}, automatic=True, fatal=True)
    finally:
        previous(kind, exc, tb)


def _thread_uncaught(args: Any) -> Any:
    previous = _thread_previous
    if not isinstance(args.exc_value, Exception):
        return previous(args)
    try:
        for client in _hooks.copy():
            client._capture(args.exc_value, "$server", None, {}, automatic=True)
    finally:
        previous(args)


def _install(client: ServerClient, capture: bool) -> None:
    global _previous, _thread_previous
    with _registry:
        _clients.add(client)
        if (
            threading.current_thread() is threading.main_thread()
            and signal.getsignal(signal.SIGTERM) == signal.SIG_DFL
        ):
            signal.signal(signal.SIGTERM, _terminate)
        if capture:
            if not _hooks:
                _previous = sys.excepthook
                _thread_previous = threading.excepthook
                sys.excepthook = _uncaught
                threading.excepthook = _thread_uncaught
            _hooks.add(client)


def _remove(client: ServerClient) -> None:
    with _registry:
        _clients.discard(client)
        if (
            not _clients
            and threading.current_thread() is threading.main_thread()
            and signal.getsignal(signal.SIGTERM) is _terminate
        ):
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
        if client in _hooks:
            _hooks.remove(client)
            if not _hooks:
                if sys.excepthook is _uncaught:
                    sys.excepthook = _previous
                if threading.excepthook is _thread_uncaught:
                    threading.excepthook = _thread_previous


class _Uninitialized(_Warnings):
    def __init__(self, logger: Any) -> None:
        self._logger = logger

    def _ignore(self, *args: object, **kwargs: object) -> bool:
        self._warn("duckpanel: call init before using the client")
        return False

    track = group = set_user_properties = set_once = increment = capture_error = (
        flush
    ) = shutdown = _ignore

    def time(self, name: str, distinct_id: object = None) -> Timer:
        self._ignore()
        return Timer()

    def context(self, *args: object, **kwargs: object) -> _Uninitialized:
        self._ignore()
        return self


_default: ServerClient | None = None


def init(project_key: str, **options: Any) -> ServerClient:
    global _default
    with _registry:
        if _default is None:
            client = ServerClient(project_key, **options)
            if not client._closed:
                _default = client
            return client
        else:
            _default._warn("duckpanel: already initialized")
        return _default


def default_client(*, logger: Any = None) -> ServerClient | _Uninitialized:
    with _registry:
        return _default if _default is not None else _Uninitialized(logger)
