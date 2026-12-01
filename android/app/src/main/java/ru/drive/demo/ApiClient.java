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
    private final Set<HttpURLConnection> connections = ConcurrentHashMap.newKeySet();
    private volatile boolean closed;

    ApiClient(String base, String token) { this.base = base; this.token = token; }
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
    private JSONObject json(String method, String path, JSONObject body) throws Exception {
        return new JSONObject(new String(request(method, path, body), StandardCharsets.UTF_8));
    }
    byte[] audio(JSONObject body) throws Exception { return request("POST", "/me/speech", body); }

    JSONObject startVoice() throws Exception { return post("/me/voice/sessions", new JSONObject()); }
    JSONObject startVoice(String offerId) throws Exception {
        return post("/me/voice/sessions", new JSONObject().put("smart_offer_id", offerId));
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
