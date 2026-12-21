from importlib.metadata import version

import duckpanel


def test_sdk_metadata() -> None:
    assert duckpanel.SDK_NAME == "python"
    assert duckpanel.__version__ == version("duckpanel") == "0.1.0"


def test_before_init_warns_without_collecting(monkeypatch):
    from duckpanel import client

    monkeypatch.setattr(client, "_default", None)
    warnings = []
    sdk = duckpanel.default_client(logger=warnings.append)
    sdk.track("early")
    sdk.register({"early": True})
    sdk.opt_out()
    assert not sdk.has_opted_out()
    assert warnings and all(w.startswith("duckpanel: ") for w in warnings)


def test_c_locale_is_not_a_language(monkeypatch):
    from duckpanel import client

    monkeypatch.setattr(client.locale, "getlocale", lambda: ("C", "UTF-8"))
    assert "$locale" not in client.automatic_properties(None)
