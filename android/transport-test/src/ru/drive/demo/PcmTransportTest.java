package ru.drive.demo;

import java.io.IOException;
import java.io.InterruptedIOException;
import java.net.ProtocolException;
import java.net.SocketTimeoutException;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.List;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicReference;
import javax.net.ssl.SSLException;

/** Deterministic regression checks against the app's actual transport class. */
public final class PcmTransportTest {
    private interface Check { void run() throws Exception; }
    private static final class FakeClock implements PcmTransport.Clock {
        volatile long value;
        FakeClock(long value) { this.value = value; }
        public long now() { return value; }
    }
    private static final PcmTransport.Observer QUIET = (delayed, retrying) -> { };
    private static final PcmTransport.RetryPolicy RETRY_IO = error -> error instanceof IOException;
    private static final PcmTransport.RetryPolicy NO_RETRY = error -> false;
    private static int passed;

    public static void main(String[] args) throws Exception {
        test("fast link sends captured PCM immediately", PcmTransportTest::fastLink);
        test("FIFO coalescing and one in-flight batch", PcmTransportTest::coalescing);
        test("200 ms capture with 0.8-1.2 s RTT and 3 s jitter", PcmTransportTest::slowLink);
        test("serial uploads survive one-second final recognition with capture backlog", PcmTransportTest::finalProcessing);
        test("backlog counts both queue and in-flight bytes", PcmTransportTest::bufferBound);
        test("oldest PCM expires after ten seconds", PcmTransportTest::oldestAge);
        test("late response cannot acknowledge stale PCM", PcmTransportTest::stalledResponse);
        test("retry preserves sequence and payload identity", PcmTransportTest::retryIdentity);
        test("retry is attempted at most once", PcmTransportTest::retryLimit);
        test("non-retryable failures are not retried", PcmTransportTest::nonRetryable);
        test("production retry policy distinguishes transient and terminal failures", PcmTransportTest::productionRetryPolicy);
        test("cancellation before upload sends nothing", PcmTransportTest::cancelBefore);
        test("cancellation during send blocks retry", PcmTransportTest::cancelDuringSend);
        test("cancellation in retry policy blocks retry", PcmTransportTest::cancelInPolicy);
        test("cancellation in observer blocks send", PcmTransportTest::cancelInObserver);
        test("smart reply deadline blocks new and late responses", PcmTransportTest::smartDeadline);
        test("smart reply deadline also blocks retry", PcmTransportTest::deadlineBeforeRetry);
        test("request timeout respects remaining PCM age", PcmTransportTest::boundedTimeout);
        test("cancel wakes a waiting upload worker", PcmTransportTest::cancelWaitingWorker);
        System.out.println("PASS: " + passed + " PCM transport tests");
    }

    private static void test(String name, Check check) throws Exception {
        check.run();
        passed++;
        System.out.println("PASS " + name);
    }

    private static void require(boolean condition, String message) {
        if (!condition) throw new AssertionError(message);
    }

    private static <T extends Throwable> T expect(Class<T> type, Check check) throws Exception {
        try {
            check.run();
        } catch (Throwable failure) {
            if (type.isInstance(failure)) return type.cast(failure);
            throw new AssertionError("Expected " + type.getSimpleName() + ", got " + failure, failure);
        }
        throw new AssertionError("Expected " + type.getSimpleName());
    }

    private static byte[] frame(int number) {
        byte[] pcm = new byte[PcmTransport.FRAME_BYTES];
        Arrays.fill(pcm, (byte) number);
        return pcm;
    }

    private static void acknowledge(PcmTransport transport, PcmTransport.Batch batch) throws Exception {
        String response = transport.upload(batch, Long.MAX_VALUE, (sequence, pcm, timeout) -> "ok", NO_RETRY, QUIET);
        require("ok".equals(response), "Successful response was changed");
    }

