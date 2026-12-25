import gzip
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import metadata
from types import SimpleNamespace

import pytest

from duckpanel import Client


@pytest.fixture
def server(tmp_path):
    s = SimpleNamespace(
        bodies=[],
        statuses=[],
        gate=threading.Event(),
        seen=threading.Event(),
        warnings=[],
    )
    s.gate.set()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.path == getattr(s, "path", "/v1/batch?key=a%26b")
            body = self.rfile.read(int(self.headers["Content-Length"]))
            s.encoding = self.headers.get("Content-Encoding")
            s.bodies.append(gzip.decompress(body) if s.encoding == "gzip" else body)
            status = s.statuses.pop(0) if s.statuses else 204
            s.seen.set()
            s.gate.wait(5)
            self.send_response(status)
            self.end_headers()

    clients = []
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as http:

        def create(**opts):
            c = Client(
                "a&b",
                endpoint=f"http://127.0.0.1:{http.server_port}/",
                storage_directory=tmp_path,
                logger=s.warnings.append,
                **opts,
            )
            clients.append(c)
            return c

        s.endpoint = f"http://127.0.0.1:{http.server_port}"
        s.create = create
        threading.Thread(target=http.serve_forever, args=(0.02,), daemon=True).start()
        yield s
        s.gate.set()
        for c in clients:
            c.close()
        http.shutdown()


def test_concurrent(server):
    c = server.create()

    def produce(n):
        for i in range(500):
            c.track(str(500 * n + i))

    with ThreadPoolExecutor(8) as pool:
        list(pool.map(produce, range(8)))
    assert c.flush(10)
    assert sorted(
        int(e["event"]) for b in server.bodies for e in json.loads(b)["events"]
    ) == list(range(4000))


def test_interval_clamps_corruption(server, tmp_path):
    c = server.create(flush_interval=0, flush_at=501, max_queued_events=1)
    assert (c.flush_interval, c.flush_at, c.max_queued_events) == (1, 500, 100)
    assert len(server.warnings) == 3
    c.track("timer")
    assert server.seen.wait(1.6)
    c.close()
    next(tmp_path.glob("*.json")).write_text("{")
    server.warnings.clear()
    server.create().close()
    assert len(server.warnings) == 1 and server.warnings[0].startswith("duckpanel:")


@pytest.mark.parametrize("status", [429, 503, None])
def test_retry(server, status):
    if status:
        server.statuses = [status]
    else:
        server.gate.clear()
    c = server.create(flush_at=1, request_timeout=0.1)
    c.track("retry")
    assert server.seen.wait(1)
    server.seen.clear()
    assert c.flush(1)
    server.gate.set()
    assert server.seen.wait(2)
    assert server.bodies[0] == server.bodies[1]


def test_restart(server):
    server.statuses = [500, 400]
    c = server.create()
    c.track("exit")
    c.close()
    server.seen.clear()
    server.create().close()
    assert server.bodies == [server.bodies[0]] * 2
    server.create().close()
    assert len(server.bodies) == 2


def test_cap_and_single_request(server):
    c = server.create(flush_at=50, max_queued_events=100)
    server.gate.clear()
    for i in range(50):
        c.track(str(i))
    assert server.seen.wait(1)
    for i in range(50, 151):
        c.track(str(i))
    time.sleep(0.05)
    assert len(server.bodies) == 1
    server.gate.set()
    assert c.flush(2)
    assert [json.loads(b)["sdk"].get("dropped") for b in server.bodies] == [
        None,
        50,
        50,
    ]


def test_pending_cap(server):
    c = server.create(flush_at=500, max_queued_events=100)
    for i in range(103):
        c.track(str(i))
    c.close()
    body = json.loads(server.bodies[0])
    assert body["sdk"]["dropped"] == 3
    assert body["events"][0]["event"] == "3"


def test_snapshot_and_lifetime(server):
    c = server.create(ttl={"days": 3})
    props = {"items": [1]}
    c.track("event", props, {"days": 4})
    props["items"].append(2)
    c.track("$internal", ttl={"days": 1})
    c.close()
    events = json.loads(server.bodies[0])["events"]
    assert events[0]["props"]["items"] == [1]
    assert [e["ttl_days"] for e in events] == [3, 3]


