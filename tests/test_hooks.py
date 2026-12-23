import json
import sys
import threading
from unittest.mock import Mock

import pytest
from test_delivery import server as server  # noqa: PLC0414

from duckpanel import Client


@pytest.fixture(autouse=True)
def previous(monkeypatch):
    main, thread = Mock(), Mock()
    monkeypatch.setattr(sys, "excepthook", main)
    monkeypatch.setattr(threading, "excepthook", thread)
    return main, thread


@pytest.mark.parametrize(
    "options",
    [{}, {"capture_errors": False}, {"capture_errors": "yes"}, {"capture_errors": 1}],
)
def test_opt_in(server, previous, options):
    server.create(**options)
    assert (sys.excepthook, threading.excepthook) == previous


def test_hooks(server, previous):
    main, thread = previous
    seen = []

    def inspect(report):
        seen.append((report["$handled"], report["$fatal"], report["$screen_name"]))
        return report

    c = server.create(capture_errors=True, before_send=inspect)
    c.screen("Home")
    err = ValueError("main")
    assert sys.excepthook(ValueError, err, None) is main.return_value
    main.assert_called_once_with(ValueError, err, None)
    args = threading.ExceptHookArgs((RuntimeError, RuntimeError("worker"), None, None))
    assert threading.excepthook(args) is thread.return_value
    thread.assert_called_once_with(args)
    empty = threading.ExceptHookArgs((SystemExit, None, None, None))
    threading.excepthook(empty)
    thread.assert_called_with(empty)
    c.capture_error(KeyError("manual"))
    assert seen == [
        (False, True, "Home"),
        (False, False, "Home"),
        (True, False, "Home"),
    ]
    assert [e["event"] for e in c._queue] == ["$error"] * 3
    for event, (handled, fatal, _) in zip(c._queue, seen):
        props = event["props"]
        assert props["$mechanism"] == "exception"
        assert props["$handled"] is handled
        assert props["$fatal"] is fatal


@pytest.mark.parametrize("mode", ["before_send", "opt_out", "capture"])
def test_always_chains(server, previous, mode):
    c = server.create(capture_errors=True, before_send=Mock(side_effect=ValueError))
    if mode == "opt_out":
        c.opt_out()
    if mode == "capture":
        c._capture = Mock(side_effect=RuntimeError)
    err = ValueError()
    sys.excepthook(ValueError, err, None)
    previous[0].assert_called_once_with(ValueError, err, None)
    assert not c._queue


def test_previous_exception(server, previous):
    failure = RuntimeError()
    previous[0].side_effect = failure
    server.create(capture_errors=True)
    with pytest.raises(RuntimeError) as caught:
        sys.excepthook(ValueError, ValueError(), None)
    assert caught.value is failure


def test_pending_delivery(server, previous):
    c = server.create(capture_errors=True)
    server.gate.clear()
    c.track("pending")
    c.flush(0)
    assert server.seen.wait(2)
    err = ValueError()
    sys.excepthook(ValueError, err, None)
    assert not server.gate.is_set()
    with c._lock:
        assert len(c._outbox) == 1
    previous[0].assert_called_once_with(ValueError, err, None)
    assert json.loads(c._path.read_text())["queue"][0]["event"] == "$error"
    server.gate.set()


def test_foreign_hooks(server, previous, monkeypatch):
    c = server.create(capture_errors=True)
    main, thread = Mock(wraps=sys.excepthook), Mock(wraps=threading.excepthook)
    monkeypatch.setattr(sys, "excepthook", main)
    monkeypatch.setattr(threading, "excepthook", thread)
    c.close()
    assert sys.excepthook is main and threading.excepthook is thread
    err = ValueError()
    sys.excepthook(ValueError, err, None)
    args = threading.ExceptHookArgs((ValueError, err, None, None))
    threading.excepthook(args)
    previous[0].assert_called_once_with(ValueError, err, None)
    previous[1].assert_called_once_with(args)
    assert not c._queue


@pytest.mark.parametrize("first", [0, 1])
def test_two_clients(server, previous, first):
    clients = [server.create(capture_errors=True) for _ in range(2)]
    sys.excepthook(ValueError, ValueError(), None)
    assert [len(c._queue) for c in clients] == [1, 1]
    clients[first].close()
    clients[1 - first].close()
    assert sys.excepthook is previous[0]
    assert threading.excepthook is previous[1]


@pytest.mark.parametrize(("key", "endpoint"), [("", None), ("key", "ftp://x")])
def test_closed_at_init(previous, key, endpoint):
    Client(key, endpoint=endpoint, capture_errors=True)
    assert (sys.excepthook, threading.excepthook) == previous


@pytest.mark.parametrize("kind", [KeyboardInterrupt, SystemExit, GeneratorExit])
def test_non_error_exit(server, previous, kind):
    main, thread = previous
    c = server.create(capture_errors=True)
    exc = kind()
    assert sys.excepthook(kind, exc, None) is main.return_value
    main.assert_called_once_with(kind, exc, None)
    args = threading.ExceptHookArgs((kind, exc, None, None))
    assert threading.excepthook(args) is thread.return_value
    thread.assert_called_once_with(args)
    assert not c._queue
    sys.excepthook(ValueError, ValueError(), None)
    assert len(c._queue) == 1
