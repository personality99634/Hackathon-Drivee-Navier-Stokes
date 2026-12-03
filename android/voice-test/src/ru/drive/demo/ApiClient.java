package ru.drive.demo;
import android.media.AudioRecord;
import org.json.JSONObject;
import java.io.IOException;
import java.net.SocketTimeoutException;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.ConcurrentLinkedQueue;
import java.util.concurrent.atomic.AtomicInteger;
final class ApiClient {
    static class ApiException extends IOException { final int status = 503; }
    static final class Chunk {
        final String offer;
        final byte[] pcm;
        final int sequence;
        Chunk(String offer, byte[] pcm, int sequence) { this.offer = offer; this.pcm = pcm; this.sequence = sequence; }
    }
    static final class Backend {
        volatile boolean blockStart, holdUpload, holdRetry, processing;
        volatile int setupTimeout, uploadFailures;
        volatile double serverMs = Double.NaN;
        volatile String command = "";
        volatile double remaining = 30;
        final AtomicInteger starts = new AtomicInteger(), ended = new AtomicInteger(), attempts = new AtomicInteger();
        final ConcurrentHashMap<String, String> sessions = new ConcurrentHashMap<>();
        final ConcurrentLinkedQueue<Chunk> chunks = new ConcurrentLinkedQueue<>();
    }
    private final Backend backend;
    private volatile boolean closed;
    ApiClient(Backend backend) { this.backend = backend; }
    ApiClient fork() { return new ApiClient(backend); }
    void close() { closed = true; }
    JSONObject startVoice() throws Exception { return startVoice(null, 8000); }
    JSONObject startVoice(String offer) throws Exception { return startVoice(offer, 8000); }
    JSONObject startVoice(String offer, int timeout) throws Exception {
        backend.setupTimeout = timeout;
        if (AudioRecord.live.get() == 0 || AudioRecord.starts.get() == 0) throw new AssertionError("HTTP started before microphone");
        String id = "session-" + backend.starts.incrementAndGet();
        while (backend.blockStart && !closed) Thread.sleep(5);
        if (closed) throw new IOException("Closed");
        backend.sessions.put(id, offer == null ? "wake" : offer);
        return new JSONObject().put("session_id", id).put("remaining_seconds", backend.remaining)
                .put("state", offer == null ? "waiting_wake" : "listening_command");
    }
    JSONObject voiceChunk(String id, int sequence, byte[] pcm, int timeout) throws Exception {
        int attempt = backend.attempts.incrementAndGet();
        backend.chunks.add(new Chunk(backend.sessions.get(id), pcm.clone(), sequence));
        while (backend.holdUpload || (backend.holdRetry && attempt == 2)) Thread.sleep(5);
        if (backend.uploadFailures-- > 0) throw new SocketTimeoutException("Response lost");
        // Intentionally allow a stale success after close, like an already received HTTP response.
        JSONObject result = new JSONObject().put("next_sequence", sequence + 1).put("command", backend.command)
                .put("state", "listening_command").put("diagnostics", new JSONObject().put("pending", backend.processing));
        if (!Double.isNaN(backend.serverMs)) result.put("timing", new JSONObject().put("processing_ms", backend.serverMs));
        return result;
    }
    void endVoice(String id) { backend.ended.incrementAndGet(); }
}
