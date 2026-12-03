package ru.drive.demo;

import org.json.JSONArray;
import org.json.JSONObject;
import java.util.ArrayList;
import java.util.HashSet;
import java.util.PriorityQueue;
import java.util.Set;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicReference;

public final class TripTraceTest {
    private static int passed;
    private static final long TEN_MINUTES = 600_000;

    private static final class Time implements TripTrace.Reporter.Clock, TripTrace.Reporter.Scheduler {
        private final class Task implements Comparable<Task>, TripTrace.Reporter.Cancellation {
            final long at, sequence;
            final Runnable run;
            boolean cancelled;
            Task(Runnable run, long delay) { this.run = run; at = now + delay; sequence = ++counter; }
            public int compareTo(Task other) {
                int order = Long.compare(at, other.at);
                return order != 0 ? order : Long.compare(sequence, other.sequence);
            }
            public void cancel() { cancelled = true; tasks.remove(this); }
        }
        private long now, counter;
        private final PriorityQueue<Task> tasks = new PriorityQueue<>();
        public long now() { return now; }
        public TripTrace.Reporter.Cancellation schedule(Runnable run, long delay) {
            check(delay >= 0, "negative delay");
            Task task = new Task(run, delay); tasks.add(task); return task;
        }
        void advance(long millis) {
            long until = now + millis;
            int calls = 0;
            while (!tasks.isEmpty() && tasks.peek().at <= until) {
                check(++calls < 10_000, "scheduler busy loop");
                Task task = tasks.remove(); now = task.at;
                if (!task.cancelled) task.run.run();
            }
            now = Math.max(now, until);
        }
        int pending() { return tasks.size(); }
    }

    private static final class Harness {
        final Time time = new Time();
        final ApiClient api = new ApiClient();
        final TripTrace.Reporter reporter = new TripTrace.Reporter(api, time, time);
        TripTrace trace() { return new TripTrace("run", "order", "accept", reporter); }
        void response(TripTrace trace, int status) { trace.mark("http_response_received", "POST /accept", 1.0, status); }
    }

    private static void check(boolean value, String message) { if (!value) throw new AssertionError(message); }
    private static ArrayList<JSONObject> events(ArrayList<JSONArray> batches) {
        ArrayList<JSONObject> result = new ArrayList<>();
        for (JSONArray batch : batches)
            for (int i = 0; i < batch.length(); i++) result.add(batch.optJSONObject(i));
        return result;
    }
    private static void isolated(ArrayList<JSONArray> batches) {
        for (JSONArray batch : batches) {
            check(batch.length() > 0 && batch.length() <= 50, "invalid batch size");
            String trace = batch.optJSONObject(0).getString("trace_id");
            for (int i = 1; i < batch.length(); i++)
                check(trace.equals(batch.optJSONObject(i).getString("trace_id")), "mixed traces in one request");
        }
    }
    private static void passed(String name) { passed++; System.out.println("PASS " + name); }

    private static void delayedWorker() {
        Harness h = new Harness();
        TripTrace trace = h.trace();
        trace.mark("worker_queued", "");
        h.time.advance(7_000); // Longer than all four retries of the old reporter combined.
        check(h.api.attempts.isEmpty(), "unconfirmed queue made telemetry requests");
        check(h.reporter.bufferedEvents() == 2, "early queue markers were lost");
        trace.mark("worker_started", "");
        trace.mark("http_started", "");
        h.time.advance(12_000); // A slow HTTP response must not start telemetry retries either.
        check(h.api.attempts.isEmpty(), "HTTP in progress was considered confirmed");
        h.response(trace, 200);
        h.time.advance(250);
        ArrayList<JSONObject> events = events(h.api.delivered);
        check(events.size() == 5, "initial markers not delivered with HTTP response");
        check(events.get(0).getString("stage").equals("request_started"), "first event lost");
        check(events.get(1).getString("stage").equals("worker_queued"), "queue timing lost");
        check(h.reporter.bufferedEvents() == 0 && h.time.pending() == 0, "successful trace retained");
        trace.mark("ui_ready", "");
        h.time.advance(250);
        check(events(h.api.delivered).size() == 6, "late UI event forgot confirmed ownership");
        passed("queue and HTTP delays beyond six seconds preserve early events");
    }

