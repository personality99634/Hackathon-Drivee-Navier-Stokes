package ru.drive.demo;

import org.json.JSONArray;
import org.json.JSONObject;
import java.util.ArrayDeque;
import java.util.ArrayList;
import java.util.Iterator;
import java.util.UUID;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.TimeUnit;

/** Monotonic action timing. Delivery never runs on the UI or action executors. */
final class TripTrace {
    interface Sink { void add(JSONObject event, boolean responseReceived); }
    final String id = UUID.randomUUID().toString();
    final String runId, operation;
    volatile String orderId;
    private final long started = System.nanoTime();
    private final Sink sink;
    private boolean responseReceived;
    private final ArrayDeque<JSONObject> awaitingOrder = new ArrayDeque<>();

    TripTrace(String run, String order, String operation, Sink sink) {
        runId = run; orderId = order; this.operation = operation; this.sink = sink;
        mark("request_started", "");
    }
    double elapsed() { return (System.nanoTime() - started) / 1_000_000.0; }
    /** Ordinal voice commands acquire their exact order only from the server result. */
    synchronized void bindOrder(String value) {
        if (orderId != null && !orderId.isEmpty() || value == null) return;
        String candidate = value.trim();
        if (candidate.isEmpty() || "null".equalsIgnoreCase(candidate)) return;
        orderId = candidate;
        while (!awaitingOrder.isEmpty()) {
            try { sink.add(awaitingOrder.removeFirst().put("order_id", orderId), responseReceived); }
            catch (Exception ignored) { /* Telemetry cannot block the resolved command. */ }
        }
    }
    void mark(String stage, String detail) { mark(stage, detail, null, null); }
    synchronized void mark(String stage, String detail, Double duration, Integer status) {
        try {
            if ("http_response_received".equals(stage) && status != null && status >= 100 && status <= 599)
                responseReceived = true;
            JSONObject event = new JSONObject().put("event_id", UUID.randomUUID().toString())
                    .put("trace_id", id).put("run_id", runId).put("order_id", orderId)
                    .put("operation", operation).put("stage", stage).put("elapsed_ms", elapsed());
            if (duration != null) event.put("duration_ms", Math.max(0, duration));
            if (status != null && status >= 100 && status <= 599) event.put("status_code", status);
            if (detail != null && !detail.isEmpty()) event.put("detail", detail.substring(0, Math.min(256, detail.length())));
            if (orderId == null || orderId.isEmpty()) {
                // Preserve original monotonic timings until the server resolves a spoken ordinal.
                // Unknown targets never reach the strict telemetry API.
                if (awaitingOrder.size() >= 256) awaitingOrder.removeFirst();
                awaitingOrder.addLast(event);
            } else sink.add(event, responseReceived);
        } catch (Exception ignored) { /* Diagnostics must never affect a trip. */ }
    }

