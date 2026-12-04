package ru.drive.demo;

import android.media.AudioAttributes;
import android.media.MediaPlayer;
import android.os.Handler;
import android.os.SystemClock;
import org.json.JSONArray;
import org.json.JSONObject;
import java.io.File;
import java.io.FileOutputStream;
import java.time.Instant;
import java.time.ZoneId;
import java.time.format.DateTimeFormatter;
import java.util.ArrayList;
import java.util.HashSet;
import java.util.HashMap;
import java.util.UUID;
import java.util.function.Consumer;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/** Recorded scenario audio has a single owner and reports actual playback, never synthesis. */
final class RecordedSpeech {
    interface Listener {
        void busy(boolean busy, String text);
        /** Actual local completion, independent of the playback HTTP acknowledgements. */
        default void completed(RecordedPlaybackQueue.Item item) { }
        /** Both playback reports are acknowledged; item carries the server's final reply deadline. */
        void finished(RecordedPlaybackQueue.Item item);
        void failed(String message);
    }
    private final RecordedPlaybackQueue queue = new RecordedPlaybackQueue();
    private final Handler main;
    private final File cache;
    private final Listener listener;
    private final ExecutorService audio = Executors.newSingleThreadExecutor();
    private final ExecutorService reports = Executors.newSingleThreadExecutor();
    private ApiClient owner;
    private MediaPlayer player;
    private File file;
    private int generation;
    private boolean playing;
    private RecordedPlaybackQueue.Item playingItem;
    private ApiClient playingClient;
    private boolean allowed = true;
    private final HashSet<String> startAcknowledged = new HashSet<>();
    private final HashMap<String, RecordedPlaybackQueue.Item> awaitingReply = new HashMap<>();
    private String latestPlayback = "";

