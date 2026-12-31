# Changelog

## 0.2.0 (2026-12-31)

This release moves both clients to contract 1.3. You can time your own operations, name the current screen, attach accounts to events with groups, and have every event carry its release and environment. Two things to check when you upgrade: a device client that already passes `capture_errors=True` now really reports uncaught errors, and device error frames no longer send full file paths. The details follow.

- Both clients now send `$release` and `$update_id` on every event when set at initialisation. They send `$environment` when it differs from `production`. Error reports always include `$environment`.
- Device clients mark the first event of each session with `$session_start: true`.
- Device clients add the current screen as `$screen_name` to tracked events and user updates.
- Device clients remember accounts across launches with `group(type, group_id, properties)` and send them as `$groups`.
- Server clients support `group(distinct_id, type, group_id, properties)`. Server clients and contexts accept `groups=` on `track`, `set_user_properties`, `set_once` and `increment`.
- The SDK now warns and drops properties named `$session_start`, `$groups`, `$referrer_host` or `$utm_*` passed to `track`, `register`, `default_props` or a context. It refuses `track("$group_set")`.
- On a user’s device, error frames now send the module path or `/` plus the file name instead of the full path sent in 0.1.0, while servers keep full paths.
- A server context created without a valid `distinct_id` still warns, and now keeps its properties for calls that pass their own `distinct_id`.
- With `capture_errors=True`, both clients leave non-error exits such as Ctrl-C (`KeyboardInterrupt`) and `SystemExit` to Python without sending an error report.
- Device clients now measure durations with `time` and `time_end`.
- Device clients can set `screen` to include `$screen_name` in error reports. Use `duckpanel.route_name` to normalise paths.
- Device clients accept `performance` and `performance_sample_rate`.
- On the device client, `capture_errors=True` was accepted and ignored in 0.1.0; it now installs uncaught-error hooks, so an app that already passes it starts sending uncaught errors after upgrading.
- Server clients and contexts return timer handles from `time()` (contract 1.3 C-SRV-11).
- Every error report includes `$mechanism: "exception"`.
- `track` refuses reserved performance event names.
- Error frames omit any line or column the interpreter does not provide.

## 0.1.0 (2026-12-21)

The first Python SDK release includes device and server clients that meet
duckpanel contract 1.2. Both clients default to `https://ingest.duckpanel.io`
when the endpoint is omitted.

- The device client persists event batches, supports identity and consent
  controls, and enforces event lifetimes. `track()` appends each queued event
  to a journal. Events tracked close together share a full snapshot to reduce
  disk writes.
- `ServerClient` supports multi-user backends with request contexts and
  in-memory batching.
- Both clients support gzip delivery, retries and manual error capture.