    private static void fastLink() throws Exception {
        FakeClock clock = new FakeClock(100);
        PcmTransport transport = new PcmTransport(clock);
        require(transport.poll() == null, "Empty queue produced PCM");
        for (int index = 0; index < 8; index++) {
            clock.value = 100 + index * 200;
            transport.enqueue(frame(index), clock.now());
            long before = System.nanoTime();
            PcmTransport.Batch batch = transport.awaitBatch(5000);
            require(System.nanoTime() - before < TimeUnit.SECONDS.toNanos(1), "Ready PCM waited for an extra batching window");
            require(batch.sequence == index && batch.pcm.length == 6400, "Fast link changed the 200 ms packet size or sequence");
            require(batch.capturedAt == clock.now(), "Capture timestamp changed");
            final int expected = index;
            transport.upload(batch, Long.MAX_VALUE, (sequence, pcm, timeout) -> {
                require(sequence == expected && (pcm[0] & 255) == expected, "Fast link reordered audio");
                return null;
            }, NO_RETRY, (delayed, retrying) -> require(!delayed && !retrying, "Fast link was marked delayed"));
            require(transport.pendingBytes() == 0, "Acknowledged audio remains queued");
        }
    }

    private static void coalescing() throws Exception {
        FakeClock clock = new FakeClock(0);
        PcmTransport transport = new PcmTransport(clock);
        for (int index = 0; index < 12; index++) transport.enqueue(frame(index), 0);
        PcmTransport.Batch first = transport.poll();
        require(first.sequence == 0 && first.pcm.length == 64000, "Backlog was not coalesced to the maximum chunk");
        require(transport.pendingBytes() == 76800, "Dequeue incorrectly released unacknowledged bytes");
        expect(IllegalStateException.class, transport::poll);
        for (int index = 0; index < 10; index++) require((first.pcm[index * 6400] & 255) == index, "Ten-frame merged PCM order changed");
        acknowledge(transport, first);
        PcmTransport.Batch second = transport.poll();
        require(second.sequence == 1 && second.pcm.length == 12800, "Remainder was dropped or sequence skipped");
        require(second.pcm[0] == 10 && second.pcm[6400] == 11, "Remainder order changed");
        acknowledge(transport, second);
        require(transport.pendingBytes() == 0 && transport.poll() == null, "Coalescing left duplicate audio");
    }

    private static final class Producer {
        final FakeClock clock;
        final PcmTransport transport;
        final int total;
        int produced, peakBytes;
        Producer(FakeClock clock, PcmTransport transport, int total) {
            this.clock = clock; this.transport = transport; this.total = total;
        }
        void until(long end) throws IOException {
            while (produced < total && produced * 200L <= end) {
                clock.value = produced * 200L;
                transport.enqueue(frame(produced), clock.now());
                produced++;
                peakBytes = Math.max(peakBytes, transport.pendingBytes());
            }
            clock.value = end;
        }
    }

    private static void slowLink() throws Exception {
        simulateLink(false);
    }

    private static void finalProcessing() throws Exception {
        simulateLink(true);
    }

    private static void simulateLink(boolean finalRecognition) throws Exception {
        FakeClock clock = new FakeClock(0);
        PcmTransport transport = new PcmTransport(clock);
        Producer producer = new Producer(clock, transport, 150);
        producer.until(0);
        List<Integer> received = new ArrayList<>();
        int[] calls = {0}, maxChunk = {0}, delayHints = {0}, finalResponses = {0};
        long[] rtt = {800, 1200, 1000};
        while (producer.produced < producer.total || transport.pendingBytes() > 0) {
            if (transport.pendingBytes() == 0) producer.until(producer.produced * 200L);
            PcmTransport.Batch batch = transport.poll();
            String result = transport.upload(batch, Long.MAX_VALUE, (sequence, pcm, timeout) -> {
                require(sequence == calls[0], "Network sequence skipped or duplicated");
                require(pcm.length <= 64000 && pcm.length % 6400 == 0, "PCM chunk exceeded protocol limit");
                maxChunk[0] = Math.max(maxChunk[0], pcm.length);
                for (int offset = 0; offset < pcm.length; offset += 6400) {
                    int id = pcm[offset] & 255;
                    for (int byteIndex = offset; byteIndex < offset + 6400; byteIndex++)
                        require((pcm[byteIndex] & 255) == id, "Frame contents were corrupted");
                    received.add(id);
                }
                long duration = rtt[calls[0] % rtt.length] + (calls[0] == 7 ? 3000 : 0);
                // Final recognition follows the jitter burst while capture remains active.
                boolean finalizing = finalRecognition && calls[0] == 8;
                if (finalizing) {
                    require(transport.pendingBytes() > pcm.length, "Final recognition did not exercise a queued backlog");
                    duration += 1000;
                }
                require(timeout >= duration, "Request timeout prematurely interrupts RTT or final recognition");
                require(timeout <= 8000, "Network timeout exceeded its existing upper bound");
                int pendingBefore = transport.pendingBytes(), producedBefore = producer.produced;
                calls[0]++;
                producer.until(clock.now() + duration);
                require(transport.pendingBytes() == pendingBefore + (producer.produced - producedBefore) * 6400,
                        "Capture or in-flight bytes vanished before the response");
                expect(IllegalStateException.class, transport::poll);
                return finalizing ? "recognized" : null;
            }, NO_RETRY, (delayed, retrying) -> {
                require(!retrying, "Successful connection retried");
                if (delayed) delayHints[0]++;
            });
            if (result != null) {
                require("recognized".equals(result), "Final response was changed");
                finalResponses[0]++;
            }
        }
        require(received.size() == 150, "Slow connection lost or duplicated captured frames");
        for (int index = 0; index < received.size(); index++) require(received.get(index) == index, "Slow connection reordered frames");
        require(maxChunk[0] == 64000, "Three-second jitter was not drained using larger requests");
        require(producer.peakBytes <= 320000, "Backlog grew beyond ten-second capacity");
        require(delayHints[0] > 0, "Buffered delay was not reported");
        require(transport.pendingBytes() == 0, "Completed simulation left pending bytes");
        require(finalResponses[0] == (finalRecognition ? 1 : 0), "Final response was lost or duplicated");
    }

