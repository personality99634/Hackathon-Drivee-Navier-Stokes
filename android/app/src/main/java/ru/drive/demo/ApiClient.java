package ru.drive.demo;

import org.json.JSONArray;
import org.json.JSONObject;
import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.io.InterruptedIOException;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URI;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.Set;
import java.util.concurrent.ConcurrentHashMap;

/** Stateless HTTP transport. Called only from the activity's worker executor. */
final class ApiClient {
    static final class ApiException extends Exception {
        final int status;
        ApiException(int status, String message) { super(message); this.status = status; }
    }
    private final String base;
    private final String token;
    private final Set<HttpURLConnection> connections;
    private final TripTrace.Reporter telemetry;
    private final TripTrace trace;
    private volatile boolean closed;

    ApiClient(String base, String token) {
        this.base = base; this.token = token; connections = ConcurrentHashMap.newKeySet();
        trace = null; telemetry = new TripTrace.Reporter(this);
    }
    private ApiClient(ApiClient parent, TripTrace trace) {
        base = parent.base; token = parent.token; connections = parent.connections;
        telemetry = parent.telemetry; this.trace = trace;
    }
    ApiClient traced(TripTrace trace) { return trace == null ? this : new ApiClient(this, trace); }
    TripTrace trace(String run, String order, String operation) {
        if (run.isEmpty() || order.isEmpty() || "null".equals(order)) return null;
        return new TripTrace(run, order, operation, telemetry);
    }
    void telemetry(JSONObject batch) throws Exception {
        request("POST", "/demo/telemetry", batch.toString().getBytes(StandardCharsets.UTF_8), "application/json", 4000);
    }
    void cancelAll() {
        synchronized (connections) {
            for (HttpURLConnection connection : connections) connection.disconnect();
            connections.clear();
        }
    }
    /** Terminal cancellation for a disposable voice fork; the activity's reusable client uses cancelAll(). */
    void close() { synchronized (connections) { closed = true; cancelAll(); } }
    ApiClient fork() { return new ApiClient(base, token); }

    static String normalizedUrl(String value) throws Exception {
        String clean = value.trim().replaceAll("/+$", "");
        URI uri = new URI(clean);
        if ((!"http".equalsIgnoreCase(uri.getScheme()) && !"https".equalsIgnoreCase(uri.getScheme()))
                || uri.getHost() == null || uri.getUserInfo() != null || uri.getQuery() != null || uri.getFragment() != null
                || (uri.getPath() != null && !uri.getPath().isEmpty())) {
            throw new IllegalArgumentException("Укажите адрес сервера: http://192.168.1.10:8000");
        }
        return clean;
    }

    JSONObject get(String path) throws Exception { return json("GET", path, null); }
    JSONObject post(String path, JSONObject body) throws Exception { return json("POST", path, body); }
    JSONObject voiceCommand(JSONObject body) throws Exception {
        // A plan is read-only. Do not retry it automatically against a later UI context.
        return new JSONObject(new String(request("POST", "/demo/voice-command",
                body.toString().getBytes(StandardCharsets.UTF_8), "application/json; charset=utf-8", 8000),
                StandardCharsets.UTF_8));
    }
    private JSONObject json(String method, String path, JSONObject body) throws Exception {
        JSONObject result = new JSONObject(new String(request(method, path, body), StandardCharsets.UTF_8));
        if (trace != null) trace.mark("response_parsed", method + " " + path);
        return result;
    }
    byte[] audio(JSONObject body) throws Exception { return request("POST", "/me/speech", body); }

    JSONObject startVoice() throws Exception { return startVoice(null, 8000); }
    JSONObject startVoice(String offerId) throws Exception { return startVoice(offerId, 8000); }
    JSONObject startVoice(String offerId, int timeout) throws Exception {
        JSONObject body = new JSONObject();
        if (offerId != null) body.put("smart_offer_id", offerId);
        return new JSONObject(new String(request("POST", "/me/voice/sessions",
                body.toString().getBytes(StandardCharsets.UTF_8), "application/json; charset=utf-8", timeout),
                StandardCharsets.UTF_8));
    }
    JSONObject voiceChunk(String session, int sequence, byte[] pcm) throws Exception {
        return voiceChunk(session, sequence, pcm, 8000);
    }
    JSONObject voiceChunk(String session, int sequence, byte[] pcm, int timeout) throws Exception {
        return new JSONObject(new String(request("POST", "/me/voice/sessions/" + session + "/audio?sequence=" + sequence,
                pcm, "application/octet-stream", timeout), StandardCharsets.UTF_8));
    }
    void endVoice(String session) throws Exception {
        request("DELETE", "/me/voice/sessions/" + session, null, null, 3000);
    }