    RecordedSpeech(Handler handler, File cache, Listener listener) { main = handler; this.cache = cache; this.listener = listener; }
    boolean busy() { return queue.active() != null; }
    RecordedPlaybackQueue.Item activeItem() { return queue.active(); }
    void setOffersAllowed(boolean value) { if (queue.setOffersAllowed(value)) cancelAudio(); }
    void setNotificationsAllowed(boolean value) { if (queue.setNotificationsAllowed(value)) cancelAudio(); }
    void setNotificationUtterance(String identity) { if (queue.setNotificationUtterance(identity)) cancelAudio(); }
    void setFeedAllowed(boolean value) { if (queue.setFeedAllowed(value)) cancelAudio(); }
    void setAllowed(boolean value) { allowed = value; if (allowed) next(); }
    void update(ApiClient client, JSONObject response) {
        if (owner != client) { stop(); owner = client; }
        ArrayList<RecordedPlaybackQueue.Item> items = new ArrayList<>();
        JSONArray values = response.optJSONArray("utterances");
        if (values != null) for (int i = 0; i < values.length(); i++) {
            JSONObject v = values.optJSONObject(i); if (v == null) continue;
            items.add(new RecordedPlaybackQueue.Item(v.optString("utterance_id"), v.optString("order_id"), v.optString("text"),
                    v.optDouble("expires_epoch_ms", Double.NaN), v.optDouble("reply_deadline_epoch_ms", Double.NaN),
                    v.optBoolean("audio_ready"), v.optBoolean("reply_allowed"), v.optString("source")));
        }
        JSONObject state = response.optJSONObject("state");
        String status = state == null ? response.optString("state") : state.optString("status");
        if (queue.update(response.optString("run_id"), status, items)) cancelAudio();
        next();
    }
    void stop() { queue.suspend(); cancelAudio(); owner = null; }
    void close() { stop(); audio.shutdownNow(); reports.shutdown(); }
    private void cancelAudio() {
        generation++;
        awaitingReply.clear(); startAcknowledged.clear(); latestPlayback = "";
        if (playing && playingItem != null && playingClient != null)
            report(playingClient, "/demo/recorded/speech-finish", finishBody(playingItem, false));
        if (player != null) { player.release(); player = null; }
        if (file != null) { file.delete(); file = null; }
        playing = false; playingItem = null; playingClient = null; listener.busy(false, "");
    }
    private void next() {
        if (owner == null || !allowed) return;
        final RecordedPlaybackQueue.Item item = queue.claim(owner.serverNow());
        if (item == null) return;
        final ApiClient client = owner;
        final int attempt = generation;
        final String run = queue.run();
        // Claiming another narration retires the old reply, even while its WAV
        // is downloading. A delayed finish ACK must never reopen that channel.
        latestPlayback = item.id;
        awaitingReply.clear(); startAcknowledged.clear();
        listener.busy(true, item.text);
        audio.execute(() -> {
            File wav = null; MediaPlayer prepared = null;
            try {
                byte[] bytes = client.recordedAudio(item.id);
                wav = File.createTempFile("recorded-", ".wav", cache);
                try (FileOutputStream stream = new FileOutputStream(wav)) { stream.write(bytes); }
                prepared = new MediaPlayer();
                prepared.setAudioAttributes(new AudioAttributes.Builder().setUsage(AudioAttributes.USAGE_MEDIA)
                        .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH).build());
                prepared.setDataSource(wav.getAbsolutePath()); prepared.prepare();
                JSONObject ready = client.post("/demo/recorded/speech-ready", body("utterance_id", item.id));
                final MediaPlayer sound = prepared; final File localFile = wav;
                main.post(() -> {
                    if (attempt != generation || owner != client || !ready.optBoolean("allowed") || !queue.valid(run, item, client.serverNow())) {
                        sound.release(); localFile.delete();
                        if (attempt == generation) { queue.finish(item); listener.busy(false, ""); next(); }
                        return;
                    }
                    try {
                        player = sound; file = localFile;
                        sound.setOnCompletionListener(ignored -> finish(attempt, client, item, true));
                        sound.setOnErrorListener((ignored, what, extra) -> { finish(attempt, client, item, false); return true; });
                        sound.start();
                        // Sample immediately after successful start; no request latency is subtracted.
                        long elapsed = SystemClock.elapsedRealtime();
                        double epoch = client.serverEpochAt(elapsed);
                        boolean inTime = queue.started(run, item, epoch);
                        playing = true;
                        playingItem = item; playingClient = client;
                        JSONObject ack = body("utterance_id", item.id, "event_id", UUID.randomUUID().toString(),
                                "playback_epoch_ms", epoch, "client_clock_offset_ms", epoch - System.currentTimeMillis(),
                                "clock_uncertainty_ms", client.clockUncertainty(),
                                "playback_real_ts", DateTimeFormatter.ofPattern("yyyy-MM-dd HH:mm:ss.SSS")
                                    .withZone(ZoneId.of("Asia/Yakutsk")).format(Instant.ofEpochMilli(Math.round(epoch))));
                        report(client, "/demo/recorded/speech-start", ack, response -> {
                            if (owner != client || attempt != generation || !item.id.equals(latestPlayback) || !queue.allows(item)) return;
                            startAcknowledged.add(item.id);
                            RecordedPlaybackQueue.Item waiting = awaitingReply.remove(item.id);
                            if (waiting != null) listener.finished(waiting);
                        });
                        // If expiry crossed during start(), report the truth before stopping it.
                        if (!inTime) { finish(attempt, client, item, false); }
                    } catch (Exception error) { finish(attempt, client, item, false); }
                });
            } catch (Exception error) {
                if (prepared != null) prepared.release(); if (wav != null) wav.delete();
                main.post(() -> {
                    if (attempt != generation || owner != client) return;
                    queue.finish(item); listener.busy(false, ""); listener.failed("Не удалось воспроизвести ответ"); next();
                });
            }
        });
    }
    private void finish(int attempt, ApiClient client, RecordedPlaybackQueue.Item item, boolean completed) {
        if (attempt != generation || owner != client || queue.active() != item) return;
        // MediaPlayer's position becomes unavailable after release. Capture
        // its measured value on the UI thread, not later in the HTTP worker.
        if (playing) report(client, "/demo/recorded/speech-finish", finishBody(item, completed), response -> {
            if (!completed || owner != client || attempt != generation || !item.id.equals(latestPlayback) || !queue.allows(item)) return;
            // The finish receipt can shorten a feed reply to eight seconds.
            // Never reopen the original, longer pre-playback deadline first.
            double deadline = RecordedReplyBinding.acknowledgedDeadline(item.expiresAt,
                    response.has("reply_deadline_epoch_ms")
                            ? response.optDouble("reply_deadline_epoch_ms", Double.NaN) : item.replyDeadline);
            RecordedPlaybackQueue.Item acknowledged = new RecordedPlaybackQueue.Item(item.id, item.orderId,
                    item.text, item.expiresAt, deadline, item.audioReady, item.opensReply, item.source);
            if (startAcknowledged.contains(item.id)) listener.finished(acknowledged);
            else awaitingReply.put(item.id, acknowledged);
        });
        if (player != null) { player.release(); player = null; }
        if (file != null) { file.delete(); file = null; }
        playing = false; playingItem = null; playingClient = null; queue.finish(item); listener.busy(false, "");
        if (completed) {
            listener.completed(item);
        }
        next();
    }
    private JSONObject finishBody(RecordedPlaybackQueue.Item item, boolean completed) {
        JSONObject ack = body("utterance_id", item.id, "completed", completed);
        try {
            if (player != null) {
                int position = player.getCurrentPosition();
                if (position >= 0) ack.put("playback_position_ms", position);
            }
        } catch (Exception unavailable) {
            // An error-state player may not expose its position. Unknown is
            // deliberately omitted; elapsed wall time is not audio progress.
        }
        return ack;
    }
    private void report(ApiClient client, String path, JSONObject body) {
        report(client, path, body, null);
    }
    private void report(ApiClient client, String path, JSONObject body, Consumer<JSONObject> done) {
        reports.execute(() -> {
            // Same event_id/timestamp on retry: logs remain idempotent and truthful.
            for (int attempt = 0; attempt < 2; attempt++) try {
                JSONObject result = client.post(path, body);
                if (done != null) main.post(() -> done.accept(result));
                return;
            }
            catch (Exception error) { if (attempt == 1) main.post(() -> { if (owner == client) listener.failed("Не удалось передать журнал озвучки"); }); }
        });
    }
    private static JSONObject body(Object... args) {
        JSONObject value = new JSONObject();
        try { for (int i = 0; i < args.length; i += 2) value.put((String)args[i], args[i + 1]); }
        catch (Exception error) { throw new IllegalArgumentException(error); }
        return value;
    }
}