    private static void bufferBound() throws Exception {
        FakeClock clock = new FakeClock(0);
        PcmTransport transport = new PcmTransport(clock);
        for (int index = 0; index < 50; index++) transport.enqueue(frame(index), 0);
        PcmTransport.Batch batch = transport.poll();
        require(transport.pendingBytes() == 320000, "In-flight bytes vanished from capacity");
        expect(PcmTransport.StalledException.class, () -> transport.enqueue(frame(50), 0));
        require(transport.pendingBytes() == 320000, "Rejected audio changed capacity");
        acknowledge(transport, batch);
        require(transport.pendingBytes() == 256000, "ACK released wrong byte count");
        transport.cancel();
        require(transport.pendingBytes() == 0, "Cancel kept buffered PCM");
    }

    private static void oldestAge() throws Exception {
        FakeClock clock = new FakeClock(0);
        PcmTransport transport = new PcmTransport(clock);
        transport.enqueue(frame(0), 0);
        clock.value = 10000;
        expect(PcmTransport.StalledException.class, transport::poll);
        expect(PcmTransport.StalledException.class, () -> transport.enqueue(frame(1), clock.now()));
        require(transport.pendingBytes() == 6400, "Expired enqueue silently discarded old audio");
    }

    private static void stalledResponse() throws Exception {
        FakeClock clock = new FakeClock(0);
        PcmTransport transport = new PcmTransport(clock);
        transport.enqueue(frame(0), 0);
        PcmTransport.Batch batch = transport.poll();
        int[] calls = {0};
        expect(PcmTransport.StalledException.class, () -> transport.upload(batch, Long.MAX_VALUE, (sequence, pcm, timeout) -> {
            calls[0]++; clock.value = 10001; return "late";
        }, RETRY_IO, QUIET));
        require(calls[0] == 1 && transport.pendingBytes() == 6400, "Stale response was acknowledged or retried");
    }

    private static void retryIdentity() throws Exception {
        FakeClock clock = new FakeClock(0);
        PcmTransport transport = new PcmTransport(clock);
        transport.enqueue(frame(7), 0);
        PcmTransport.Batch batch = transport.poll();
        int[] calls = {0}, observations = {0};
        String answer = transport.upload(batch, Long.MAX_VALUE, (sequence, pcm, timeout) -> {
            require(sequence == 0 && pcm == batch.pcm, "Retry changed sequence or byte-array identity");
            calls[0]++;
            if (calls[0] == 1) { clock.value = 800; throw new IOException("uncertain response"); }
            clock.value = 1600;
            return "once";
        }, RETRY_IO, (delayed, retrying) -> {
            require(retrying == (observations[0] == 1), "Retry observer flag does not match attempt");
            observations[0]++;
        });
        require("once".equals(answer) && calls[0] == 2 && observations[0] == 2, "Single retry did not finish once");
        require(transport.pendingBytes() == 0, "Successful retry retained in-flight bytes");
        transport.enqueue(frame(8), clock.now());
        require(transport.poll().sequence == 1, "Retry advanced sequence more than once");
    }