def test_identity_and_updates(server):
    from uuid import UUID

    c = server.create()
    anon = c.distinct_id
    assert UUID(anon).version == 4
    c.register({"team": "blue"})
    c.identify("")
    c.identify("one")
    c.identify("one")
    assert len(server.warnings) == 1
    assert [x["message"] for x in c._trail] == ["$identify"]
    c.close()
    c = server.create()
    assert c.distinct_id == "one"
    c.identify("two")
    c.set_user_properties({"a": 1})
    c.set_once({"a": 2})
    c.increment("n")
    c.reset()
    assert not c._trail and c.distinct_id not in (anon, "two")
    c.track("fresh")
    c.close()
    events = [e for b in server.bodies for e in json.loads(b)["events"]]
    first, second, *updates, fresh = events
    for e in (first, second):
        assert e["props"]["$anon_distinct_id"] == anon
        assert e["props"]["team"] == "blue"
    assert [e["props"][e["event"]] for e in updates] == [{"a": 1}, {"a": 2}, {"n": 1}]
    assert [e["event"] for e in updates] == ["$set", "$set_once", "$add"]
    assert "team" not in fresh["props"]
    assert len({e["props"]["$session_id"] for e in (first, second, fresh)}) == 3
    assert all(e["props"]["$session_start"] is True for e in (first, second, fresh))


def test_session_merge_ttl(server, monkeypatch):
    now = 0
    monkeypatch.setattr("duckpanel.client.now_ms", lambda: now)
    monkeypatch.setattr("locale.getlocale", lambda: ("en_US", "UTF-8"))
    c = server.create(ttl={"months": 1})
    c.register({"$platform": "wrong", "$session_id": "wrong", "team": "blue"})
    c.track("a", {"team": "red"}, {"days": 40})
    now += 1800000
    c.track("b", {"$os": "custom"}, {"days": 1})
    now += 1800001
    c.track("c")
    now = 31 * 86400000
    c.track("$internal", ttl={"days": 1})
    c.track("overflow", {str(i): i for i in range(254)})
    a, b, d, _ = c._queue
    assert [x["ttl_days"] for x in c._queue] == [31, 1, 31, 28]
    p = a["props"]
    assert p["team"] == "red" and p["$locale"] == "en-US"
    assert p["$platform"] == p["$os"] != "wrong" and p["$os_version"]
    assert b["props"]["$os"] == "custom"
    assert p["$session_id"] == b["props"]["$session_id"] != d["props"]["$session_id"]
    assert p["$session_start"] is d["props"]["$session_start"] is True
    assert "$session_start" not in b["props"]
    assert "255" in server.warnings[-1]


def test_choice_and_wipe(server):
    c = server.create()
    c.track("old")
    c.opt_in()
    assert not c._trail
    c.track("old")
    c.opt_out()
    assert not c._trail
    c.close()
    c = server.create()
    assert c.has_opted_out()
    old = c.distinct_id
    c.track("")
    c.identify("")
    c.register({"hidden": 1})
    c.increment("x")
    c.reset()
    assert c.distinct_id != old
    c.opt_in()
    current = c.distinct_id
    c.close()
    assert not server.bodies and not server.warnings
    c = server.create(opt_out_by_default=True)
    assert not c.has_opted_out() and c.distinct_id == current


def test_wipe_before_startup(server):
    server.statuses.append(500)
    c = server.create()
    c.track("discard")
    c.close()
    c = server.create(opt_out_by_default=True)
    assert c.has_opted_out()
    c.opt_in()
    c.close()
    assert len(server.bodies) == 1


def test_out_in_during_request(server):
    server.gate.clear()
    server.statuses.append(500)
    c = server.create(flush_at=1)
    c.track("started")
    assert server.seen.wait(2)
    c.track("discard")
    c.opt_out()
    c.opt_in()
    c.track("keep")
    server.gate.set()
    assert c.flush(2)
    assert not c._outbox
    assert [json.loads(b)["events"][0]["event"] for b in server.bodies] == [
        "started",
        "keep",
    ]


