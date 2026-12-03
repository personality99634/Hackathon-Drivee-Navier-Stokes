package ru.drive.demo.uitest;

import org.json.JSONObject;
import java.io.BufferedInputStream;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.InetAddress;
import java.net.ServerSocket;
import java.net.Socket;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicInteger;

/** Forwards the real test API unchanged, holding selected completed responses behind latches. */
final class LatencyGateProxy implements AutoCloseable {
    private static final int LIMIT = 16 * 1024 * 1024;
    private static final class Gate {
        final AtomicBoolean claimed = new AtomicBoolean();
        final CountDownLatch entered = new CountDownLatch(1), release = new CountDownLatch(1), delivered = new CountDownLatch(1);
        boolean held() { return entered.getCount() == 0 && release.getCount() != 0; }
    }
    private final String upstream;
    private final boolean voicePlanMode;
    private final ServerSocket server;
    private final ExecutorService workers = Executors.newCachedThreadPool();
    private final Set<Socket> sockets = ConcurrentHashMap.newKeySet();
    private final Set<HttpURLConnection> connections = ConcurrentHashMap.newKeySet();
    private final Gate income = new Gate(), smart = new Gate(), notifications = new Gate(), trip = new Gate();
    private final Gate voicePlan = new Gate();
    private volatile boolean armed, closed;
    volatile JSONObject acceptedResponse;
    volatile long acceptDeliveredNanos;
    volatile Exception failure;
    final AtomicInteger acceptedRequests = new AtomicInteger();
    final AtomicInteger completedRequests = new AtomicInteger(), voicePlanRequests = new AtomicInteger(), voicePlanDelivered = new AtomicInteger();
    volatile JSONObject lastVoicePlanResponse;
    volatile String lastAcceptedOrderId, lastCompletedOrderId;

    LatencyGateProxy(String upstream) throws Exception {
        this(upstream, false);
    }
    LatencyGateProxy(String upstream, boolean voicePlanMode) throws Exception {
        this.upstream = upstream.replaceAll("/+$", "");
        this.voicePlanMode = voicePlanMode;
        server = new ServerSocket(0, 16, InetAddress.getByName("127.0.0.1"));
        workers.submit(() -> {
            while (!closed) {
                try {
                    Socket socket = server.accept(); sockets.add(socket);
                    workers.submit(() -> serve(socket));
                } catch (Exception error) { if (!closed) failure = error; }
            }
        });
    }
    String address() { return "http://127.0.0.1:" + server.getLocalPort(); }
    void arm() { armed = true; }
    boolean backgroundHeld() { return income.held() && smart.held() && notifications.held(); }
    boolean tripHeld() { return trip.held(); }
    boolean voicePlanHeld() { return voicePlan.held(); }
    void releaseVoicePlan() { voicePlan.release.countDown(); }
    boolean staleResponsesDelivered() {
        return income.delivered.getCount() == 0 && smart.delivered.getCount() == 0 && notifications.delivered.getCount() == 0;
    }
    void releaseBackground() { income.release.countDown(); smart.release.countDown(); notifications.release.countDown(); }
    void releaseAll() { releaseBackground(); trip.release.countDown(); releaseVoicePlan(); }

