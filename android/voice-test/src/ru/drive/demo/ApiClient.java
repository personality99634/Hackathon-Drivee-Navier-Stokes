package ru.drive.demo;
import android.media.AudioRecord;
import org.json.JSONObject;
import java.io.IOException;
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
        volatile boolean blockStart, holdUpload;
        volatile String command = "";
        volatile double remaining = 20;
        final AtomicInteger starts = new AtomicInteger(), ended = new AtomicInteger();
        final ConcurrentHashMap<String, String> sessions = new ConcurrentHashMap<>();
        final ConcurrentLinkedQueue<Chunk> chunks = new ConcurrentLinkedQueue<>();
    }
    private final Backend backend;
    private volatile boolean closed;
    ApiClient(Backend backend) { this.backend = backend; }
    ApiClient fork() { return new ApiClient(backend); }
    void close() { closed = true; }
    JSONObject startVoice() throws Exception { return startVoice(null); }
    JSONObject startVoice(String offer) throws Exception {
        if (AudioRecord.live.get() == 0 || AudioRecord.starts.get() == 0) throw new AssertionError("HTTP started before microphone");
        String id = "session-" + backend.starts.incrementAndGet();
        while (backend.blockStart && !closed) Thread.sleep(5);
        if (closed) throw new IOException("Closed");
        backend.sessions.put(id, offer == null ? "wake" : offer);
        return new JSONObject().put("session_id", id).put("remaining_seconds", backend.remaining)
                .put("state", offer == null ? "waiting_wake" : "listening_command");
    }
    JSONObject voiceChunk(String id, int sequence, byte[] pcm, int timeout) throws Exception {
        backend.chunks.add(new Chunk(backend.sessions.get(id), pcm.clone(), sequence));
        while (backend.holdUpload) Thread.sleep(5);
        // Intentionally allow a stale success after close, like an already received HTTP response.
        return new JSONObject().put("next_sequence", sequence + 1).put("command", backend.command)
                .put("state", "listening_command");
    }
    void endVoice(String id) { backend.ended.incrementAndGet(); }
}