    private static void crossTraceIsolation() {
        Harness h = new Harness();
        TripTrace waiting = h.trace(), ready = h.trace();
        waiting.mark("worker_queued", "");
        h.response(ready, 200);
        h.time.advance(7_000);
        check(h.api.attempts.size() == 1, "waiting trace sent alongside ready trace");
        for (JSONObject event : events(h.api.delivered))
            check(ready.id.equals(event.getString("trace_id")), "unconfirmed event leaked");
        check(h.reporter.bufferedEvents() == 2, "waiting trace discarded");
        h.response(waiting, 200);
        h.time.advance(250);
        check(h.api.delivered.size() == 2 && h.api.delivered.get(1).length() == 3, "waiting trace did not recover");
        isolated(h.api.attempts);
        passed("ready and unconfirmed traces never share a telemetry request");
    }

    private static void rejectedTraceDoesNotPoisonAnother() {
        Harness h = new Harness();
        TripTrace denied = h.trace(), good = h.trace();
        h.api.onSend = batch -> {
            if (denied.id.equals(batch.optJSONObject(0).getString("trace_id"))) throw new Exception("403");
        };
        h.response(denied, 403);
        h.response(good, 200);
        h.time.advance(500);
        check(h.api.delivered.size() == 1, "denied trace blocked ready trace during retry delay");
        check(good.id.equals(h.api.delivered.get(0).optJSONObject(0).getString("trace_id")), "wrong trace delivered");
        h.time.advance(10_000);
        check(h.api.attempts.size() == 5, "expected four denied attempts plus one successful attempt");
        check(h.reporter.bufferedEvents() == 0 && h.time.pending() == 0, "failed trace retained after retry limit");
        Set<String> initialIds = new HashSet<>();
        JSONArray initial = h.api.attempts.get(0);
        for (int i = 0; i < initial.length(); i++) initialIds.add(initial.optJSONObject(i).getString("event_id"));
        for (JSONArray batch : h.api.attempts)
            if (denied.id.equals(batch.optJSONObject(0).getString("trace_id")))
                for (int i = 0; i < batch.length(); i++)
                    check(initialIds.contains(batch.optJSONObject(i).getString("event_id")), "retry changed event identity");
        isolated(h.api.attempts);
        passed("non-2xx response releases only its trace; rejection has four isolated attempts with stable IDs");
    }

    private static void cancellationAndExpiry() {
        Harness h = new Harness();
        TripTrace cancelled = h.trace();
        cancelled.mark("worker_queued", "");
        cancelled.mark("request_cancelled", "activity stopped");
        check(h.reporter.bufferedEvents() == 0 && h.time.pending() == 0, "cancelled unconfirmed trace retained");
        TripTrace failed = h.trace();
        failed.mark("http_failed", "IOException");
        failed.mark("request_failed", "IOException");
        h.time.advance(TEN_MINUTES - 1);
        check(h.reporter.bufferedEvents() == 3 && h.api.attempts.isEmpty(), "unknown failed trace was sent or prematurely expired");
        h.time.advance(1);
        check(h.reporter.bufferedEvents() == 0 && h.time.pending() == 0, "unknown failure never expired");
        TripTrace confirmed = h.trace();
        h.response(confirmed, 200);
        confirmed.mark("request_cancelled", "callback cancelled");
        h.time.advance(250);
        check(events(h.api.delivered).size() == 3, "post-response cancellation lost authorized markers");
        passed("pre-HTTP cancellation drops pending events; unknown failures expire; confirmed cancellation delivers");
    }

    private static void invalidHttpStatus() {
        Harness h = new Harness();
        TripTrace trace = h.trace();
        h.response(trace, -1);
        h.time.advance(7_000);
        check(h.api.attempts.isEmpty(), "invalid HTTP status established ownership");
        h.response(trace, 500);
        h.time.advance(250);
        ArrayList<JSONObject> delivered = events(h.api.delivered);
        check(delivered.size() == 3 && !delivered.get(1).has("status_code"), "invalid status emitted or markers lost");
        passed("only a valid HTTP response releases events; status -1 omitted");
    }