    private Gate gateFor(String path) {
        if (!armed) return null;
        if (voicePlanMode) return path.equals("/demo/voice-command") && voicePlan.claimed.compareAndSet(false, true) ? voicePlan : null;
        Gate selected = path.equals("/demo/income") ? income
                : path.equals("/demo/smart-offer") ? smart
                : path.equals("/me/notifications") ? notifications
                : path.equals("/demo/trip-state") && acceptedResponse != null ? trip : null;
        return selected != null && selected.claimed.compareAndSet(false, true) ? selected : null;
    }
    private void serve(Socket socket) {
        HttpURLConnection remote = null;
        Gate gate = null;
        try (Socket local = socket) {
            local.setSoTimeout(15000);
            InputStream input = new BufferedInputStream(local.getInputStream());
            String[] request = line(input).split(" ", 3);
            if (request.length != 3 || !request[1].startsWith("/") || request[1].startsWith("//"))
                throw new IOException("Invalid proxy request");
            Map<String, String> headers = new LinkedHashMap<>();
            for (int i = 0; i < 80; i++) {
                String header = line(input);
                if (header.isEmpty()) break;
                int colon = header.indexOf(':');
                if (colon < 1) throw new IOException("Invalid proxy header");
                headers.put(header.substring(0, colon).trim().toLowerCase(java.util.Locale.US), header.substring(colon + 1).trim());
                if (i == 79) throw new IOException("Too many proxy headers");
            }
            int length = Integer.parseInt(headers.getOrDefault("content-length", "0"));
            if (length < 0 || length > LIMIT || headers.containsKey("transfer-encoding")) throw new IOException("Unsupported proxy body");
            byte[] body = new byte[length];
            for (int offset = 0; offset < length;) {
                int count = input.read(body, offset, length - offset);
                if (count < 0) throw new IOException("Incomplete proxy body");
                offset += count;
            }
            String path = request[1].split("\\?", 2)[0];
            boolean acceptance = request[0].equals("POST") && path.matches("/demo/orders/[^/]+/accept");
            boolean completion = request[0].equals("POST") && path.matches("/demo/orders/[^/]+/complete");
            boolean voiceCommand = request[0].equals("POST") && path.equals("/demo/voice-command");
            if (acceptance) { acceptedRequests.incrementAndGet(); lastAcceptedOrderId = path.split("/")[3]; }
            if (completion) { completedRequests.incrementAndGet(); lastCompletedOrderId = path.split("/")[3]; }
            if (voiceCommand) voicePlanRequests.incrementAndGet();
            remote = (HttpURLConnection) new URL(upstream + request[1]).openConnection();
            connections.add(remote);
            remote.setConnectTimeout(5000); remote.setReadTimeout(15000); remote.setInstanceFollowRedirects(false);
            remote.setRequestMethod(request[0]);
            for (Map.Entry<String, String> header : headers.entrySet())
                if (header.getKey().equals("authorization") || header.getKey().equals("accept")
                        || header.getKey().equals("content-type") || header.getKey().startsWith("x-"))
                    remote.setRequestProperty(header.getKey(), header.getValue());
            if (length > 0) {
                remote.setDoOutput(true); remote.setFixedLengthStreamingMode(length);
                try (OutputStream output = remote.getOutputStream()) { output.write(body); }
            }
            int status = remote.getResponseCode();
            byte[] response = read(status >= 400 ? remote.getErrorStream() : remote.getInputStream());
            if (acceptance && status >= 200 && status < 300)
                acceptedResponse = new JSONObject(new String(response, StandardCharsets.UTF_8));
            if (voiceCommand && status >= 200 && status < 300)
                lastVoicePlanResponse = new JSONObject(new String(response, StandardCharsets.UTF_8));
            gate = gateFor(path);
            if (gate != null) {
                if (status < 200 || status >= 300) throw new IOException("Gate requires a successful real API response: " + path + " (" + status + ")");
                gate.entered.countDown(); gate.release.await();
            }
            OutputStream output = local.getOutputStream();
            String type = remote.getContentType();
            String responseHeaders = "HTTP/1.1 " + status + " Response\r\nConnection: close\r\nContent-Type: "
                    + (type == null ? "application/json" : type) + "\r\nContent-Length: " + response.length + "\r\n\r\n";
            output.write(responseHeaders.getBytes(StandardCharsets.US_ASCII)); output.write(response); output.flush();
            if (acceptance) acceptDeliveredNanos = System.nanoTime();
            if (voiceCommand) voicePlanDelivered.incrementAndGet();
            if (gate != null) gate.delivered.countDown();
        } catch (Exception error) {
            // Normal cancellation closes a socket; only uncancelled fixture errors fail this test.
            if (!closed && !(error instanceof java.net.SocketException)) failure = error;
        } finally {
            sockets.remove(socket);
            if (remote != null) { connections.remove(remote); remote.disconnect(); }
        }
    }
    private static String line(InputStream input) throws IOException {
        ByteArrayOutputStream result = new ByteArrayOutputStream();
        for (int i = 0; i < 8192; i++) {
            int next = input.read();
            if (next < 0) throw new IOException("Incomplete HTTP header");
            if (next == '\n') return new String(result.toByteArray(), StandardCharsets.US_ASCII).replace("\r", "");
            result.write(next);
        }
        throw new IOException("HTTP header too large");
    }
    private static byte[] read(InputStream input) throws IOException {
        if (input == null) return new byte[0];
        try (InputStream source = input; ByteArrayOutputStream result = new ByteArrayOutputStream()) {
            byte[] buffer = new byte[8192]; int count;
            while ((count = source.read(buffer)) != -1) {
                if (result.size() + count > LIMIT) throw new IOException("Proxy response too large");
                result.write(buffer, 0, count);
            }
            return result.toByteArray();
        }
    }
    @Override public void close() {
        closed = true; releaseAll();
        try { server.close(); } catch (IOException ignored) { }
        for (Socket socket : sockets) try { socket.close(); } catch (IOException ignored) { }
        for (HttpURLConnection connection : connections) connection.disconnect();
        workers.shutdownNow();
    }
}