    private static void retryLimit() throws Exception {
        FakeClock clock = new FakeClock(0);
        PcmTransport transport = new PcmTransport(clock);
        transport.enqueue(frame(1), 0);
        PcmTransport.Batch batch = transport.poll();
        int[] calls = {0};
        IOException failure = new IOException("offline");
        IOException actual = expect(IOException.class, () -> transport.upload(batch, Long.MAX_VALUE, (sequence, pcm, timeout) -> {
            calls[0]++; require(sequence == batch.sequence && pcm == batch.pcm, "Failed retry changed identity"); throw failure;
        }, RETRY_IO, QUIET));
        require(actual == failure && calls[0] == 2, "Transport did not stop after two total attempts");
    }

    private static void nonRetryable() throws Exception {
        FakeClock clock = new FakeClock(0);
        PcmTransport transport = new PcmTransport(clock);
        transport.enqueue(frame(1), 0);
        PcmTransport.Batch batch = transport.poll();
        int[] calls = {0};
        expect(IOException.class, () -> transport.upload(batch, Long.MAX_VALUE, (sequence, pcm, timeout) -> {
            calls[0]++; throw new IOException("permanent failure");
        }, NO_RETRY, QUIET));
        require(calls[0] == 1, "Permanent failure was retried");
    }

    private static void productionRetryPolicy() {
        require(PcmTransport.retryableFailure(0, new IOException("connection reset")), "Transport IO failure cannot retry");
        require(PcmTransport.retryableFailure(0, new SocketTimeoutException("response uncertain")), "Network timeout cannot retry");
        for (int status : new int[] {502, 504})
            require(PcmTransport.retryableFailure(status, new IOException("gateway")), "Gateway " + status + " cannot retry");
        for (int status : new int[] {401, 409, 422, 503})
            require(!PcmTransport.retryableFailure(status, new IOException("HTTP response")), "Terminal HTTP " + status + " was retryable");
        Exception[] terminal = {
            new ProtocolException("invalid response"), new SSLException("TLS failure"),
            new InterruptedIOException("cancelled"), new PcmTransport.StalledException(),
            new PcmTransport.ExpiredException(), new IllegalStateException("invalid session")
        };
        for (Exception failure : terminal)
            require(!PcmTransport.retryableFailure(0, failure), failure.getClass().getSimpleName() + " was retryable");
        require(!PcmTransport.retryableFailure(0, null), "Missing failure was retryable");
    }

    private static void cancelBefore() throws Exception {
        FakeClock clock = new FakeClock(0);
        PcmTransport transport = new PcmTransport(clock);
        transport.enqueue(frame(1), 0);
        PcmTransport.Batch batch = transport.poll();
        transport.cancel();
        int[] calls = {0};
        expect(InterruptedIOException.class, () -> transport.upload(batch, Long.MAX_VALUE, (sequence, pcm, timeout) -> {
            calls[0]++; return null;
        }, RETRY_IO, QUIET));
        expect(InterruptedIOException.class, () -> transport.enqueue(frame(2), 0));
        expect(InterruptedIOException.class, transport::poll);
        require(calls[0] == 0 && transport.pendingBytes() == 0, "Cancelled session sent or retained audio");
    }

    private static void cancelDuringSend() throws Exception {
        FakeClock clock = new FakeClock(0);
        PcmTransport transport = new PcmTransport(clock);
        transport.enqueue(frame(1), 0);
        PcmTransport.Batch batch = transport.poll();
        int[] calls = {0};
        expect(InterruptedIOException.class, () -> transport.upload(batch, Long.MAX_VALUE, (sequence, pcm, timeout) -> {
            calls[0]++; transport.cancel(); throw new IOException("connection closed by cancellation");
        }, RETRY_IO, QUIET));
        require(calls[0] == 1 && transport.pendingBytes() == 0, "Cancel during send allowed another attempt");
    }

