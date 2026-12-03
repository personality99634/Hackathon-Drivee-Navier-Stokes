# Trip telemetry reporter regression tests

Run from the repository root:

```powershell
.\.venv\Scripts\python.exe android/telemetry-test/run.py
```

The harness compiles the production `TripTrace.java` with a minimal in-memory
JSON implementation, a recording `ApiClient`, and a deterministic scheduler.
It advances past seven seconds of worker queue delay and twelve seconds of
HTTP delay without sleeping or making requests. Other cases cover trace
isolation, non-2xx responses, cancellation, unknown network failures, expiry,
retry identity, and a concurrent producer while an HTTP batch is in flight.
This verifies reporter behavior, not Android execution or real server ownership.

Delivery is best effort, in memory, on the separate telemetry executor. Events
wait for the same trace's first valid HTTP response (100–599); this is only a
delivery gate, and the server still independently authorizes every event. Each
request contains at most 50 events from one trace. A rejected trace cannot make
another trace's batch fail. Later UI events retain their trace's readiness.

The reporter holds at most 512 events, including its in-flight batch. Overflow
evicts the oldest queued events. Events expire after ten minutes; successful
events and exhausted retries are removed. A failed event gets at most four
attempts, with a two-second retry delay and unchanged event IDs. Ready batches
are scheduled with a 250 ms coalescing delay. The single telemetry executor can
still be occupied by an earlier telemetry request until its HTTP timeout.

A request cancelled before any valid HTTP response discards its pending
events. A failure without any HTTP response remains pending until expiry or
buffer pressure, unless that same trace later receives an HTTP response.
Cancellation or failure after a response remains eligible for delivery.
Process death loses the in-memory buffer; there is no disk persistence or
guaranteed delivery. No completed-trace registry is retained by the reporter.
