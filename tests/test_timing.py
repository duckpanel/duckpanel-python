import json
import time

import pytest
from test_delivery import server as server  # noqa: PLC0414

import duckpanel
from duckpanel import default_client


def events(c, server):
    assert c.flush()
    return [e for body in server.bodies for e in json.loads(body)["events"]]


def test_screen_at_queue_time(server):
    c = server.create()
    c.track("opened")
    c.screen("Shop")
    c.track("browse")
    c.screen("Cart")
    c.track("checkout")
    c.identify("user")
    c.set_user_properties({"plan": "pro"})
    c.set_once({"source": "store"})
    c.increment("visits")
    c.track("preview", {"$screen_name": "Details"})
    c.time("payment")
    c.time_end("payment")

    queued = {e["event"]: e["props"] for e in events(c, server)}
    assert "$screen_name" not in queued["opened"]
    assert "$screen_name" not in queued["$timing"]
    assert queued["browse"]["$screen_name"] == "Shop"
    for name in ("checkout", "$identify", "$set", "$set_once", "$add"):
        assert queued[name]["$screen_name"] == "Cart"
    assert queued["preview"]["$screen_name"] == "Details"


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
        "$session_start": True,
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
    assert c.screen("home") is None
    assert len(warnings) == 3


@pytest.mark.parametrize(
    ("route", "expected"),
    [
        ("/orders/8841", "/orders/*"),
        ("/orders/8841?tab=items", "/orders/*"),
        ("/docs/v1/intro#top", "/docs/v1/intro"),
        ("/settings/profile", "/settings/profile"),
        ("/u/3f2a9c1e-8b7d-4c6a-9e5f-1a2b3c4d5e6f/edit", "/u/*/edit"),
        ("/blog/2024/12/my-post", "/blog/*/*/my-post"),
        ("/level_1", "/level_1"),
        ("/", "/"),
        ("?tab=items", "/"),
        ("abcDEF123456ghiJKL", "*"),
        ("deadbeef1234", "*"),
        ("deadbeefcafe", "deadbeefcafe"),
        ("report-2024", "report-2024"),
        ("v1", "v1"),
        ("١٢٣", "١٢٣"),
    ],
)
def test_route_name(route, expected):
    assert duckpanel.route_name(route) == expected


def test_screen(server):
    seen = []

    def before_send(report):
        seen.append(report.get("$screen_name"))
        return report

    c = server.create(before_send=before_send)
    c.capture_error(ValueError())
    c.screen("Order 8841")
    c.capture_error(TypeError())
    first, second = events(c, server)
    assert "$screen_name" not in first["props"]
    assert seen == [None, "Order 8841"]
    assert second["props"]["$screen_name"] == "Order 8841"
    crumb = second["props"]["$trail"][-1]
    assert crumb == {"t": crumb["t"], "kind": "screen", "message": "Order 8841"}


def test_screen_validation(server):
    c = server.create()
    c.screen("x" * 300)
    c.capture_error(ValueError())
    c.screen("🦆" * 200)
    c.screen("")
    c.screen(None)
    c.capture_error(TypeError())
    assert server.warnings == [
        "duckpanel: screen name cut to 200 characters",
        "duckpanel: screen name required",
        "duckpanel: screen name required",
    ]
    assert [e["props"]["$screen_name"] for e in events(c, server)] == [
        "x" * 200,
        "🦆" * 200,
    ]


def test_screen_lifetime(server):
    c = server.create()
    c.screen("home")
    c.reset()
    c.opt_out()
    c.opt_in()
    c.capture_error(ValueError())
    assert events(c, server)[0]["props"]["$screen_name"] == "home"
    c.opt_out()
    c.screen("settings")
    assert not c._trail
    c.opt_in()
    c.capture_error(TypeError())
    assert events(c, server)[-1]["props"]["$screen_name"] == "settings"


@pytest.mark.parametrize("environment", ["staging", "production"])
def test_release_fields(server, environment):
    c = server.create(release="r1", update_id="u1", environment=environment)
    c.track("read")
    c.time("job")
    c.time_end("job")
    c.capture_error(ValueError("failed"))
    batch = events(c, server)
    assert [e["event"] for e in batch] == ["read", "$timing", "$error"]
    for event in batch:
        props = event["props"]
        assert props["$release"] == "r1"
        assert props["$update_id"] == "u1"
        if environment == "production" and event["event"] != "$error":
            assert "$environment" not in props
        else:
            assert props["$environment"] == environment
