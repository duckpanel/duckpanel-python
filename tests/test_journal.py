import hashlib
import json
import signal
import subprocess
import sys
import time
from contextlib import closing
from unittest.mock import Mock

import pytest

from duckpanel import Client, storage, transport
from duckpanel.wire import build_event


@pytest.fixture
def path(tmp_path):
    return tmp_path / (hashlib.sha256(b"key").hexdigest() + ".json")


@pytest.fixture
def restore(tmp_path, monkeypatch):
    batches = []

    def send(url, body, timeout):
        batches.append(json.loads(body))
        return False

    monkeypatch.setattr(transport, "should_retry", send)

    def load(**options):
        client = Client(
            "key",
            endpoint="http://127.0.0.1",
            storage_directory=tmp_path,
            flush_at=500,
            **options,
        )
        client.close()
        return batches

    return load


def item(n):
    return build_event(str(n), n, "id", {})


def line(n):
    return json.dumps({"seq": n, "event": item(n)}) + "\n"


def snapshot(path, **extra):
    path.write_text(
        json.dumps(
            dict(queue=[item(1)], outbox=[], dropped=0, distinct_id="id", **extra)
        )
    )


def test_kill_before_snapshot(path, restore):
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import os, signal, sys
from duckpanel import Client
client = Client("key", endpoint="http://127.0.0.1", storage_directory=sys.argv[1])
with client._lock:
    client.track("open")
    os.kill(os.getpid(), signal.SIGKILL)
""",
            str(path.parent),
        ],
        check=False,
        timeout=10,
    )
    assert child.returncode == -signal.SIGKILL
    assert not json.loads(path.read_bytes())["queue"]
    journal = path.with_suffix(".journal")
    entry = json.loads(journal.read_bytes())
    assert entry["event"]["event"] == "open"
    assert restore()[0]["events"] == [entry["event"]]
    assert json.loads(path.read_bytes())["journal_seq"] == entry["seq"]
    assert journal.read_bytes() == b""


def test_torn_tail(path, restore):
    path.with_suffix(".journal").write_text(line(1) + line(2) + '{"seq":')
    warnings = []
    assert restore(logger=warnings.append)[0]["events"] == [item(1), item(2)]
    assert not warnings


def test_replace_before_truncate(path, restore):
    snapshot(path, journal_seq=2)
    path.with_suffix(".journal").write_text(line(1) + line(2) + line(3))
    assert restore()[0]["events"] == [item(1), item(3)]


def test_bad_entries(path, restore):
    path.with_suffix(".journal").write_text('null\n{"seq":1,"event":{}}\n' + line(2))
    warnings = []
    assert restore(logger=warnings.append)[0]["events"] == [item(2)]
    assert warnings == ["duckpanel: unreadable journal entry"]


def test_replay_cap(path, restore):
    path.with_suffix(".journal").write_text("".join(map(line, range(1, 103))))
    (batch,) = restore(max_queued_events=100)
    assert batch["events"] == list(map(item, range(3, 103)))
    assert batch["sdk"]["dropped"] == 2


def test_legacy_snapshot(path, restore):
    snapshot(path)
    assert restore()[0]["events"] == [item(1)]
    assert json.loads(path.read_bytes())["distinct_id"] == "id"


@pytest.fixture
def offline(tmp_path, monkeypatch):
    monkeypatch.setattr(transport, "should_retry", lambda *args: True)
    client = Client(
        "key", endpoint="http://127.0.0.1", storage_directory=tmp_path, flush_at=500
    )
    yield client
    client.close()


def test_burst_coalesces_snapshots(offline, monkeypatch):
    # Isolate snapshot cost from the public 500-event batch threshold.
    offline.flush_at = 3000
    save = Mock(wraps=storage.save)
    monkeypatch.setattr(storage, "save", save)
    clock = Mock(wraps=time)
    start = time.monotonic()
    monkeypatch.setattr("duckpanel.client.time", clock)
    for i in range(2000):
        clock.monotonic.return_value = start + i * 0.000025
        offline.track("event")
    offline.flush_at = 500
    assert save.call_count <= 3


def test_worker_snapshots_pending_events(offline, path):
    offline.track("pending")
    journal = path.with_suffix(".journal")
    end = time.monotonic() + 1
    while journal.stat().st_size and time.monotonic() < end:
        time.sleep(0.01)
    assert journal.read_bytes() == b""
    assert json.loads(path.read_bytes())["queue"][0]["event"] == "pending"


@pytest.mark.parametrize(
    "method,args",
    [
        ("identify", ("new-id",)),
        ("register", ({"a": 1},)),
        ("opt_out", ()),
        ("opt_in", ()),
        ("flush", ()),
        ("close", ()),
    ],
)
def test_immediate_snapshot(offline, path, monkeypatch, method, args):
    save = Mock(wraps=storage.save)
    monkeypatch.setattr(storage, "save", save)
    with offline._lock:
        offline.track("pending")
        assert not save.called
        getattr(offline, method)(*args)
        assert save.called
        assert path.with_suffix(".journal").read_bytes() == b""
        if method in ("flush", "close"):
            assert json.loads(path.read_bytes())["outbox"]


def test_delivery_persisted_before_next_attempt(offline, path, monkeypatch):
    snapshots = []

    def send(*args):
        snapshots.append(json.loads(path.read_bytes())["outbox"])
        return False

    monkeypatch.setattr(transport, "should_retry", send)
    offline.flush_at = 1
    with offline._lock:
        offline.track("first")
        offline.track("second")
    assert offline.flush(1)
    first, second = snapshots
    assert len(first) == 2
    assert second == first[1:]


@pytest.mark.parametrize(
    "fields", [{}, {"sample": "x"}, {"sample": 2}, {"sample": 0}, {"sample": 1.0}]
)
def test_redraw_sample_keeps_queue(path, restore, monkeypatch, fields):
    snapshot(path, **fields)
    monkeypatch.setattr("duckpanel.client.random.random", lambda: 0.75)
    assert restore()[0]["events"] == [item(1)]
    assert json.loads(path.read_text())["sample"] == 0.75


def test_snapshot_before_groups(path, tmp_path, monkeypatch):
    snapshot(path, super={"$session_start": False, "$groups": {"team": "old"}, "ok": 1})

    events = []

    def send(url, body, timeout):
        events.extend(json.loads(body)["events"])
        return False

    monkeypatch.setattr(transport, "should_retry", send)
    with closing(Client("key", storage_directory=tmp_path)) as client:
        assert client._super == {"ok": 1}
        client.track("next")
    queued, event = events
    assert queued == item(1)
    assert "$groups" not in event["props"]
    assert event["props"]["$session_start"] is True
