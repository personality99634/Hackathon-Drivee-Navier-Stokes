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
        final double captureEpoch, uncertainty;
        Chunk(String offer, byte[] pcm, int sequence, double captureEpoch, double uncertainty) {
            this.offer = offer; this.pcm = pcm; this.sequence = sequence; this.captureEpoch = captureEpoch; this.uncertainty = uncertainty;
        }
    }
    static final class Backend {
        volatile boolean blockStart, holdUpload, holdRetry, processing;
        volatile boolean recordedAllowed = true, holdAudio, holdSpeechAck, holdFinishAck;
        volatile int finishAckFailures;
        volatile double finishReplyDeadline = Double.NaN;
        final ConcurrentHashMap<String, JSONObject> finishReceipts = new ConcurrentHashMap<>();
        final ConcurrentLinkedQueue<String> recordedPaths = new ConcurrentLinkedQueue<>();
        final ConcurrentLinkedQueue<JSONObject> recordedBodies = new ConcurrentLinkedQueue<>();
        volatile int setupTimeout, uploadFailures;
        volatile int cleanupFailures;
        volatile double serverMs = Double.NaN;
        volatile String command = "";
        volatile String heard = "", reason = "";
        volatile String state = "listening_command";
        volatile Boolean wakeConfirmed = null, wakeProvisional = null;
        volatile double remaining = 30;
        final AtomicInteger starts = new AtomicInteger(), ended = new AtomicInteger(), attempts = new AtomicInteger();
        final ConcurrentHashMap<String, String> sessions = new ConcurrentHashMap<>();
        final java.util.Set<String> activeSessions = ConcurrentHashMap.newKeySet();
        final ConcurrentLinkedQueue<String> closedSessions = new ConcurrentLinkedQueue<>();
        final ConcurrentLinkedQueue<Chunk> chunks = new ConcurrentLinkedQueue<>();
    }
    private final Backend backend;
    private volatile boolean closed;
    ApiClient(Backend backend) { this.backend = backend; }
    ApiClient fork() { return new ApiClient(backend); }
    double serverEpochAt(long elapsed) { return 1800000000000.0 + elapsed; }
    double clockUncertainty() { return 25; }
    double serverNow() { return serverEpochAt(android.os.SystemClock.elapsedRealtime()); }
    byte[] recordedAudio(String id) throws Exception {
        backend.recordedPaths.add("audio");
        while (backend.holdAudio) Thread.sleep(5);
        return new byte[]{1, 2, 3, 4};
    }
    JSONObject post(String path, JSONObject body) throws Exception {
        backend.recordedPaths.add(path); backend.recordedBodies.add(body);
        if (path.endsWith("speech-start")) while (backend.holdSpeechAck) Thread.sleep(5);
        if (path.endsWith("speech-finish")) {
            JSONObject receipt = backend.finishReceipts.computeIfAbsent(body.optString("utterance_id"), id ->
                    new JSONObject().put("ok", true).put("server_epoch_ms", serverNow())
                            .put("reply_deadline_epoch_ms", Double.isNaN(backend.finishReplyDeadline)
                                    ? serverNow()+8000 : backend.finishReplyDeadline));
            while (backend.holdFinishAck) Thread.sleep(5);
            if (backend.finishAckFailures-- > 0) throw new SocketTimeoutException("Finish receipt lost");
            return receipt;
        }
        return new JSONObject().put("allowed", backend.recordedAllowed);
    }
    void close() { closed = true; }
    JSONObject startVoice() throws Exception { return startVoice(null, 8000); }
    JSONObject startVoice(String offer) throws Exception { return startVoice(offer, 8000); }
    JSONObject startVoice(String offer, int timeout) throws Exception {
        return startVoice(offer, timeout, null);
    }
    JSONObject startVoice(String offer, int timeout, String clientSessionId) throws Exception {
        backend.setupTimeout = timeout;
        if (AudioRecord.live.get() == 0 || AudioRecord.starts.get() == 0) throw new AssertionError("HTTP started before microphone");
        int ordinal = backend.starts.incrementAndGet();
        String id = clientSessionId == null ? "session-" + ordinal : clientSessionId;
        // The server can publish a session before the client receives its response.
        backend.sessions.put(id, offer == null ? "wake" : offer);
        backend.activeSessions.add(id);
        while (backend.blockStart && !closed) Thread.sleep(5);
        if (closed) throw new IOException("Closed");
        return new JSONObject().put("session_id", id).put("remaining_seconds", backend.remaining)
                .put("state", offer == null ? "waiting_wake" : "listening_command");
    }
    JSONObject voiceChunk(String id, int sequence, byte[] pcm, int timeout) throws Exception {
        return voiceChunk(id, sequence, pcm, timeout, Double.NaN, Double.NaN);
    }
    JSONObject voiceChunk(String id, int sequence, byte[] pcm, int timeout, double captureEpoch, double uncertainty) throws Exception {
        int attempt = backend.attempts.incrementAndGet();
        backend.chunks.add(new Chunk(backend.sessions.get(id), pcm.clone(), sequence, captureEpoch, uncertainty));
        while (backend.holdUpload || (backend.holdRetry && attempt == 2)) Thread.sleep(5);
        if (backend.uploadFailures-- > 0) throw new SocketTimeoutException("Response lost");
        // Intentionally allow a stale success after close, like an already received HTTP response.
        JSONObject result = new JSONObject().put("next_sequence", sequence + 1).put("command", backend.command)
                .put("heard", backend.heard).put("reason", backend.reason)
                .put("speech_event_id", "event-" + backend.sessions.get(id))
                .put("state", backend.state).put("diagnostics", new JSONObject().put("pending", backend.processing));
        if (backend.wakeConfirmed != null) result.put("wake_confirmed", backend.wakeConfirmed);
        if (backend.wakeProvisional != null) result.put("wake_provisional", backend.wakeProvisional);
        if (!Double.isNaN(backend.serverMs)) result.put("timing", new JSONObject().put("processing_ms", backend.serverMs));
        return result;
    }
    void endVoice(String id) throws IOException {
        backend.ended.incrementAndGet();
        backend.closedSessions.add(id);
        if (backend.cleanupFailures-- > 0) throw new SocketTimeoutException("Cleanup response lost");
        backend.activeSessions.remove(id);
    }
}
