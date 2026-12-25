import json
import platform
import signal
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

import pytest
from test_delivery import server as server  # noqa: PLC0414 - pytest fixture

from duckpanel import ServerClient


def create(server, **options):
    return ServerClient(
        "a&b", endpoint=server.endpoint, logger=server.warnings.append, **options
    )


def events(server):
    return [e for body in server.bodies for e in json.loads(body)["events"]]


def test_requests(server, tmp_path):
    with create(
        server,
        storage_directory=tmp_path,
        default_props={"x": 0, "$platform": "bad"},
        app_version="42",
    ) as c:

        def send(i):
            h = c.context(str(i), {"x": i, "y": 0})
            h.track("read", {"y": 1}, time=0, ttl={"days": 2})
            h.set_once({"i": i}, distinct_id="override")

        with ThreadPoolExecutor(8) as pool:
            list(pool.map(send, range(100)))
        c.increment("u", "count")
        c.set_user_properties("u", {"paid": True})
    assert not list(tmp_path.iterdir())
    assert len(events(server)) == 202 and server.encoding == "gzip"
    for event in events(server):
        p = event["props"]
        assert (
            p["$platform"] == "server"
            and p["$runtime"] == "python"
            and p["$runtime_version"]
        )
        assert (
            p["$app_version"] == "42"
            and not {"$session_id", "$os", "$locale", "$screen"} & p.keys()
        )
        if event["event"] == "read":
            assert event["distinct_id"] == str(p["x"]) and p["y"] == 1
            assert event["time"] == 0 and event["ttl_days"] == 2
        if event["event"] == "$set_once":
            assert event["distinct_id"] == "override" and p["x"] == p["$set_once"]["i"]


def test_invalid(server, monkeypatch):
    monkeypatch.setattr(sys.modules["__main__"], "__package__", None)
    with create(server, default_props={"d": 1}) as c:
        c.track(event="a")
        c.increment("", "a")
        c.set_user_properties(1, {})
        c.set_once(None, {})
        c.capture_error(ValueError(), distinct_id=None)
        c.context("id", {"x": 1}).track("large", {str(i): i for i in range(251)})
        c.track("id", "ok")
    assert len(server.warnings) == 6
    (event,) = events(server)
    assert "$app_version" not in event["props"]
    c.track("u", "late")
    assert len(server.warnings) == 7


@pytest.mark.parametrize("via_context", [False, True])
def test_capture_error_drops_reserved_properties(server, via_context):
    reserved = {"$groups": {}, "$utm_source": "x"}
    with create(server, default_props=reserved) as client:
        context = client.context("u", reserved)
        (context if via_context else client).capture_error(ValueError())
    (event,) = events(server)
    assert event["event"] == "$error"
    assert reserved.keys().isdisjoint(event["props"])
    for name in reserved:
        assert f"duckpanel: {name} is reserved" in server.warnings


def test_capture_error_distinct_id_precedence(server):
    with create(server) as client:
        context = client.context("handle", {})
        exc = ValueError()
        context.capture_error(exc, distinct_id="explicit")
        context.capture_error(exc)
        client.capture_error(exc)
        assert not server.warnings
        for invalid in (None, ""):
            before = len(server.warnings)
            context.capture_error(exc, distinct_id=invalid)
            assert len(server.warnings) == before + 1
    assert [e["distinct_id"] for e in events(server)] == [
        "explicit",
        "handle",
        "$server",
    ]


def test_reports(server):
    def second(h):
        h.capture_error(ValueError("second"))

    with create(server, before_send=lambda p: {**p, "$trail": [{}]}) as c:
        for i in range(1000):
            c._limiter.admit(str(i), 10**13)
        c.capture_error(ValueError("first"))
        second(c.context("b", {}))
        assert len(c._limiter.keys) == 1000
    a, b = events(server)
    assert [a["distinct_id"], b["distinct_id"]] == ["$server", "b"]
    for e, fn in [(a, "test_reports"), (b, "second")]:
        p = e["props"]
        assert p["$trail"] == [] and p["$environment"] == "production"
        assert p["$frames"][0]["function"] == fn


def test_timeout(server):
    server.gate.clear()
    with create(server, shutdown_timeout_ms=-1, flush_at=1) as c:
        c.track("a", "pending")
        assert server.seen.wait(2)
    assert len(server.warnings) == 2 and "1" in server.warnings[-1]


