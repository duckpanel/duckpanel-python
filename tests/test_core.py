import json
import os
import subprocess
import sys
from pathlib import Path
from uuid import UUID

import pytest

from duckpanel.ttl import event_ttl_days, ttl_days, valid_ttl
from duckpanel.validation import valid_track
from duckpanel.wire import batch_body, batch_path, build_event

FIXTURES = (
    Path(os.getenv("DUCKPANEL_CONTRACT") or ".cache/sdk-contract-v1.2.0") / "fixtures"
)
REQUESTS = sorted((FIXTURES / "requests").glob("*.json"))
WARNING = "duckpanel: ttl must be { months, weeks, days } in whole numbers, adding up to 1 to 3650 days; ignored"


@pytest.mark.parametrize("path", REQUESTS, ids=lambda p: p.stem)
def test_wire(path):
    expected = json.loads(path.read_text())
    assert batch_path("test") == expected["_url"]
    expected = {k: v for k, v in expected.items() if not k.startswith("_")}
    expected["sdk"].update(name="python", version="0.1.0")
    events = [build_event(**item) for item in expected["events"]]
    actual = json.loads(batch_body(events, expected["sdk"].get("dropped", 0)))
    assert UUID(actual["batch_id"]).version == 4
    expected["batch_id"] = actual["batch_id"]
    assert json.dumps(actual, sort_keys=True) == json.dumps(expected, sort_keys=True)


def test_batch_limits():
    assert len(REQUESTS) >= 6
    assert batch_path("a&b") == "/v1/batch?key=a%26b"
    event = build_event("open", 0, "id", {})
    assert len(json.loads(batch_body([event] * 500))["events"]) == 500
    for events in ([], [event] * 501):
        with pytest.raises(ValueError):
            batch_body(events)
    with pytest.raises(ValueError):
        batch_body([build_event("open", 0, "id", {"n": float("nan")})])


def test_valid_boundaries():
    props = {str(i): None for i in range(253)}
    props.update(session="é" * 4095, nested=[{"a": [1]}])
    assert valid_track("😀" * 255, props, pytest.fail)


@pytest.mark.parametrize(
    "name,props",
    [
        ("", {}),
        (1, {}),
        ("😀" * 256, {}),
        ("$error", {}),
        ("a", None),
        ("a", {str(i): 0 for i in range(255)} | {"session": 1}),
        ("a", {"x": "é" * 4095 + "a"}),
        ("a", {"x": [{"a": [{}]}]}),
        *[("a", {"nested": [float(n)]}) for n in ("nan", "inf", "-inf")],
    ],
)
def test_invalid_track(name, props):
    warnings = []
    assert not valid_track(name, props, warnings.append)
    assert len(warnings) == 1 and warnings[0].startswith("duckpanel: ")


def test_ttl_cases():
    cases = json.loads((FIXTURES / "ttl-cases.json").read_text())
    assert len(cases) == 8
    for case in cases:
        ttl, now = case["ttl"], case["time_ms"]
        warnings = []
        assert ttl_days(ttl, now) == case["days"]
        assert event_ttl_days(ttl, now) == case.get("event_days", case["days"])
        valid = case.get("init_valid", True)
        assert valid_ttl(ttl, now, warnings.append) == (ttl if valid else None)
        assert warnings == ([] if valid else [WARNING])


def test_ttl_west_of_utc():
    subprocess.run(
        [sys.executable, "-m", "pytest", f"{__file__}::test_ttl_cases"],
        env={**os.environ, "TZ": "America/Los_Angeles"},
        check=True,
    )


@pytest.mark.parametrize(
    "ttl",
    [
        {},
        1,
        [],
        {"year": 1},
        {"days": True},
        {"days": -1},
        {"weeks": 1.5},
        {"days": float("nan")},
        {"months": 10**100},
        {"days": 0},
        {"days": 3651},
    ],
)
def test_invalid_ttl(ttl):
    warnings = []
    assert valid_ttl(ttl, 0, warnings.append) is None
    assert warnings == [WARNING]


def test_ttl_limits():
    assert valid_ttl(None, 0, pytest.fail) is None
    for days in (1, 3650):
        assert valid_ttl({"days": days}, 0, pytest.fail) == {"days": days}


@pytest.mark.parametrize(
    "name",
    [
        "$error",
        "$timing",
        "$app_start",
        "$screen_load",
        "$web_vitals",
        "$hang",
        "$frame_stats",
        "$network_stats",
    ],
)
def test_reserved_name(name):
    warnings = []
    assert not valid_track(name, {}, warnings.append)
    assert warnings == [f"duckpanel: {name} is reserved"]


def test_internal_timing():
    assert valid_track("$timing", {}, pytest.fail, internal=True)
    warnings = []
    assert not valid_track("$timing", [], warnings.append, internal=True)
    assert warnings == ["duckpanel: properties must be an object"]
