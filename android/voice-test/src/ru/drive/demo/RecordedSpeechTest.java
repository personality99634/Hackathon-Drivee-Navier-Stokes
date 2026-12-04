package ru.drive.demo;
import android.media.MediaPlayer;
import android.os.Handler;
import android.os.SystemClock;
import org.json.JSONArray;
import org.json.JSONObject;
import java.nio.file.Files;
import java.io.File;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.function.BooleanSupplier;

/** Host doubles verify ordering/ownership, not hardware playback or acoustic routing. */
public final class RecordedSpeechTest {
    private static void check(boolean value, String message) { if (!value) throw new AssertionError(message); }
    private static final class Fixture implements AutoCloseable, RecordedSpeech.Listener {
        final ApiClient.Backend backend = new ApiClient.Backend();
        final ApiClient client = new ApiClient(backend);
        final Handler handler = new Handler();
        final File cache;
        final RecordedSpeech speech;
        final AtomicInteger finished = new AtomicInteger();
        final AtomicInteger completed = new AtomicInteger();
        RecordedPlaybackQueue.Item lastFinished;
        Fixture() throws Exception { MediaPlayer.reset(); SystemClock.reset(); cache = Files.createTempDirectory("recorded-test").toFile(); speech = new RecordedSpeech(handler, cache, this); }
        public void busy(boolean busy, String text) { }
        public void failed(String text) { }
        public void finished(RecordedPlaybackQueue.Item item) { lastFinished = item; finished.incrementAndGet(); }
        public void completed(RecordedPlaybackQueue.Item item) { completed.incrementAndGet(); }
        JSONObject poll(String run, boolean include) {
            JSONArray items = new JSONArray();
            if (include) items.put(new JSONObject().put("utterance_id", "u1").put("order_id", "42").put("text", "Заказ")
                    .put("expires_epoch_ms", client.serverNow()+30000).put("reply_deadline_epoch_ms", client.serverNow()+30000)
                    .put("audio_ready", true).put("reply_allowed", true));
            return new JSONObject().put("run_id", run).put("state", new JSONObject().put("status", "running")).put("utterances", items);
        }
        void await(BooleanSupplier done) throws Exception {
            long end = System.nanoTime()+3000000000L;
            do { handler.drain(); if (done.getAsBoolean()) return; Thread.sleep(5); } while (System.nanoTime()<end);
            throw new AssertionError("Timeout: " + backend.recordedPaths);
        }
        long reports(String suffix) { return backend.recordedPaths.stream().filter(p -> p.endsWith(suffix)).count(); }
        JSONObject finishAck() { return backend.recordedBodies.stream().filter(v -> v.has("completed")).findFirst().get(); }
        public void close() throws Exception {
            backend.holdAudio = false; backend.holdSpeechAck = false; backend.holdFinishAck = false; speech.close();
            Thread.sleep(30); handler.drain();
            File[] files = cache.listFiles(); if (files != null) for (File file : files) file.delete(); cache.delete();
        }
    }
    public static void main(String[] args) throws Exception {
        try (Fixture f = new Fixture()) {
            f.speech.setNotificationUtterance("nearby-notice");
            JSONObject poll = f.poll("nearby-only", true);
            JSONArray items = poll.optJSONArray("utterances");
            items.optJSONObject(0).put("source", "notification"); // Another/unknown order from an older server.
            items.put(new JSONObject().put("utterance_id", "nearby-notice").put("source", "notification")
                    .put("expires_epoch_ms", f.client.serverNow()+30000).put("reply_deadline_epoch_ms", f.client.serverNow()+30000)
                    .put("audio_ready", true).put("reply_allowed", true));
            f.speech.update(f.client, poll); f.await(() -> f.reports("speech-start")==1);
            check(f.speech.activeItem().id.equals("nearby-notice"), "An unrelated notification borrowed the visible nearby popup's permission");
            MediaPlayer.last.positionMs = 410;
            f.speech.setNotificationUtterance(""); // The server has withdrawn this nearby notification.
            f.speech.setNotificationsAllowed(false);
            f.await(() -> f.reports("speech-finish")==1);
            check(!f.finishAck().optBoolean("completed") && f.finishAck().optInt("playback_position_ms", -1)==410,
                    "Withdrawn nearby context did not stop and truthfully acknowledge interrupted narration");
            f.speech.update(f.client, poll); f.handler.drain();
            check(MediaPlayer.starts.get()==1 && f.finished.get()==0, "Stale poll restored withdrawn notification audio or reply capture");
        }
        try (Fixture f = new Fixture()) {
            f.backend.holdFinishAck = true; f.speech.setNotificationUtterance("u1");
            JSONObject poll = f.poll("withdrawn-notice-ack", true);
            poll.optJSONArray("utterances").optJSONObject(0).put("source", "notification");
            f.speech.update(f.client, poll); f.await(() -> f.reports("speech-start")==1);
            MediaPlayer.last.complete(); f.await(() -> f.backend.finishReceipts.containsKey("u1"));
            f.speech.setNotificationUtterance("new-nearby-notice");
            f.backend.holdFinishAck = false; Thread.sleep(30); f.handler.drain();
            check(f.completed.get()==1 && f.finished.get()==0, "Late ACK bound an old notice to the next nearby popup");
        }
        try (Fixture f = new Fixture()) {
            f.speech.setFeedAllowed(false); f.speech.setNotificationsAllowed(false);
            JSONObject poll = f.poll("feed-only-badges", true);
            JSONArray values = poll.optJSONArray("utterances");
            values.optJSONObject(0).put("source", "feed");
            values.put(new JSONObject().put("utterance_id", "notification").put("source", "notification")
                    .put("expires_epoch_ms", f.client.serverNow()+30000).put("reply_deadline_epoch_ms", f.client.serverNow()+30000)
                    .put("audio_ready", true).put("reply_allowed", true));
            values.put(new JSONObject().put("utterance_id", "explicit-reply").put("source", "reply")
                    .put("expires_epoch_ms", f.client.serverNow()+30000).put("reply_deadline_epoch_ms", 0)
                    .put("audio_ready", true).put("reply_allowed", false));
            f.speech.update(f.client, poll); f.await(() -> MediaPlayer.starts.get()==1);
            check(f.speech.activeItem().id.equals("explicit-reply"), "Old server's auto feed/hidden smart speech played in the feed");
            MediaPlayer.last.complete(); f.await(() -> f.finished.get()==1);
            check(f.lastFinished.source.equals("reply") && !f.lastFinished.opensReply, "Explicit voice answer lost its source/response semantics");
            f.speech.update(f.client, poll); f.handler.drain();
            check(MediaPlayer.starts.get()==1, "Polling replayed hidden automatic speech after a requested answer");
        }
        try (Fixture f = new Fixture()) {
            f.backend.holdAudio = true;
            JSONObject poll = f.poll("leave-trip-download", true);
            poll.optJSONArray("utterances").optJSONObject(0).put("source", "notification");
            f.speech.update(f.client, poll); f.await(() -> f.reports("audio")==1);
            f.speech.setNotificationsAllowed(false); f.backend.holdAudio = false;
            f.await(() -> MediaPlayer.releases.get()==1);
            f.speech.update(f.client, poll); f.handler.drain();
            check(MediaPlayer.starts.get()==0 && f.reports("speech-start")==0,
                    "Notification WAV downloaded before trip exit started in the feed");
        }
        for (String source : new String[]{"notification", "feed"}) try (Fixture f = new Fixture()) {
            f.backend.holdFinishAck = true;
            JSONObject poll = f.poll("late-"+source, true);
            poll.optJSONArray("utterances").optJSONObject(0).put("source", source);
            f.speech.update(f.client, poll); f.await(() -> f.reports("speech-start")==1);
            MediaPlayer.last.complete(); f.await(() -> f.backend.finishReceipts.containsKey("u1"));
            if (source.equals("notification")) f.speech.setNotificationsAllowed(false);
            else f.speech.setFeedAllowed(false);
            f.backend.holdFinishAck = false; Thread.sleep(30); f.handler.drain();
            check(f.completed.get()==1 && f.finished.get()==0,
                    "Late "+source+" ACK reopened a bare reply after its presentation was withdrawn");
        }
        try (Fixture f = new Fixture()) {
            JSONObject poll = f.poll("silent", false);
            poll.put("smart_offer", new JSONObject().put("id", "silent:notice1")
                    .put("reply_context_id", "notification:notice1").put("utterance_id", null)
                    .put("speech_text", "Из района 1 в район 2, 300 рублей.")
                    .put("expires_epoch_ms", f.client.serverNow()+30000));
            f.speech.update(f.client, poll); f.handler.drain();
            f.speech.setAllowed(true); f.speech.update(f.client, poll); f.handler.drain();
            check(!f.speech.busy() && MediaPlayer.starts.get()==0 && f.backend.recordedPaths.isEmpty(),
                    "Silent smart context synthesized/played speech_text without a server utterance");
            check(f.completed.get()==0 && f.finished.get()==0, "Silent notice forged playback completion");
        }
        try (Fixture f = new Fixture()) {
            f.backend.recordedAllowed = false; f.speech.update(f.client, f.poll("one", true));
            f.await(() -> !f.speech.busy());
            check(MediaPlayer.starts.get()==0 && f.reports("speech-start")==0, "Rejected/expired WAV was played or logged as spoken");
        }
        try (Fixture f = new Fixture()) {
            f.speech.update(f.client, f.poll("one", true)); f.await(() -> f.reports("speech-start")==1);
            check(MediaPlayer.starts.get()==1 && f.reports("speech-ready")==1, "Start requires ready validation");
            JSONObject ack = f.backend.recordedBodies.stream().filter(v -> !v.optString("event_id").isEmpty()).findFirst().get();
            check(ack.optDouble("playback_epoch_ms", 0)>1e12, "Actual playback epoch missing");
            f.speech.update(f.client, f.poll("one", true));
            check(MediaPlayer.starts.get()==1, "Poll replayed active narration");
            MediaPlayer.last.positionMs = 1530;
            MediaPlayer.last.complete(); f.await(() -> f.finished.get()==1 && f.reports("speech-finish")==1);
            check(f.finishAck().optBoolean("completed") && f.finishAck().optInt("playback_position_ms", -1)==1530,
                    "Completion lost measured playback position before release");
            f.speech.update(f.client, f.poll("one", true));
            check(MediaPlayer.starts.get()==1, "Consumed narration replayed");
        }
        try (Fixture f = new Fixture()) {
            f.backend.holdSpeechAck = true; f.speech.update(f.client, f.poll("one", true)); f.await(() -> MediaPlayer.starts.get()==1);
            MediaPlayer.last.complete(); f.handler.drain();
            check(f.finished.get()==0, "Reply ASR opened before server knew playback started");
            check(f.completed.get()==1, "Actual playback completion/timer was incorrectly delayed by HTTP acknowledgement");
            f.backend.holdSpeechAck = false; f.await(() -> f.finished.get()==1);
        }
        try (Fixture f = new Fixture()) {
            f.backend.holdFinishAck = true;
            f.speech.update(f.client, f.poll("finish-window", true)); f.await(() -> f.reports("speech-start")==1);
            MediaPlayer.last.complete(); f.await(() -> f.backend.finishReceipts.containsKey("u1"));
            check(f.completed.get()==1 && f.finished.get()==0, "Reply opened before actual finish was acknowledged");
            double deadline = f.backend.finishReceipts.get("u1").optDouble("reply_deadline_epoch_ms", 0);
            SystemClock.advance(2000); // Slow finish response consumes time; it does not restart the window.
            f.backend.holdFinishAck = false; f.await(() -> f.finished.get()==1);
            check(f.lastFinished.replyDeadline==deadline && f.lastFinished.replyDeadline-f.client.serverNow()<=6000,
                    "Finish response was ignored or restarted an eight-second window on receipt");
            check(f.lastFinished.id.equals("u1") && f.lastFinished.orderId.equals("42"),
                    "Deadline update changed the spoken order's identity");
        }
        try (Fixture f = new Fixture()) {
            JSONObject poll = f.poll("smart-window", true);
            double smartDeadline = poll.optJSONArray("utterances").optJSONObject(0).optDouble("expires_epoch_ms", 0);
            f.backend.finishReplyDeadline = smartDeadline;
            f.speech.update(f.client, poll); f.await(() -> f.reports("speech-start")==1);
            MediaPlayer.last.complete(); f.await(() -> f.finished.get()==1);
            check(f.lastFinished.replyDeadline==smartDeadline, "Client replaced the CSV smart TTL with the feed window");
        }
        try (Fixture f = new Fixture()) {
            f.backend.finishAckFailures = 1;
            f.speech.update(f.client, f.poll("retry", true)); f.await(() -> f.reports("speech-start")==1);
            MediaPlayer.last.complete(); f.await(() -> f.finished.get()==1);
            check(f.reports("speech-finish")==2 && f.completed.get()==1,
                    "A lost finish response either opened early or repeated actual playback completion");
            check(f.lastFinished.replyDeadline==f.backend.finishReceipts.get("u1").optDouble("reply_deadline_epoch_ms", 0),
                    "Retry changed the server's original deadline");
        }
        try (Fixture f = new Fixture()) {
            f.backend.finishAckFailures = 2;
            f.speech.update(f.client, f.poll("failed-finish", true)); f.await(() -> f.reports("speech-start")==1);
            MediaPlayer.last.complete(); f.await(() -> f.reports("speech-finish")==2);
            f.handler.drain();
            check(f.completed.get()==1 && f.finished.get()==0, "Failed finish acknowledgement opened reply capture");
        }
        try (Fixture f = new Fixture()) {
            f.backend.holdFinishAck = true;
            f.speech.update(f.client, f.poll("next-feed", true)); f.await(() -> f.reports("speech-start")==1);
            MediaPlayer.last.complete(); f.await(() -> f.backend.finishReceipts.containsKey("u1"));
            JSONObject next = f.poll("next-feed", true);
            next.optJSONArray("utterances").optJSONObject(0).put("utterance_id", "u2").put("order_id", "99");
            f.speech.update(f.client, next); f.await(() -> MediaPlayer.starts.get()==2);
            f.backend.holdFinishAck = false; f.await(() -> f.reports("speech-start")==2); f.handler.drain();
            check(f.finished.get()==0, "Late previous finish ACK reopened a reply during the next feed narration");
            MediaPlayer.last.complete(); f.await(() -> f.finished.get()==1);
            check(f.lastFinished.id.equals("u2") && f.lastFinished.orderId.equals("99"),
                    "Next feed inherited the old narration or order identity");
        }
        try (Fixture f = new Fixture()) {
            f.backend.holdFinishAck = true;
            f.speech.update(f.client, f.poll("old-finish", true)); f.await(() -> f.reports("speech-start")==1);
            MediaPlayer.last.complete(); f.await(() -> f.backend.finishReceipts.containsKey("u1"));
            f.speech.update(f.client, f.poll("new-run", false));
            f.backend.holdFinishAck = false; Thread.sleep(30); f.handler.drain();
            check(f.finished.get()==0, "An old run's finish acknowledgement reopened its reply channel");
        }
        try (Fixture f = new Fixture()) {
            JSONObject poll = f.poll("answer", true);
            poll.optJSONArray("utterances").optJSONObject(0).put("reply_allowed", false);
            f.speech.update(f.client, poll); f.await(() -> f.reports("speech-start")==1);
            check(f.completed.get()==0, "An assistant result could start closing while narration is still playing");
            MediaPlayer.last.complete(); f.await(() -> f.finished.get()==1);
            f.speech.update(f.client, poll); f.handler.drain();
            check(f.completed.get()==1, "Polling repeated an assistant result completion/timer event");
        }
        try (Fixture f = new Fixture()) {
            f.backend.holdAudio = true; f.speech.update(f.client, f.poll("old", true)); f.await(() -> f.reports("audio")==1);
            f.speech.update(f.client, f.poll("new", false)); f.backend.holdAudio = false;
            f.await(() -> MediaPlayer.releases.get()==1);
            check(MediaPlayer.starts.get()==0 && f.reports("speech-start")==0, "Old download played after run switch");
        }
        try (Fixture f = new Fixture()) {
            MediaPlayer.failStart = true; f.speech.update(f.client, f.poll("one", true)); f.await(() -> !f.speech.busy());
            check(f.reports("speech-start")==0, "Failed MediaPlayer.start was falsely logged as spoken");
        }
        try (Fixture f = new Fixture()) {
            f.speech.update(f.client, f.poll("one", true)); f.await(() -> MediaPlayer.starts.get()==1);
            MediaPlayer.last.positionMs = 720;
            f.speech.stop(); f.await(() -> f.reports("speech-finish")==1);
            check(f.finished.get()==0, "Background cancellation started reply capture");
            check(!f.finishAck().optBoolean("completed") && f.finishAck().optInt("playback_position_ms", -1)==720,
                    "Cancellation lost measured prefix position before release");
        }
        try (Fixture f = new Fixture()) {
            f.speech.update(f.client, f.poll("error", true)); f.await(() -> f.reports("speech-start")==1);
            MediaPlayer.last.positionMs = 635; MediaPlayer.last.fail();
            f.await(() -> f.reports("speech-finish")==1);
            check(!f.finishAck().optBoolean("completed") && f.finishAck().optInt("playback_position_ms", -1)==635,
                    "Playback error did not acknowledge measured interrupted prefix");
            check(f.completed.get()==0 && f.finished.get()==0, "Playback error counted as completed speech");
        }
        try (Fixture f = new Fixture()) {
            f.speech.update(f.client, f.poll("unknown", true)); f.await(() -> f.reports("speech-start")==1);
            MediaPlayer.last.positionMs = 1000; MediaPlayer.last.failPosition = true; MediaPlayer.last.fail();
            f.await(() -> f.reports("speech-finish")==1);
            check(!f.finishAck().has("playback_position_ms"), "Unknown playback position was invented from wall time");
        }
        try (Fixture f = new Fixture()) {
            f.backend.holdAudio = true; f.speech.update(f.client, f.poll("queued", true)); f.await(() -> f.reports("audio")==1);
            f.speech.setOffersAllowed(false); f.backend.holdAudio = false;
            f.await(() -> MediaPlayer.releases.get()==1);
            f.speech.update(f.client, f.poll("queued", true)); f.handler.drain();
            check(MediaPlayer.starts.get()==0 && f.reports("speech-start")==0, "Reserved next trip allowed old downloaded or polled auto narration");
            JSONObject reply = f.poll("queued", true);
            reply.optJSONArray("utterances").optJSONObject(0).put("utterance_id", "explicit-answer").put("reply_allowed", false);
            f.speech.update(f.client, reply); f.await(() -> MediaPlayer.starts.get()==1);
            MediaPlayer.last.complete(); f.await(() -> f.completed.get()==1 && f.reports("speech-start")==1);
            check(f.reports("speech-start")==1, "Reserved next trip blocked an explicit command result");
        }
        try (Fixture f = new Fixture()) {
            f.backend.holdSpeechAck = true; f.speech.update(f.client, f.poll("queued", true)); f.await(() -> MediaPlayer.starts.get()==1);
            // Stopping an auto offer after reserving the next trip must preserve its truthful start report,
            // but its delayed ACK must not reopen an obsolete short-reply channel.
            f.speech.setOffersAllowed(false); f.backend.holdSpeechAck = false;
            f.await(() -> f.reports("speech-finish")==1);
            f.handler.drain();
            check(f.finished.get()==0, "Late auto narration ACK reopened a reply after the next trip was reserved");
        }
        System.out.println("PASS RecordedSpeech: silent notification, ready/start/finish ACK ordering, server reply deadline, delayed/retried/failed finish, unchanged smart TTL, next-feed/run isolation, local completion milestone and cancellation (host doubles)");
    }
}