def test_duplicate_init_keeps_settings(server, monkeypatch, tmp_path):
    import duckpanel

    monkeypatch.setattr(duckpanel.client, "_default", None)
    c = duckpanel.init(
        "a&b",
        endpoint=server.endpoint,
        storage_directory=tmp_path,
        logger=server.warnings.append,
        flush_at=10,
    )
    try:
        assert duckpanel.init("other", flush_at=1) is c
        assert c.flush_at == 10
        assert server.warnings == ["duckpanel: already initialized"]
    finally:
        c.close()


def test_manual_capture_and_reload(server, tmp_path):
    c = server.create(
        capture_errors=False,
        environment="development",
        release="v1",
        app_version="1",
        ttl={"days": 3},
    )
    c.identify("id")
    c.track("open", {"n": 1})
    try:
        raise ValueError("failure")
    except ValueError as exc:
        c.capture_error(exc, {"big": "x" * 9000})
    saved = c._path.read_bytes()
    c.close()
    server.bodies.clear()
    c._path.write_bytes(saved)
    server.create().close()
    first, _, error = json.loads(server.bodies[0])["events"]
    assert first["ttl_days"] == error["ttl_days"] == 3
    p = error["props"]
    assert error["event"] == "$error" and p["$handled"] and not p["$fatal"]
    assert p["$environment"] == "development" and p["$release"] == "v1"
    assert p["$platform"] and p["$app_version"] == "1"
    assert p["$context"]["big"] == "x" * 9000
    assert p["$frames"][0]["function"] == "test_manual_capture_and_reload"
    assert [x["message"] for x in p["$trail"]] == ["$identify", "open"]
    assert p["$trail"][1]["data"] == {"n": 1}