    static final class Reporter implements Sink {
        interface Clock { long now(); }
        interface Cancellation { void cancel(); }
        interface Scheduler { Cancellation schedule(Runnable task, long delayMs); }
        private static final int CAPACITY = 512, BATCH_SIZE = 50, MAX_ATTEMPTS = 4;
        private static final long RETENTION_MS = 10 * 60 * 1000, FLUSH_MS = 250, RETRY_MS = 2000;
        private static final ScheduledExecutorService DELIVERY = Executors.newSingleThreadScheduledExecutor(r -> {
            Thread thread = new Thread(r, "trip-telemetry"); thread.setDaemon(true); return thread;
        });
        private static final class Entry {
            final JSONObject event;
            final String traceId;
            final long createdAt;
            boolean ready;
            int attempts;
            long retryAt;
            Entry(JSONObject event, boolean ready, long now) {
                this.event = event; this.ready = ready; createdAt = now;
                traceId = event.optString("trace_id", "");
            }
        }
        private final ApiClient client;
        private final Clock clock;
        private final Scheduler scheduler;
        private final ArrayDeque<Entry> queue = new ArrayDeque<>();
        private Cancellation scheduled;
        private long scheduledAt = Long.MAX_VALUE, scheduleGeneration;
        private int inFlight;
        Reporter(ApiClient client) {
            this(client, () -> System.nanoTime() / 1_000_000L, (task, delay) -> {
                java.util.concurrent.ScheduledFuture<?> future = DELIVERY.schedule(task, delay, TimeUnit.MILLISECONDS);
                return () -> future.cancel(false);
            });
        }
        Reporter(ApiClient client, Clock clock, Scheduler scheduler) {
            this.client = client; this.clock = clock; this.scheduler = scheduler;
        }
        @Override public synchronized void add(JSONObject event, boolean responseReceived) {
            long now = clock.now();
            expire(now);
            String traceId = event.optString("trace_id", "");
            boolean cancelled = !responseReceived && "request_cancelled".equals(event.optString("stage", ""));
            for (Iterator<Entry> it = queue.iterator(); it.hasNext();) {
                Entry entry = it.next();
                if (!entry.traceId.equals(traceId)) continue;
                if (cancelled) it.remove();
                else if (responseReceived) entry.ready = true;
            }
            // A request cancelled before HTTP cannot establish server-side trace ownership.
            if (!cancelled) {
                while (queue.size() + inFlight >= CAPACITY) queue.removeFirst();
                queue.addLast(new Entry(event, responseReceived, now));
            }
            scheduleNext(now);
        }
        synchronized int bufferedEvents() { return queue.size() + inFlight; }
        private void expire(long now) {
            for (Iterator<Entry> it = queue.iterator(); it.hasNext();)
                if (now - it.next().createdAt >= RETENTION_MS) it.remove();
        }
        private void scheduleNext(long now) {
            if (inFlight != 0) return;
            long next = Long.MAX_VALUE;
            for (Entry entry : queue) {
                next = Math.min(next, entry.createdAt + RETENTION_MS);
                if (entry.ready) next = Math.min(next, Math.max(now + FLUSH_MS, entry.retryAt));
            }
            if (scheduled != null && scheduledAt <= next && next != Long.MAX_VALUE) return;
            if (scheduled != null) scheduled.cancel();
            scheduled = null; scheduledAt = next;
            long generation = ++scheduleGeneration;
            if (next != Long.MAX_VALUE)
                scheduled = scheduler.schedule(() -> flush(generation), Math.max(0, next - now));
        }
        private void flush(long generation) {
            ArrayList<Entry> entries = new ArrayList<>();
            synchronized (this) {
                if (generation != scheduleGeneration) return;
                scheduled = null; scheduledAt = Long.MAX_VALUE;
                long now = clock.now();
                expire(now);
                String traceId = null;
                for (Iterator<Entry> it = queue.iterator(); it.hasNext() && entries.size() < BATCH_SIZE;) {
                    Entry entry = it.next();
                    if (!entry.ready || entry.retryAt > now) continue;
                    if (traceId == null) traceId = entry.traceId;
                    if (!traceId.equals(entry.traceId)) continue;
                    entry.attempts++;
                    entries.add(entry); it.remove();
                }
                if (entries.isEmpty()) { scheduleNext(now); return; }
                inFlight = entries.size();
            }
            boolean success = false;
            try {
                JSONArray batch = new JSONArray();
                for (Entry entry : entries) batch.put(entry.event);
                // One trace per request: an unauthorized trace cannot reject another trace's events.
                client.telemetry(new JSONObject().put("events", batch)); success = true;
            } catch (Exception ignored) { /* Bounded retries keep disconnected clients inexpensive. */ }
            synchronized (this) {
                long now = clock.now();
                inFlight = 0;
                expire(now);
                if (!success) {
                    for (int i = entries.size() - 1; i >= 0; i--) {
                        Entry entry = entries.get(i);
                        if (entry.attempts < MAX_ATTEMPTS && now - entry.createdAt < RETENTION_MS) {
                            entry.retryAt = now + RETRY_MS;
                            queue.addFirst(entry);
                        }
                    }
                }
                scheduleNext(now);
            }
        }
    }
}