    private byte[] request(String method, String path, JSONObject body) throws Exception {
        return request(method, path, body == null ? null : body.toString().getBytes(StandardCharsets.UTF_8),
                "application/json; charset=utf-8", 90000);
    }
    private byte[] request(String method, String path, byte[] bytes, String contentType, int timeout) throws Exception {
        long began = System.nanoTime();
        if (trace != null) trace.mark("http_started", method + " " + path);
        HttpURLConnection connection = (HttpURLConnection) new URL(base + path).openConnection();
        synchronized (connections) {
            if (closed) { connection.disconnect(); throw new InterruptedIOException("Передача голоса остановлена"); }
            connections.add(connection);
        }
        try {
            connection.setRequestMethod(method);
            connection.setConnectTimeout(Math.min(12000, timeout));
            connection.setReadTimeout(timeout);
            connection.setInstanceFollowRedirects(false);
            connection.setRequestProperty("Accept", "application/json, audio/wav");
            if (trace != null) {
                connection.setRequestProperty("X-Trace-Id", trace.id);
                connection.setRequestProperty("X-Trip-Order-Id", trace.orderId);
                connection.setRequestProperty("X-Simulation-Run-Id", trace.runId);
            }
            if (!token.isEmpty()) connection.setRequestProperty("Authorization", "Bearer " + token);
            if (bytes != null) {
                connection.setDoOutput(true);
                connection.setRequestProperty("Content-Type", contentType);
                connection.setFixedLengthStreamingMode(bytes.length);
                if (closed) throw new InterruptedIOException("Передача голоса остановлена");
                try (OutputStream out = connection.getOutputStream()) { out.write(bytes); }
            }
            if (closed) throw new InterruptedIOException("Передача голоса остановлена");
            int status = connection.getResponseCode();
            InputStream stream = status >= 200 && status < 300 ? connection.getInputStream() : connection.getErrorStream();
            byte[] content = read(stream);
            if (trace != null) trace.mark("http_response_received", method + " " + path,
                    (System.nanoTime() - began) / 1_000_000.0, status);
            if (closed) throw new InterruptedIOException("Передача голоса остановлена");
            if (status < 200 || status >= 300) {
                String message = "Сервер ответил " + status;
                try {
                    JSONObject error = new JSONObject(new String(content, StandardCharsets.UTF_8));
                    Object detail = error.opt("detail");
                    if (detail instanceof JSONArray) {
                        JSONObject first = ((JSONArray) detail).optJSONObject(0);
                        if (first != null) message = first.optString("msg", message);
                    } else if (detail != null) message = detail.toString();
                } catch (Exception ignored) { }
                if (status == 401) message = "Доступ не подтверждён. Проверьте код подключения или подключитесь снова.";
                throw new ApiException(status, message);
            }
            return content;
        } catch (Exception error) {
            if (trace != null) trace.mark("http_failed", error.getClass().getSimpleName(),
                    (System.nanoTime() - began) / 1_000_000.0,
                    error instanceof ApiException ? ((ApiException)error).status : null);
            throw error;
        } finally { connections.remove(connection); connection.disconnect(); }
    }
    private static byte[] read(InputStream input) throws Exception {
        if (input == null) return new byte[0];
        try (InputStream stream = input; ByteArrayOutputStream out = new ByteArrayOutputStream()) {
            byte[] buffer = new byte[8192];
            int length;
            while ((length = stream.read(buffer)) != -1) {
                if (out.size() + length > 16 * 1024 * 1024) throw new IllegalStateException("Слишком большой ответ сервера");
                out.write(buffer, 0, length);
            }
            return out.toByteArray();
        }
    }
}