@pytest.mark.parametrize(
    "end", ["", "signal.raise_signal(signal.SIGTERM)", "raise exc"]
)
def test_exit(server, end):
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            f"""
import sys,signal
from duckpanel import ServerClient
c=ServerClient("a&b",endpoint={server.endpoint!r},capture_errors=True)
c.track("u","queued")
exc=ValueError("crash")
{end}
""",
        ],
        check=False,
        timeout=10,
        capture_output=True,
    )
    assert result.returncode == {"": 0, "raise exc": 1}.get(end, -signal.SIGTERM)
    assert events(server)[0]["event"] == "queued"
    if end == "raise exc":
        assert events(server)[1]["props"]["$fatal"]
        assert b"ValueError: crash" in result.stderr


def test_existing_handler(server, monkeypatch):
    previous = signal.getsignal(signal.SIGTERM)
    try:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        with create(server):
            assert signal.getsignal(signal.SIGTERM) == signal.SIG_IGN
    finally:
        signal.signal(signal.SIGTERM, previous)


def test_default_server(server, monkeypatch):
    import duckpanel.server as sdk

    monkeypatch.setattr(sdk, "_default", None)
    sdk.default_client(logger=server.warnings.append).track("u", "early")
    with sdk.init("a&b", endpoint=server.endpoint, logger=server.warnings.append) as c:
        assert sdk.init("other") is c
        sdk.default_client().track("u", "ready")
    assert len(server.warnings) == 2
    assert [e["event"] for e in events(server)] == ["ready"]


@pytest.mark.parametrize("name", ["$hang", "$group_set"])
def test_reserved_event(server, name):
    with create(server) as c:
        c.track("u", name)
        c.track("u", "read")
    assert server.warnings == [f"duckpanel: {name} is reserved"]
    assert [e["event"] for e in events(server)] == ["read"]


def test_uninitialized_timer(monkeypatch):
    import duckpanel.server as sdk

    monkeypatch.setattr(sdk, "_default", None)
    warnings = []
    timer = sdk.default_client(logger=warnings.append).time("job", "u")
    assert isinstance(timer, sdk.Timer)
    assert len(warnings) == 1
    timer.end()
    timer.end()
    assert len(warnings) == 1


def test_timer(server, monkeypatch):
    with create(server, default_props={"d": 1}, app_version="42", ttl={"days": 2}) as c:
        assert c._clock is time.monotonic
        now = 0
        c._clock = lambda: now
        timer = c.time("job", "u-9")
        now = 0.040
        monkeypatch.setattr("duckpanel.server.now_ms", lambda: 123)
        timer.end({"ok": True})
        timer.end()
        ctx = c.context("bound", {"ctx": 1})
        ctx.time("job").end()
        ctx.time("job", distinct_id="other").end()
    assert server.warnings == ["duckpanel: timer already ended"]
    first, bound, other = events(server)
    assert first == {
        "event": "$timing",
        "distinct_id": "u-9",
        "time": 123,
        "ttl_days": 2,
        "props": {
            "$platform": "server",
            "$runtime": "python",
            "$runtime_version": platform.python_version(),
            "$app_version": "42",
            "ok": True,
            "$name": "job",
            "$duration_ms": 40,
        },
    }
    assert [bound["distinct_id"], other["distinct_id"]] == ["bound", "other"]
    for event in (bound, other):
        assert "ctx" not in event["props"] and "d" not in event["props"]


def test_timer_blocks(server):
    with create(server) as c:
        timer = c.time("auto", "u")
        with timer as t:
            assert t is timer
        with c.time("manual", "u") as t:
            t.end()
        with pytest.raises(ValueError), c.time("raised", "u"):
            raise ValueError
    assert not server.warnings
    assert [e["props"]["$name"] for e in events(server)] == ["auto", "manual", "raised"]


def test_refused_timers(server):
    def refused(name, uid):
        before = len(server.warnings)
        timer = c.time(name, uid)
        assert len(server.warnings) == before + 1
        timer.end()
        timer.end()
        assert len(server.warnings) == before + 1

    with create(server) as c:
        for uid in ("", 4, None):
            refused("job", uid)
        for name in ("x" * 256, "", 4):
            refused(name, "u")
        active = c.time("job", "u")
    refused("job", "u")
    before = len(server.warnings)
    active.end()
    assert server.warnings[before:] == ["duckpanel: client shut down"]
    assert not events(server)