    private static void cancelInPolicy() throws Exception {
        FakeClock clock = new FakeClock(0);
        PcmTransport transport = new PcmTransport(clock);
        transport.enqueue(frame(1), 0);
        PcmTransport.Batch batch = transport.poll();
        int[] calls = {0};
        expect(InterruptedIOException.class, () -> transport.upload(batch, Long.MAX_VALUE, (sequence, pcm, timeout) -> {
            calls[0]++; throw new IOException("retryable");
        }, error -> { transport.cancel(); return true; }, QUIET));
        require(calls[0] == 1, "Cancellation between attempts did not block retry");
    }

    private static void cancelInObserver() throws Exception {
        FakeClock clock = new FakeClock(0);
        PcmTransport transport = new PcmTransport(clock);
        transport.enqueue(frame(1), 0);
        PcmTransport.Batch batch = transport.poll();
        int[] calls = {0};
        expect(InterruptedIOException.class, () -> transport.upload(batch, Long.MAX_VALUE, (sequence, pcm, timeout) -> {
            calls[0]++; return null;
        }, RETRY_IO, (delayed, retrying) -> transport.cancel()));
        require(calls[0] == 0, "Cancelled observer still sent PCM");
    }

    private static void smartDeadline() throws Exception {
        FakeClock clock = new FakeClock(19500);
        PcmTransport transport = new PcmTransport(clock);
        transport.enqueue(frame(1), clock.now());
        PcmTransport.Batch batch = transport.poll();
        int[] calls = {0};
        expect(PcmTransport.ExpiredException.class, () -> transport.upload(batch, 20000, (sequence, pcm, timeout) -> {
            calls[0]++; require(timeout > 0 && timeout <= 500, "Request timeout exceeds smart reply deadline");
            clock.value = 20001; return "accept";
        }, RETRY_IO, QUIET));
        require(calls[0] == 1 && transport.pendingBytes() == 6400, "Expired smart action was acknowledged");
        expect(PcmTransport.ExpiredException.class, () -> transport.upload(batch, 20000, (sequence, pcm, timeout) -> {
            calls[0]++; return "accept";
        }, RETRY_IO, QUIET));
        require(calls[0] == 1, "Expired smart session sent more PCM");
    }

    private static void deadlineBeforeRetry() throws Exception {
        FakeClock clock = new FakeClock(19500);
        PcmTransport transport = new PcmTransport(clock);
        transport.enqueue(frame(1), clock.now());
        PcmTransport.Batch batch = transport.poll();
        int[] calls = {0};
        expect(PcmTransport.ExpiredException.class, () -> transport.upload(batch, 20000, (sequence, pcm, timeout) -> {
            calls[0]++; clock.value = 20000; throw new IOException("response lost at deadline");
        }, RETRY_IO, QUIET));
        require(calls[0] == 1, "Retry exceeded the smart reply deadline");
    }

    private static void boundedTimeout() throws Exception {
        FakeClock clock = new FakeClock(0);
        PcmTransport transport = new PcmTransport(clock);
        transport.enqueue(frame(1), 0);
        clock.value = 9700;
        PcmTransport.Batch batch = transport.poll();
        transport.upload(batch, Long.MAX_VALUE, (sequence, pcm, timeout) -> {
            require(timeout > 0 && timeout <= 300, "Network timeout can exceed ten-second oldest-frame age");
            return null;
        }, NO_RETRY, QUIET);
    }

    private static void cancelWaitingWorker() throws Exception {
        PcmTransport transport = new PcmTransport(new FakeClock(0));
        CountDownLatch entered = new CountDownLatch(1);
        AtomicReference<Throwable> result = new AtomicReference<>();
        Thread worker = new Thread(() -> {
            entered.countDown();
            try {
                transport.awaitBatch(5000);
                result.set(new AssertionError("Cancelled wait returned successfully"));
            } catch (Throwable failure) { result.set(failure); }
        }, "transport-cancel-test");
        worker.setDaemon(true);
        worker.start();
        require(entered.await(1, TimeUnit.SECONDS), "Waiting worker did not start");
        transport.cancel();
        worker.join(1000);
        require(!worker.isAlive(), "Cancel did not wake waiting upload worker");
        require(result.get() instanceof InterruptedIOException, "Waiting worker did not observe cancellation");
    }
}
