# Duckpanel Python SDK

The official Python SDK for [duckpanel](https://duckpanel.io), simple and affordable product analytics.

## Quick start

Use Python 3.10 or newer. The SDK has no runtime dependencies.

```sh
pip install duckpanel
```

Set `DUCKPANEL_PROJECT_KEY` to your project key and initialise once per process. By default, events go to `https://ingest.duckpanel.io` (`duckpanel.DEFAULT_ENDPOINT`).

```python
import os
import duckpanel

client = duckpanel.init(os.environ["DUCKPANEL_PROJECT_KEY"])
client.track("catalog_opened", {"category": "books"})
```

Set `app_version` explicitly or the SDK looks for a single installed distribution for the main module’s top-level package. If the version is unknown, the SDK omits `$app_version`. Events queue on disk and send in batches. Use `client.flush(timeout=5)` to wait up to five seconds for delivery attempts. Call `client.close()` at shutdown.

Pass `release` and `update_id` to `duckpanel.init` or `ServerClient` to include `$release` and `$update_id` on every event. Set `environment` to a value other than `production` to include `$environment` on every event. Error reports always include it.

## Self-hosting

Set `DUCKPANEL_ENDPOINT` to your server's base URL and pass it explicitly to `duckpanel.init` or `ServerClient`. The SDK never reads the endpoint from the environment itself.

```python
import os
import duckpanel

client = duckpanel.init(
    os.environ["DUCKPANEL_PROJECT_KEY"],
    endpoint=os.environ["DUCKPANEL_ENDPOINT"],
)
```

Use an absolute HTTP or HTTPS URL without a query or fragment. The SDK removes trailing slashes and keeps the path prefix. For example, a base URL ending in `/duckpanel/` sends batches to `/duckpanel/v1/batch?key=…`.

Omitting `endpoint` or passing `None`, an empty string or whitespace alone selects the hosted default. For any other invalid value, the SDK warns:

```text
duckpanel: invalid endpoint; expected an http(s) base URL without query or fragment
```

The client stays uninitialised, ignores calls and sends nothing. It never falls back to the hosted default. You can initialise again with a valid endpoint.

## Offline storage

Before `track()` returns, the SDK appends each queued event to a journal and flushes the write to the operating system. The SDK groups about 100 ms of events into one full snapshot, then empties the journal. On restart, it loads the snapshot and replays only newer journal entries. Both files use the SHA-256 hex digest of the UTF-8 project key, with `.json` for the snapshot and `.journal` for the journal.

A hard process kill loses no completed writes, even before the next snapshot. The SDK does not call `fsync`, so a power cut may lose the last 100 ms of events or more, depending on when the operating system writes them to disk. If storage fails, the SDK warns once and continues in memory.

## Identify

After sign-in, call `client.identify("account-42")`. Call `client.reset()` on sign-out to start a new anonymous identity.

Call `client.group(type, group_id, properties)` to associate an account with the device and update its properties. Both clients skip the update when properties are omitted or empty. The client remembers accounts across launches and includes them as `$groups` on tracked events.

Both clients reserve `$session_start`, `$groups`, `$referrer_host` and all property names starting with `$utm_` for SDK use. The SDK warns and drops these properties if you supply them.

## Opt-out

Call `client.opt_out()` to stop collection and clear queued events. Check the saved choice with `client.has_opted_out()`. Call `client.opt_in()` when consent returns. To start with collection disabled, pass `opt_out_by_default=True` at initialisation.

## Lifetime

Pass `ttl={"months": 1}` at initialisation to set a default of one calendar month. Shorten it for an individual event with `client.track("preview", ttl={"days": 2})`. The shorter lifetime wins. Combine whole months, weeks and days for a total of 1 to 3,650 days. A lifetime can only shorten project retention.

## Manual error capture

Pass a caught exception and optional context. Avoid sensitive values in context.

```python
try:
    refresh_catalog()
except OSError as exc:
    client.capture_error(exc, {"operation": "refresh"})
    raise
```

On a user’s device, error frames now send the module path or `/` plus the file name instead of the full path sent in 0.1.0, while servers keep full paths.

Every error report carries `$mechanism: "exception"`. Frame lines start at 1. Columns start at 0 and count UTF-8 bytes as reported by the interpreter. The SDK omits missing positions. Python 3.10 omits columns.

The SDK sends the error message exactly as `str(exc)` gives it. To scrub it, pass a `before_send` function when creating either client, edit `report["$error_message"]` in it and return the report, or return `None` to drop the report.

Both clients refuse these reserved event names in `track`: `$error`, `$timing`, `$app_start`, `$screen_load`, `$web_vitals`, `$hang`, `$frame_stats` and `$network_stats`.

## Uncaught errors

Set `capture_errors=True` when creating the device client to report uncaught exceptions. The SDK chains `sys.excepthook` and `threading.excepthook`, preserving Python’s usual output and exit behaviour. Call `client.close()` to remove the hooks.

## Timings

```python
client.time("import")
n = import_rows()
client.time_end("import", {"rows": n})
```

The device client measures whole milliseconds with a monotonic clock. It allows up to 100 running timers, warns on misuse and drops durations over 24 hours. Timings exclude super properties.

## Screens

Call `client.screen(name)` to include the current screen as `$screen_name` on tracked events, user updates and error reports. The device client sends the name as given, truncated to 200 characters. Keep IDs out of names. For paths, use `client.screen(duckpanel.route_name(path))`.

## Performance options

The device client accepts `performance` and `performance_sample_rate` for contract compatibility. Python collects no automatic performance measurements.

## Server

Share one thread-safe `ServerClient` per worker process. This standard-library WSGI example assumes authentication middleware sets `REMOTE_USER`.

```python
import os
from duckpanel import ServerClient

client = ServerClient(os.environ["DUCKPANEL_PROJECT_KEY"])


def application(environ, start_response):
    user_id = environ["REMOTE_USER"]
    client.track(user_id, "request_received")
    request = client.context(user_id, {"method": environ["REQUEST_METHOD"]})
    request.track("catalog_opened")
    start_response("200 OK", [("Content-Type", "text/plain")])
    return [b"Catalog"]
```

Pass a non-blank string `distinct_id` to each event or user update. A context handle binds the ID and a copy of the properties for calls through that handle only. Event properties override context properties. Because one process serves many users, the client has no current user, sessions, `identify()`, `reset()`, `register()` or opt-out controls. Check consent in your application before tracking.

Call `client.group(distinct_id, type, group_id, properties)` to update an account. To associate groups with an individual call, pass `groups=` to `track`, `set_user_properties`, `set_once` or `increment` on the client or a context.

For errors, an explicit non-empty string passed as `distinct_id` to `capture_error` takes precedence over the context handle’s ID. If you omit `distinct_id`, `request.capture_error(exc)` uses the handle’s ID and `client.capture_error(exc)` uses `$server`. An explicit empty string or non-string value (including `None`) triggers a warning and drops the report. Automatic hooks (`capture_errors=True`) also use `$server`. Every SDK uses this fixed literal and never generates or stores it as an identity.

`$app_version` is your application’s version. The client uses `app_version` first, then the host application’s package metadata. It never uses the SDK version and omits the field if unknown.

Events queue in memory only. Call `client.shutdown()` when the worker stops to allow up to five seconds for delivery by default (`shutdown_timeout_ms=5000`). The example relies on `atexit` for normal exit. A client created on the main thread with the default SIGTERM handler also flushes before re-raising SIGTERM. If your application handles SIGTERM, call `shutdown()` during cleanup.

### Timings

End a timer with optional properties, or let it end when a block exits.

```python
timer = client.time("import", user_id)
n = import_rows()
timer.end({"rows": n})

with client.time("import", user_id):
    import_rows()
```

Timers use a monotonic clock and round to whole milliseconds. The SDK warns and drops timings over 24 hours. A second `end()` warns and sends nothing. `request.time(name)` uses the bound ID. Timings include neither `default_props` nor context properties.

## Conformance

Both clients meet duckpanel contract 1.3 in the untagged suite (device 67 PASS / 0 FAIL / 20 SKIP, server 49 PASS / 0 FAIL / 1 SKIP). The device client skips some performance rules and the hang, attachment, web source and rage click rules because Python measures none of them automatically. The suite skips C-SRV-8 because a long-running Python process keeps running after each response and needs no `per_request` flush.