def test_error_budget(server):
    from duckpanel.wire import encode_json

    c = server.create()
    c.register({str(i): "x" * 8000 for i in range(9)})
    c.capture_error(Exception("界" * 3000), {"big": "x" * 56000})
    p = c._queue[0]["props"]
    assert p["$error_message"] == "界" * (8192 // 3)
    assert "0" not in p and "$context" in p and len(encode_json(p)) <= 65536


def test_error_hook_and_limit(server, monkeypatch):
    seen = []

    def hook(p):
        seen.append(p)
        if len(seen) > 5:
            return {**p, "$error_message": "same"}

    c = server.create(before_send=hook)
    c.opt_out()
    c.capture_error(Exception())
    assert not seen
    c.opt_in()
    monkeypatch.setattr("duckpanel.client.now_ms", lambda: 100)
    for i in range(12):
        c.capture_error(Exception(str(i)))
    assert len(c._queue) == 5
    monkeypatch.setattr("duckpanel.client.now_ms", lambda: 60100)
    c.capture_error(Exception())
    assert c._queue[-1]["props"]["$repeats"] == 2
    assert c._trail[-1]["message"] == "$error"
    c.opt_out()
    assert not c._trail and not json.loads(c._path.read_bytes())["queue"]


def test_error_key_capacity():
    from duckpanel.errors import Limiter

    limiter = Limiter()
    for i in range(1000):
        assert limiter.admit(str(i), 0) == 0
    limiter.admit("0", 1)
    assert limiter.admit("new", 2) == 0
    assert len(limiter.keys) == 1000 and "1" not in limiter.keys
    limiter.admit("later", 60000)
    assert set(limiter.keys) == {"0", "new", "later"}


def test_compressed_batch_without_host_package(server, monkeypatch):
    monkeypatch.setattr(sys.modules["__main__"], "__package__", None)
    client = server.create()
    client.track("start")
    client.flush()
    assert server.encoding == "gzip"
    assert "$app_version" not in json.loads(server.bodies[0])["events"][0]["props"]


@pytest.mark.parametrize(
    "option, distributions, expected",
    [
        ("1.2.3", ["sample-app"], "1.2.3"),
        ("", ["sample-app"], "4.5.6"),
        (None, [], None),
        (None, ["one", "two"], None),
    ],
)
def test_app_version(server, monkeypatch, option, distributions, expected):
    monkeypatch.setattr(sys.modules["__main__"], "__package__", "sample.cli")
    monkeypatch.setattr(
        metadata, "packages_distributions", lambda: {"sample": distributions}
    )
    monkeypatch.setattr(metadata, "version", {"sample-app": "4.5.6"}.__getitem__)
    client = server.create(app_version=option)
    client.track("start")
    client.flush()
    props = json.loads(server.bodies[0])["events"][0]["props"]
    if expected is None:
        assert "$app_version" not in props
    else:
        assert props["$app_version"] == expected


@pytest.mark.parametrize(
    "value, expected",
    [
        (None, "https://ingest.duckpanel.io"),
        ("", "https://ingest.duckpanel.io"),
        ("   ", "https://ingest.duckpanel.io"),
        ("https://ingest.acme.dev", "https://ingest.acme.dev"),
        ("https://ingest.acme.dev///", "https://ingest.acme.dev"),
        ("http://localhost:8090/duckpanel/", "http://localhost:8090/duckpanel"),
        *[
            (bad, None)
            for bad in (
                "ftp://x.example",
                "x.example",
                "https://x.example/?a=1",
                "https://x.example/#f",
                42,
                "https://",
                "http://x:99999",
                "https://x?",
                "http://bad host",
            )
        ],
    ],
)
def test_endpoint(value, expected, monkeypatch):
    import duckpanel
    from duckpanel.endpoint import resolve_endpoint

    monkeypatch.setenv("DUCKPANEL_ENDPOINT", "http://localhost")
    assert (
        resolve_endpoint()
        == duckpanel.DEFAULT_ENDPOINT
        == "https://ingest.duckpanel.io"
    )
    warnings = []
    assert resolve_endpoint(value, warnings.append) == expected
    assert warnings == (
        []
        if expected
        else [
            "duckpanel: invalid endpoint; expected an http(s) base URL without query or fragment"
        ]
    )


@pytest.mark.parametrize("profile", ["client", "server"])
def test_retry_endpoint(profile, server, tmp_path, monkeypatch):
    import duckpanel

    sdk = getattr(duckpanel, profile)
    monkeypatch.setattr(sdk, "_default", None)
    args = ("sent",) if profile == "client" else ("user", "sent")
    bad = sdk.init("a&b", endpoint="ftp://x", logger=server.warnings.append)
    assert server.warnings == [
        "duckpanel: invalid endpoint; expected an http(s) base URL without query or fragment"
    ]
    bad.track(*args)
    assert not bad.flush()
    assert sdk.default_client() is not bad
    server.path = "/prefix/v1/batch?key=a%26b"
    good = sdk.init(
        "a&b", endpoint=server.endpoint + "/prefix///", storage_directory=tmp_path
    )
    try:
        good.track(*args)
        assert good.flush()
        assert [e["event"] for b in server.bodies for e in json.loads(b)["events"]] == [
            "sent"
        ]
    finally:
        good.close() if profile == "client" else good.shutdown()


def test_reserved_timing(server):
    c = server.create()
    c.track("$timing")
    c.track("read")
    assert c.flush(10)
    assert server.warnings == ["duckpanel: $timing is reserved"]
    assert [e["event"] for b in server.bodies for e in json.loads(b)["events"]] == [
        "read"
    ]


def test_session_after_refusal(server):
    c = server.create()
    c.track("")
    c.capture_error(ValueError())
    c.track("next")
    first, second = c._queue
    assert first["event"] == "$error"
    assert first["props"]["$session_start"] is True
    assert "$session_start" not in second["props"]


def test_reserved_properties(server):
    c = server.create()
    props = {"$session_start": False, "$groups": {}, "ok": 1}
    c.register(props)
    c.track("first")
    c.track("second", props)
    assert len(props) == 3
    assert len(server.warnings) == 4
    first, second = c._queue
    assert first["props"]["$session_start"] is True
    assert "$session_start" not in second["props"]
    for event in c._queue:
        assert "$groups" not in event["props"]
        assert event["props"]["ok"] == 1


def test_groups(server):
    c = server.create()
    c.group("company", "a", {"plan": "pro"})
    c.group("team", "b")
    c.track("both")
    c.group("team", None)
    c.capture_error(ValueError())
    c.time("work")
    c.time_end("work")
    update, both, error, timing = c._queue
    assert update["event"] == "$group_set"
    props = update["props"]
    assert props["$group_type"] == "company"
    assert props["$group_id"] == "a"
    assert props["$set"] == {"plan": "pro"}
    assert props["$groups"] == error["props"]["$groups"] == {"company": "a"}
    assert both["props"]["$groups"] == {"company": "a", "team": "b"}
    assert "$groups" not in timing["props"]


def test_group_empty_properties(server):
    c = server.create()
    c.group("company", "acme", {})
    c.track("next")
    (event,) = c._queue
    assert event["props"]["$groups"] == {"company": "acme"}


def test_group_lifetime(server):
    c = server.create()
    c.group("company", "a")
    c.opt_out()
    c.group("company", "b", {})
    c.opt_in()
    c.close()
    c = server.create()
    c.track("restored")
    c.reset()
    c.track("reset")
    first, second = c._queue
    assert first["props"]["$groups"] == {"company": "a"}
    assert "$groups" not in second["props"]


def test_group_limits(server):
    c = server.create()
    groups = dict.fromkeys("abcde", "1")
    for key in groups:
        c.group(key, "1")
    for args in [
        ("Company", "2", {}),
        ("a", "", {}),
        ("a", "x" * 256, {}),
        ("sixth", "2", {}),
        ("a", "2", []),
        ("a", "2", {"bad": object()}),
        ("a", "2", {"deep": [[[1]]]}),
    ]:
        before = len(server.warnings)
        c.group(*args)
        assert len(server.warnings) > before
    c.track("unchanged")
    (event,) = c._queue
    assert event["props"]["$groups"] == groups


def test_group_set_reserved(server):
    c = server.create()
    c.track("$group_set")
    assert server.warnings == ["duckpanel: $group_set is reserved"]
    assert not c._queue


def test_user_update_includes_groups(server):
    c = server.create()
    c.group("company", "a")
    c.set_user_properties({"paid": True})
    (event,) = c._queue
    assert event["props"]["$groups"] == {"company": "a"}


@pytest.mark.parametrize("grouped", [False, True])
def test_track_property_limit_with_session_start(server, grouped):
    c = server.create()
    c.track("first")
    c.track("ordinary")
    capacity = 255 - len(c._queue[-1]["props"]) - int(grouped)
    props = {str(i): i for i in range(capacity)}
    c.reset()
    if grouped:
        c.group("company", "a")
    c.track("overflow", props)
    c.track("small")
    c.reset()
    if grouped:
        c.group("company", "a")
    props.popitem()
    c.track("limit", props)
    assert c.flush(10)
    assert len(server.warnings) == 1
    assert "255" in server.warnings[0]
    events = [e for b in server.bodies for e in json.loads(b)["events"]]
    assert [e["event"] for e in events] == ["first", "ordinary", "small", "limit"]
    small, limit = events[-2:]
    assert small["props"]["$session_start"] is True
    assert limit["props"]["$session_start"] is True
    assert len(limit["props"]) == 255
    if grouped:
        assert limit["props"]["$groups"] == {"company": "a"}


def test_error_property_limit_preserves_session_start(server):
    c = server.create()
    c.register({str(i): i for i in range(255)})
    c.capture_error(ValueError())
    c.time("work")
    c.time_end("work")
    assert c.flush(10)
    assert server.warnings == ["duckpanel: more than 255 properties"]
    (event,) = [e for b in server.bodies for e in json.loads(b)["events"]]
    assert event["event"] == "$timing"
    assert event["props"]["$session_start"] is True
