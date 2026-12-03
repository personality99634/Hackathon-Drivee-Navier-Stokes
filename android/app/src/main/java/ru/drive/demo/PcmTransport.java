package ru.drive.demo;

import java.io.IOException;
import java.io.InterruptedIOException;
import java.net.ProtocolException;
import java.net.SocketTimeoutException;
import java.util.ArrayDeque;
import javax.net.ssl.SSLException;

/** Ordered PCM jitter buffer and one idempotent upload retry; independent of Android. */
final class PcmTransport {
    static final int FRAME_BYTES = 6400; // 200 ms of PCM16 mono at 16 kHz.
    static final int MAX_CHUNK_BYTES = 64000;
    static final int MAX_BUFFER_BYTES = 320000; // At most ten seconds, including the request in flight.
    static final long MAX_AGE_MS = 10000;
    static final long DELAY_HINT_MS = 1500;

    interface Clock { long now(); }
    interface Sender<T> { T send(int sequence, byte[] pcm, int timeoutMs) throws Exception; }
    interface RetryPolicy { boolean retryable(Exception error); }
    // delayed describes PCM age or retry, not its cause: session setup, server work,
    // and transport can all hold the same FIFO. The caller has response timing.
    interface Observer { void sending(boolean delayed, boolean retrying); }

    static final class Batch {
        final int sequence;
        final byte[] pcm;
        final long capturedAt;
        Batch(int sequence, byte[] pcm, long capturedAt) {
            this.sequence = sequence; this.pcm = pcm; this.capturedAt = capturedAt;
        }
    }
    static final class StalledException extends IOException {
        StalledException() { super("Передача голоса задержалась. Повторите запрос."); }
    }
    static final class ExpiredException extends IOException {
        ExpiredException() { super("Время ответа на смарт-уведомление истекло"); }
    }
    private static final class Frame {
        final byte[] pcm;
        final long capturedAt;
        Frame(byte[] pcm, long capturedAt) { this.pcm = pcm; this.capturedAt = capturedAt; }
    }

    private final Clock clock;
    private final ArrayDeque<Frame> frames = new ArrayDeque<>();
    private Batch inFlight;
    private int pendingBytes, sequence;
    private boolean cancelled;

    PcmTransport(Clock clock) { this.clock = clock; }

    /** The capture worker transfers ownership of pcm and never modifies it afterwards. */
    synchronized void enqueue(byte[] pcm, long capturedAt) throws IOException {
        checkOpen();
        checkAge(oldestCapturedAt(capturedAt));
        if (pcm == null || pcm.length == 0 || pcm.length > MAX_CHUNK_BYTES || pcm.length % 2 != 0)
            throw new IllegalArgumentException("Invalid PCM frame length");
        if (pendingBytes + pcm.length > MAX_BUFFER_BYTES) throw new StalledException();
        frames.addLast(new Frame(pcm, capturedAt));
        pendingBytes += pcm.length;
        notifyAll();
    }

    synchronized Batch poll() throws IOException {
        checkOpen();
        if (inFlight != null) throw new IllegalStateException("Previous PCM batch has not been acknowledged");
        Frame oldest = frames.peekFirst();
        if (oldest == null) return null;
        checkAge(oldest.capturedAt);
        int length = 0;
        for (Frame frame : frames) {
            if (length + frame.pcm.length > MAX_CHUNK_BYTES) break;
            length += frame.pcm.length;
        }
        byte[] pcm = new byte[length];
        int offset = 0;
        while (offset < length) {
            Frame frame = frames.removeFirst();
            System.arraycopy(frame.pcm, 0, pcm, offset, frame.pcm.length);
            offset += frame.pcm.length;
        }
        inFlight = new Batch(sequence, pcm, oldest.capturedAt);
        return inFlight;
    }

    synchronized Batch awaitBatch(long timeoutMs) throws IOException, InterruptedException {
        long until = clock.now() + timeoutMs;
        while (frames.isEmpty()) {
            checkOpen();
            long remaining = until - clock.now();
            if (remaining <= 0) return null;
            wait(remaining);
        }
        return poll(); // Merge only already captured frames; never wait for a larger request.
    }

    <T> T upload(Batch batch, long deadline, Sender<T> sender, RetryPolicy retryPolicy, Observer observer) throws Exception {
        for (int attempt = 0; attempt < 2; attempt++) {
            int timeout = checkBatch(batch, deadline);
            observer.sending(clock.now() - batch.capturedAt >= DELAY_HINT_MS || attempt > 0, attempt > 0);
            timeout = checkBatch(batch, deadline);
            try {
                T result = sender.send(batch.sequence, batch.pcm, timeout);
                synchronized (this) {
                    checkBatch(batch, deadline); // Late responses must never become driver actions.
                    pendingBytes -= batch.pcm.length;
                    inFlight = null;
                    sequence++;
                }
                return result;
            } catch (Exception error) {
                checkBatch(batch, deadline);
                if (attempt > 0 || !retryPolicy.retryable(error)) throw error;
                // Preserve the exact session/sequence/PCM identity after an uncertain response.
            }
        }
        throw new IllegalStateException("PCM retry exhausted");
    }

    private synchronized int checkBatch(Batch batch, long deadline) throws IOException {
        checkOpen();
        if (inFlight != batch) throw new IllegalStateException("PCM batch is not pending");
        long now = clock.now();
        if (now >= deadline) throw new ExpiredException();
        checkAge(batch.capturedAt);
        return (int)Math.max(1, Math.min(8000, Math.min(deadline - now, MAX_AGE_MS - (now - batch.capturedAt))));
    }
    private void checkOpen() throws InterruptedIOException {
        if (cancelled || Thread.currentThread().isInterrupted()) throw new InterruptedIOException("Передача голоса остановлена");
    }
    private void checkAge(long capturedAt) throws StalledException {
        if (clock.now() - capturedAt >= MAX_AGE_MS) throw new StalledException();
    }
    static boolean retryableFailure(int httpStatus, Exception error) {
        // A decoder 503 closes its server session. Only gateway 502/504 are safe HTTP retries.
        if (httpStatus != 0) return httpStatus == 502 || httpStatus == 504;
        return error instanceof IOException && !(error instanceof ProtocolException)
                && !(error instanceof SSLException) && !(error instanceof StalledException)
                && !(error instanceof ExpiredException)
                && (!(error instanceof InterruptedIOException) || error instanceof SocketTimeoutException);
    }
    private long oldestCapturedAt(long otherwise) {
        return inFlight != null ? inFlight.capturedAt : frames.isEmpty() ? otherwise : frames.peekFirst().capturedAt;
    }
    synchronized int pendingBytes() { return pendingBytes; }
    synchronized boolean cancelled() { return cancelled; }
    synchronized void cancel() {
        cancelled = true; frames.clear(); inFlight = null; pendingBytes = 0; notifyAll();
    }
}
