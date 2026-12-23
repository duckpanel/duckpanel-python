import json
import time

import pytest
from test_delivery import server as server  # noqa: PLC0414

from duckpanel import default_client


def events(c, server):
    assert c.flush()
    return [e for body in server.bodies for e in json.loads(body)["events"]]


def test_timing(server):
    c = server.create(ttl={"days": 7})
    assert c._clock is time.monotonic
    now = [0]
    c._clock = lambda: now[0]
    c.register({"plan": "pro", "$platform": "super"})
    c.time("checkout")
    now[0] = 1.234
    c.time_end("checkout", {"cart": 3})
    assert not c._trail
    (event,) = events(c, server)
    assert event["event"] == "$timing"
    assert event["ttl_days"] == 7
    allowed = {"$platform", "$os", "$os_version", "$app_version", "$device_model"}
    assert event["props"] == {
        **{k: c._auto[k] for k in allowed & c._auto.keys()},
        "$session_id": c._session,
        "$name": "checkout",
        "$duration_ms": 1234,
        "cart": 3,
    }
    assert not server.warnings


def test_restart(server):
    c = server.create()
    now = 0
    c._clock = lambda: now
    c.time_end("missing")
    c.time("a")
    now = 0.1
    c.time("a")
    now += 0.05
    c.time_end("a")
    c.time_end("a")
    assert server.warnings == [
        "duckpanel: timer missing not running",
        "duckpanel: timer a restarted",
        "duckpanel: timer a not running",
    ]
    (event,) = events(c, server)
    assert event["props"]["$duration_ms"] == 50


def test_limit(server):
    c = server.create()
    c._clock = lambda: 0
    for i in range(101):
        c.time(f"t{i}")
    c.time_end("t100")
    c.reset()
    c.time_end("t0")
    assert server.warnings == [
        "duckpanel: too many timers",
        "duckpanel: timer t100 not running",
    ]
    (event,) = events(c, server)
    assert event["props"]["$name"] == "t0"


def test_duration(server):
    c = server.create()
    c._clock = lambda: now
    for seconds in (86400.001, 86400, 0.0014, 0.0025):
        now = 0
        c.time("a")
        now = seconds
        c.time_end("a")
    assert len(server.warnings) == 1
    assert [e["props"]["$duration_ms"] for e in events(c, server)] == [86400000, 1, 3]


@pytest.mark.parametrize("name", ["", 4, "x" * 256])
def test_invalid_name(server, name):
    c = server.create()
    c.time(name)
    assert len(server.warnings) == 1
    assert not c._timers


@pytest.mark.parametrize("props", [{"$x": 1}, {"big": "x" * 9000}, "bad"])
def test_invalid_props(server, props):
    c = server.create()
    c._clock = lambda: 0
    c.time("a")
    c.time_end("a", props)
    assert len(server.warnings) == 1
    c.time_end("a")
    assert server.warnings[-1] == "duckpanel: timer a not running"
    assert not events(c, server)


def test_opt_out(server):
    c = server.create()
    c._clock = lambda: 0
    c.time("a")
    c.opt_out()
    c.time("b")
    c.time_end("b")
    assert not server.warnings
    c.opt_in()
    c.time_end("a")
    assert server.warnings == ["duckpanel: timer a not running"]
    assert not events(c, server)


def test_before_init(monkeypatch):
    monkeypatch.setattr("duckpanel.client._default", None)
    warnings = []
    c = default_client(logger=warnings.append)
    assert c.time("a") is None
    assert c.time_end("a") is None
    assert len(warnings) == 2
