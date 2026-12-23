import json

import pytest

from duckpanel import Client

DEFAULTS = dict.fromkeys(
    ("app_start", "screen_load", "web_vitals", "hangs", "frames", "network"), True
)


@pytest.mark.parametrize(
    "value",
    [
        None,
        {"frames": False},
        "x",
        {"frames": "no"},
        {"bogus": True},
        {"frames": False, "bad": True},
    ],
)
def test_performance(tmp_path, value):
    warnings = []
    c = Client(
        "key",
        endpoint="http://127.0.0.1:9",
        storage_directory=tmp_path,
        logger=warnings.append,
        performance=value,
    )
    c.close()
    if value == {"frames": False}:
        assert c._performance == {**DEFAULTS, "frames": False}
    else:
        assert c._performance == DEFAULTS
    assert c._performance_sample_rate == 1
    assert warnings == (
        []
        if value in (None, {"frames": False})
        else ["duckpanel: invalid performance, using defaults"]
    )


@pytest.mark.parametrize(
    ("rate", "expected", "warning"),
    [
        (1.5, 1, "duckpanel: performance_sample_rate clamped to 0–1"),
        (-1, 0, "duckpanel: performance_sample_rate clamped to 0–1"),
        ("x", 1, "duckpanel: invalid performance_sample_rate, using 1"),
        (True, 1, "duckpanel: invalid performance_sample_rate, using 1"),
        (float("nan"), 1, "duckpanel: invalid performance_sample_rate, using 1"),
        (0.25, 0.25, None),
    ],
)
def test_rate(tmp_path, rate, expected, warning):
    warnings = []
    c = Client(
        "key",
        endpoint="http://127.0.0.1:9",
        storage_directory=tmp_path,
        logger=warnings.append,
        performance_sample_rate=rate,
    )
    c.close()
    assert c._performance == DEFAULTS
    assert c._performance_sample_rate == expected
    assert warnings == ([warning] if warning else [])


def test_sample(tmp_path, monkeypatch):
    draws = iter([0.25])
    monkeypatch.setattr("duckpanel.client.random.random", lambda: next(draws))
    c = Client("key", endpoint="http://127.0.0.1:9", storage_directory=tmp_path)
    c.close()
    assert isinstance(c._sample, float) and 0 <= c._sample < 1
    assert json.loads(c._path.read_text())["sample"] == c._sample
    resumed = Client("key", endpoint="http://127.0.0.1:9", storage_directory=tmp_path)
    assert resumed._sample == c._sample
    for action in (resumed.reset, resumed.opt_out, resumed.opt_in):
        action()
        assert resumed._sample == c._sample
        assert json.loads(c._path.read_text())["sample"] == c._sample
    resumed.close()
