import json
import signal
import subprocess
import sys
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


def test_reserved_hang(server):
    with create(server) as c:
        c.track("u", "$hang")
        c.track("u", "read")
    assert server.warnings == ["duckpanel: $hang is reserved"]
    assert [e["event"] for e in events(server)] == ["read"]
