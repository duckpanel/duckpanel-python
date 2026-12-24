import linecache
import sys
import traceback
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from test_delivery import server as server  # noqa: PLC0414 - pytest fixture
from test_server import create, events

from duckpanel import ServerClient, errors
from duckpanel import server as hooks


@pytest.mark.parametrize("value", ["ascii", "éé"])
def test_positions(server, value):
    device = server.create(capture_errors=False)
    with create(server) as client:
        try:
            line = sys._getframe().f_lineno + 1
            if value == "éé": raise ValueError()  # fmt: skip
            raise ValueError()
        except ValueError as exc:
            if value == "ascii":
                line += 1
            prefix = linecache.getline(__file__, line).split("raise")[0]
            device.capture_error(exc)
            device.close()
            client.capture_error(exc)
    reports = [e["props"] for e in events(server) if e["event"] == "$error"]
    assert len(reports) == 2
    for report in reports:
        assert report["$mechanism"] == "exception"
        frame = report["$frames"][0]
        assert frame["line"] == line
        if sys.version_info >= (3, 11):
            assert frame["column"] == len(prefix.encode())
        else:
            assert "column" not in frame


@pytest.mark.parametrize("line", [None, 0, -1])
def test_missing_positions(monkeypatch, line):
    frame = SimpleNamespace(filename="app.py", name="run", lineno=line, colno=None)
    monkeypatch.setattr(traceback, "extract_tb", lambda tb, limit: [frame])
    report = errors.report_for(ValueError(), None, [], {})
    assert "line" not in report["$frames"][0]
    assert "column" not in report["$frames"][0]


def test_fallback_and_hooks(monkeypatch):
    reports = []
    frame = SimpleNamespace(filename="app.py", name="run", lineno=None, colno=None)
    monkeypatch.setattr(traceback, "extract_stack", lambda: [frame, frame])
    monkeypatch.setattr(sys, "excepthook", lambda *args: None)
    monkeypatch.setattr("threading.excepthook", lambda args: None)
    with ServerClient(
        "key",
        endpoint="http://127.0.0.1:9",
        capture_errors=True,
        before_send=reports.append,
    ) as client:
        client.capture_error(ValueError())
        hooks._uncaught(ValueError, ValueError(), None)
        hooks._thread_uncaught(SimpleNamespace(exc_value=ValueError()))
    assert [r["$handled"] for r in reports] == [True, False, False]
    for report in reports:
        assert report["$mechanism"] == "exception"
        assert "line" not in report["$frames"][0]
        assert "column" not in report["$frames"][0]


def test_non_error_exit(monkeypatch):
    main, thread = Mock(), Mock()
    monkeypatch.setattr(sys, "excepthook", main)
    monkeypatch.setattr("threading.excepthook", thread)
    reports = []
    with ServerClient(
        "key",
        endpoint="http://127.0.0.1:9",
        capture_errors=True,
        before_send=reports.append,
    ):
        exc = KeyboardInterrupt()
        args = SimpleNamespace(exc_value=SystemExit())
        result = hooks._uncaught(KeyboardInterrupt, exc, None)
        thread_result = hooks._thread_uncaught(args)
        assert not reports
        main.assert_called_once_with(KeyboardInterrupt, exc, None)
        thread.assert_called_once_with(args)
        assert result is main.return_value
        assert thread_result is thread.return_value
        hooks._uncaught(ValueError, ValueError(), None)
        assert len(reports) == 1


@pytest.mark.parametrize(
    ("name", "module", "expected"),
    [
        ("/home/user/app/main.py", "__main__", "/main.py"),
        (r"C:\Users\user\app\main.py", None, "/main.py"),
        ("C:/app/main.py", None, "/main.py"),
        (r"\\share\app\main.py", None, "/main.py"),
        ("file:///home/user/app/dist/main.js?x=1#y", None, "/main.js"),
        ("app/main.py", None, "app/main.py"),
        (r"app\..\main.py", None, "/main.py"),
        ("http://example.org/main.js", None, "http://example.org/main.js"),
        ("https://example.org/main.js", None, "https://example.org/main.js"),
        ("<stdin>", None, "<stdin>"),
        ("<frozen importlib._bootstrap>", None, "<frozen importlib._bootstrap>"),
        ("/app/", None, None),
        (r"C:\app\pkg\sub\mod.py", "pkg.sub.mod", "pkg/sub/mod.py"),
        ("/app/pkg/__init__.py", "pkg", "pkg/__init__.py"),
        ("/app/otherpkg/mod.py", "pkg.mod", "/mod.py"),
    ],
)
def test_device_file(name, module, expected):
    assert errors.device_file(name, module) == expected


def test_frame_files(server):
    path = "/app/site-packages/pkg/mod.py"
    device = server.create(capture_errors=False)
    with create(server) as client:
        try:
            exec(  # noqa: S102 - fixed source with a synthetic filename
                compile("raise ValueError()", path, "exec"), {"__name__": "pkg.mod"}
            )
        except ValueError as exc:
            device.capture_error(exc)
            device.close()
            client.capture_error(exc)
    short, full = [
        e["props"]["$frames"] for e in events(server) if e["event"] == "$error"
    ]
    assert [f["file"] for f in full] == [path, __file__]
    assert short[0]["file"] == "pkg/mod.py"
    assert short[0]["in_app"] is False
    assert short[1]["file"] in ("test_frames.py", "/test_frames.py")


def test_missing_device_file():
    try:
        exec(compile("raise ValueError()", "/app/", "exec"))  # noqa: S102
    except ValueError as exc:
        report = errors.report_for(exc, None, [], {}, device=True)
    assert "file" not in report["$frames"][0]