    private static void capacityIncludesDelivery() {
        Harness h = new Harness();
        TripTrace trace = h.trace();
        for (int i = 0; i < 48; i++) trace.mark("worker_queued", "initial " + i);
        h.response(trace, 200);
        AtomicReference<Throwable> producerError = new AtomicReference<>();
        CountDownLatch producerDone = new CountDownLatch(1);
        h.api.onSend = batch -> {
            check(batch.length() == 50, "expected full in-flight batch");
            h.api.onSend = null;
            Thread producer = new Thread(() -> {
                try {
                    TripTrace waiting = h.trace();
                    for (int i = 0; i < 1_000; i++) {
                        waiting.mark("worker_queued", "overflow " + i);
                        check(h.reporter.bufferedEvents() <= 512, "capacity exceeded with delivery in flight");
                    }
                } catch (Throwable failure) { producerError.set(failure); }
                finally { producerDone.countDown(); }
            });
            producer.start();
            check(producerDone.await(2, TimeUnit.SECONDS), "HTTP delivery holds reporter lock and blocks producer/UI");
            if (producerError.get() != null) throw new AssertionError(producerError.get());
            check(h.reporter.bufferedEvents() == 512, "in-flight events not included in bound");
            throw new Exception("retry the full batch");
        };
        h.time.advance(250);
        check(h.reporter.bufferedEvents() == 512, "requeue exceeded capacity or dropped in-flight batch");
        h.time.advance(2_000);
        check(h.api.delivered.size() == 1 && h.api.delivered.get(0).length() == 50, "retry batch lost under pressure");
        check(h.reporter.bufferedEvents() == 462, "oldest waiting events not evicted to include in-flight capacity");
        h.time.advance(TEN_MINUTES);
        check(h.reporter.bufferedEvents() == 0 && h.time.pending() == 0, "overflow waiting traces leaked");
        isolated(h.api.attempts);
        passed("512-event limit includes in-flight delivery and retry; producer never waits for HTTP");
    }

    private static void oldReadyEventsExpire() {
        Harness h = new Harness();
        TripTrace trace = h.trace();
        h.response(trace, 200);
        h.api.onSend = batch -> {
            h.time.now += TEN_MINUTES;
            throw new Exception("delivery stalled");
        };
        h.time.advance(250);
        check(h.api.attempts.size() == 1 && h.reporter.bufferedEvents() == 0 && h.time.pending() == 0,
                "ready events retained beyond maximum age after blocked delivery");
        passed("old ready events expire even when delivery stalls");
    }

    public static void main(String[] args) throws Exception {
        resolvedOrderBindsOnlyOnce();
        delayedWorker();
        crossTraceIsolation();
        rejectedTraceDoesNotPoisonAnother();
        cancellationAndExpiry();
        invalidHttpStatus();
        capacityIncludesDelivery();
        oldReadyEventsExpire();
        System.out.println("TripTrace reporter: " + passed + " tests passed");
    }

    private static void resolvedOrderBindsOnlyOnce() {
        Harness h = new Harness();
        TripTrace trace = new TripTrace("run", "", "voice_command", h.reporter);
        trace.bindOrder(null); trace.bindOrder("null"); trace.bindOrder(" ");
        check(trace.orderId.isEmpty(), "Unknown target became a fabricated order ID");
        h.response(trace, 200);
        h.time.advance(250);
        check(h.api.delivered.isEmpty() && h.reporter.bufferedEvents() == 0, "Unresolved order leaked into strict telemetry API");
        trace.bindOrder("recorded-42");
        trace.mark("response_shown", "");
        trace.bindOrder("recorded-43");
        check("recorded-42".equals(trace.orderId), "Later callback rebound trace to another order");
        h.time.advance(250);
        JSONArray events = h.api.delivered.get(0);
        check("recorded-42".equals(events.optJSONObject(0).getString("order_id")), "Early request event did not receive the authoritative target");
        check("recorded-42".equals(events.optJSONObject(events.length() - 1).getString("order_id")),
                "Rendered response did not bind the exact resolved order");
        passed("unresolved command events wait locally, then bind once to the authoritative order");
    }
}
