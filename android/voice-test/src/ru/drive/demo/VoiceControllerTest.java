package ru.drive.demo;
import android.content.Context;
import android.media.AudioRecord;
import android.media.audiofx.AcousticEchoCanceler;
import android.media.audiofx.NoiseSuppressor;
import android.os.Handler;
import java.util.ArrayList;
import java.util.function.BooleanSupplier;

public final class VoiceControllerTest {
    private static final class Fixture implements AutoCloseable, VoiceController.Listener {
        final Handler handler = new Handler();
        final Context context = new Context();
        final ApiClient.Backend backend = new ApiClient.Backend();
        final ApiClient client = new ApiClient(backend);
        final VoiceController voice = new VoiceController(context, handler, this);
        final ArrayList<String> states = new ArrayList<>(), commands = new ArrayList<>();
        final ArrayList<Exception> errors = new ArrayList<>();
        Fixture() { AudioRecord.reset(); }
        public void onState(String state, String heard, boolean detected) { states.add(state); }
        public void onCommand(String command) { commands.add(command); }
        public void onError(Exception error) { errors.add(error); }
        void await(BooleanSupplier condition) throws Exception {
            long end = System.nanoTime() + 4000000000L;
            do { handler.drain(); if (condition.getAsBoolean()) return; Thread.sleep(5); } while (System.nanoTime() < end);
            throw new AssertionError("Timed out; states=" + states + ", errors=" + errors);
        }
        public void close() throws Exception {
            backend.holdUpload = false; backend.blockStart = false;
            voice.close(); await(() -> AudioRecord.live.get() == 0);
            check(AcousticEchoCanceler.live.get() == 0 && NoiseSuppressor.live.get() == 0, "Effects leaked");
        }
    }
    public static void main(String[] args) throws Exception {
        earlyReplyAndWarmTransitions();
        commandKeepsMicAndOldResponseCannotAct();
        nativeBacklogIsNotReassignedToNewOffer();
        captureDeathAndStartFailureReleaseResources();
        permissionAndUnsupportedEffects();
        replyExpiryKeepsDeadline();
        System.out.println("PASS VoiceController: early PCM, warm transitions, offer isolation, pause, command, expiry, capture/error cleanup");
    }
    private static void earlyReplyAndWarmTransitions() throws Exception {
        try (Fixture f = new Fixture()) {
            f.backend.blockStart = true;
            f.voice.start(f.client);
            f.await(() -> f.voice.isMicrophoneReady() && f.backend.starts.get() == 1 && f.states.contains("buffering"));
            f.await(() -> AudioRecord.reads.get() >= 30);
            AudioRecord.tone = 222;
            f.voice.startReply(f.client, "offer-a");
            f.voice.startReply(f.client, "offer-a");
            f.await(() -> f.backend.starts.get() == 2);
            int before = AudioRecord.reads.get();
            f.await(() -> AudioRecord.reads.get() >= before + 55);
            check(AudioRecord.created.get() == 1 && AudioRecord.starts.get() == 1, "Wake/reply reopened microphone");
            check(f.voice.isReplyFor("offer-a"), "Reply authority missing");
            f.backend.blockStart = false;
            f.await(() -> !f.backend.chunks.isEmpty());
            ApiClient.Chunk first = f.backend.chunks.peek();
            check(first.offer.equals("offer-a") && first.sequence == 0 && first.pcm.length >= 32000,
                    "Early audio was not buffered while HTTP session was pending");
            onlyTone(first.pcm, 222);
            f.voice.pauseRecognition();
            check(f.voice.isMicrophoneReady() && !f.voice.isRunning(), "Pause closed hardware");
            int reads = AudioRecord.reads.get(), uploads = f.backend.chunks.size();
            f.await(() -> AudioRecord.reads.get() >= reads + 28);
            check(f.backend.chunks.size() == uploads, "Paused audio uploaded");
            AudioRecord.tone = 333;
            f.voice.start(f.client);
            f.await(() -> f.backend.chunks.size() > uploads);
            ApiClient.Chunk last = null; for (ApiClient.Chunk chunk : f.backend.chunks) last = chunk;
            check(last.offer.equals("wake"), "Reply did not switch back to wake");
            onlyTone(last.pcm, 333);
            check(AudioRecord.created.get() == 1, "Resume reopened microphone");
            f.voice.stop();
            check(!f.voice.isMicrophoneReady() && AudioRecord.live.get() == 0, "Stop left microphone active");
        }
    }
    private static void commandKeepsMicAndOldResponseCannotAct() throws Exception {
        try (Fixture f = new Fixture()) {
            f.backend.holdUpload = true; f.backend.command = "бери";
            f.voice.startReply(f.client, "old");
            f.await(() -> !f.backend.chunks.isEmpty());
            f.voice.startReply(f.client, "new");
            f.backend.holdUpload = false;
            f.await(() -> f.commands.size() == 1);
            check(f.backend.chunks.stream().anyMatch(chunk -> "new".equals(chunk.offer)), "Only stale command dispatched");
            check(f.errors.isEmpty() && f.voice.isMicrophoneReady() && !f.voice.isRunning(), "Command released microphone");
            check(AudioRecord.created.get() == 1, "Offer switch reopened microphone");
            int count = AudioRecord.reads.get();
            f.await(() -> AudioRecord.reads.get() > count + 5);
            check(f.commands.size() == 1, "Stale command dispatched twice");
        }
    }
    private static void captureDeathAndStartFailureReleaseResources() throws Exception {
        try (Fixture f = new Fixture()) {
            f.voice.start(f.client); f.await(f.voice::isMicrophoneReady);
            AudioRecord.readError = -6;
            f.await(() -> f.errors.size() == 1);
            check(!f.voice.isMicrophoneReady() && AudioRecord.live.get() == 0, "Dead capture retained resources");
            AudioRecord.readError = 0;
            f.voice.start(f.client); f.await(f.voice::isMicrophoneReady);
            check(AudioRecord.created.get() == 2, "Dead recorder was reused");
        }
        try (Fixture f = new Fixture()) {
            AudioRecord.failStart = true;
            f.voice.startReply(f.client, "start-fails"); f.await(() -> f.errors.size() == 1);
            check(AudioRecord.live.get() == 0 && f.backend.starts.get() == 0, "Failed capture leaked or started HTTP");
        }
    }
    private static void nativeBacklogIsNotReassignedToNewOffer() throws Exception {
        try (Fixture f = new Fixture()) {
            f.voice.start(f.client); f.await(() -> !f.backend.chunks.isEmpty());
            AudioRecord.holdRead = true;
            f.await(() -> AudioRecord.readBlocked);
            AudioRecord.backlogBlocks.set(20);
            AudioRecord.tone = 444;
            f.voice.startReply(f.client, "after-capture-stall");
            AudioRecord.holdRead = false;
            f.await(() -> f.backend.chunks.stream().anyMatch(chunk -> "after-capture-stall".equals(chunk.offer)));
            for (ApiClient.Chunk chunk : f.backend.chunks)
                if ("after-capture-stall".equals(chunk.offer)) onlyTone(chunk.pcm, 444);
            check(AudioRecord.drains.get() > 0 && AudioRecord.created.get() == 1, "Native backlog was not drained with warm recorder");
        }
    }
    private static void permissionAndUnsupportedEffects() throws Exception {
        try (Fixture f = new Fixture()) {
            f.context.permission = -1; f.voice.start(f.client); f.await(() -> !f.errors.isEmpty());
            check(AudioRecord.created.get() == 0 && f.backend.starts.get() == 0, "Permission denial opened audio/network");
        }
        AcousticEchoCanceler.available = false; NoiseSuppressor.available = false;
        try (Fixture f = new Fixture()) {
            f.voice.startReply(f.client, "without-effects"); f.await(() -> !f.backend.chunks.isEmpty());
            check(f.errors.isEmpty(), "Unsupported effects blocked microphone");
        } finally { AcousticEchoCanceler.available = true; NoiseSuppressor.available = true; }
    }
    private static void replyExpiryKeepsDeadline() throws Exception {
        try (Fixture f = new Fixture()) {
            f.backend.remaining = 0.1;
            f.voice.startReply(f.client, "expiring"); f.await(() -> !f.errors.isEmpty());
            check(f.errors.get(0) instanceof PcmTransport.ExpiredException && f.commands.isEmpty(), "Expired reply accepted");
            check(f.voice.isMicrophoneReady(), "Expiry closed warm microphone");
        }
    }
    private static void onlyTone(byte[] pcm, int expected) {
        for (int i = 0; i < pcm.length; i += 2)
            check(((pcm[i] & 255) | ((pcm[i + 1] & 255) << 8)) == expected, "Previous channel audio leaked");
    }
    private static void check(boolean condition, String reason) { if (!condition) throw new AssertionError(reason); }
}