def test_timer_duration(server):
    with create(server) as c:
        c._clock = lambda: now
        for seconds in (
            86400,
            0.0014,
            0.0025,
            86400.001,
            -1,
            float("inf"),
            float("nan"),
        ):
            now = 0
            timer = c.time("job", "u")
            now = seconds
            timer.end()
    assert len(server.warnings) == 4
    assert [e["props"]["$duration_ms"] for e in events(server)] == [86400000, 1, 3]


def test_invalid_timer_props(server):
    with create(server) as c:
        for props in ({"$x": 1}, {"big": "x" * 9000}, "bad"):
            before = len(server.warnings)
            timer = c.time("job", "u")
            timer.end(props)
            assert len(server.warnings) == before + 1
            timer.end()
            assert server.warnings[-1] == "duckpanel: timer already ended"
    assert not events(server)


def test_context_without_id_keeps_props(server):
    with create(server) as c:
        ctx = c.context(None, {"k": 1})
        assert server.warnings == ["duckpanel: invalid distinct_id"]
        ctx.track("e")
        assert len(server.warnings) == 2
        ctx.track("e", distinct_id="u")
    (event,) = events(server)
    assert event["distinct_id"] == "u" and event["props"]["k"] == 1


def test_release_fields(server):
    with create(
        server,
        release="r1",
        update_id="u1",
        environment="staging",
        default_props={"$release": "default"},
    ) as c:
        c.track("u", "read")
        c.time("job", "u").end()
        c.track("u", "write", {"$release": "caller"})
    tracked, timing, overridden = events(server)
    for event in (tracked, timing):
        props = event["props"]
        assert props["$release"] == "r1"
        assert props["$update_id"] == "u1"
        assert props["$environment"] == "staging"
    assert overridden["props"]["$release"] == "caller"


def test_reserved_properties(server):
    with create(server, default_props={"$utm_source": "x"}) as c:
        context = c.context("u", {"$groups": {}})
        context.track("a", {"$referrer_host": "x", "$screen_name": "x"})
    (event,) = events(server)
    assert not {"$utm_source", "$groups", "$referrer_host", "$screen_name"} & set(
        event["props"]
    )
    assert len(server.warnings) == 3


def test_per_call_groups(server):
    groups = {"company": "a"}
    spoof = {"$groups": {"team": "bad"}}
    with create(server, default_props=spoof) as c:
        h = c.context("u", spoof)
        for target, args in [(c, ("u",)), (h, ())]:
            target.track(*args, "with", spoof, groups=groups)
            target.set_user_properties(*args, {"paid": True}, groups=groups)
            target.set_once(*args, {"paid": True}, groups=groups)
            target.increment(*args, "count", groups=groups)
            target.track(*args, "without")
    assert [e["props"].get("$groups") for e in events(server)] == (
        [groups] * 4 + [None]
    ) * 2


def test_invalid_groups(server):
    with create(server) as c:
        c.track("u", "invalid", groups={"Company": "a"})
        assert server.warnings
    (event,) = events(server)
    assert "$groups" not in event["props"]


def test_group_empty_properties(server):
    with create(server) as c:
        c.group("u", "company", "acme", {})
    assert not events(server)
    assert not server.warnings


def test_group_set(server):
    with create(server) as c:
        c.group("u", "company", "a")
        assert not server.warnings
        c.group("other", "company", "a", {"paid": True})
        c.track("other", "next")
    update, following = events(server)
    assert update["event"] == "$group_set"
    assert update["distinct_id"] == "other"
    props = update["props"]
    assert props["$group_type"] == "company"
    assert props["$group_id"] == "a"
    assert props["$set"] == {"paid": True}
    assert "$groups" not in props and "$groups" not in following["props"]


def test_invalid_group(server):
    with create(server) as c:
        for args in [
            ("", "company", "a", {}),
            ("u", "Company", "a", {}),
            ("u", "company", None, {}),
            ("u", "company", "", {}),
            ("u", "company", "a", []),
            ("u", "company", "a", {"bad": object()}),
        ]:
            before = len(server.warnings)
            c.group(*args)
            assert len(server.warnings) > before
        before = len(server.warnings)
        c.track("u", "$group_set")
        assert len(server.warnings) > before
    assert not events(server)
