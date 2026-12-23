# Changelog

## Unreleased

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
