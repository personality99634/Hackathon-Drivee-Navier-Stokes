package ru.drive.demo;
import android.content.Context;
import android.media.AudioRecord;
import android.media.audiofx.AcousticEchoCanceler;
import android.media.audiofx.NoiseSuppressor;
import android.os.Handler;
import android.os.Build;
import android.os.SystemClock;
import android.util.Log;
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
        Fixture() { AudioRecord.reset(); Build.VERSION.SDK_INT = 35; SystemClock.reset(); Log.entries.clear(); }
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
        shortPacketPreservesNativeBufferAndDiagnostics();
        delayedSenderBatchesWithoutParallelUploads();
        effectDiagnosticsReportActualStateAndDoNotBlockCapture();
        earlyReplyAndWarmTransitions();
        commandKeepsMicAndOldResponseCannotAct();
        nativeBacklogIsNotReassignedToNewOffer();
        captureDeathAndStartFailureReleaseResources();
        permissionAndUnsupportedEffects();
        replyExpiryKeepsDeadline();
        initiallySilencedCaptureWaitsAndRecovers();
        silencingRevokesInFlightAudioAndResponses();
        queuedCommandCannotCrossSilencing();
        pausedCapturePolicyDoesNotRestartRecognition();
        silenceAndRecoveryKeepOriginalReplyDeadline();
        oldAndroidAndQuietAudioRemainUsable();
        System.out.println("PASS VoiceController: 15 scenarios; 200 ms PCM, native buffer, AEC/NS diagnostics, delayed single sender, early PCM, warm transitions, offer isolation, pause, command, expiry, capture/error cleanup, policy silence/recovery, stale command revocation, original deadlines, API 26");
    }
    private static void shortPacketPreservesNativeBufferAndDiagnostics() throws Exception {
        try (Fixture f = new Fixture()) {
            // Stop after exactly 200 ms of fake hardware samples: the previous 500 ms frame never uploads.
            AudioRecord.maxBlockingReads = 10;
            f.voice.start(f.client); f.await(() -> !f.backend.chunks.isEmpty());
            ApiClient.Chunk first = f.backend.chunks.peek();
            check(first.pcm.length == 6400 && first.sequence == 0 && AudioRecord.reads.get() == 10,
                    "A network frame needs more than 200 ms of captured samples");
            check(AudioRecord.requestedBufferBytes >= 32000, "Short packets shrank the native microphone buffer");
            onlyTone(first.pcm, 111);
            check(diagnostic("AEC").contains("available=true created=true setEnabledStatus=0 enabled=true error=none"),
                    "AEC actual state was not reported");
            check(diagnostic("NS").contains("available=true created=true setEnabledStatus=0 enabled=true error=none"),
                    "NS actual state was not reported");
            check(Log.entries.stream().anyMatch(line -> line.contains("sampleRate=16000 channels=1 encoding=PCM16 packetBytes=6400 bufferFrames=16000")),
                    "Capture format and native buffer were not reported");
            check(Log.entries.size() == 3, "Diagnostics unexpectedly contain audio or per-frame logging");
        }
    }
    private static void delayedSenderBatchesWithoutParallelUploads() throws Exception {
        try (Fixture f = new Fixture()) {
            f.backend.holdUpload = true; AudioRecord.maxBlockingReads = 50;
            f.voice.start(f.client); f.await(() -> !f.backend.chunks.isEmpty());
            f.await(() -> AudioRecord.reads.get() == 50 && AudioRecord.readBlocked);
            check(f.backend.chunks.size() == 1, "A second HTTP sender ran while the first upload was pending");
            f.backend.holdUpload = false;
            f.await(() -> f.backend.chunks.size() == 2);
            ApiClient.Chunk[] chunks = f.backend.chunks.toArray(new ApiClient.Chunk[0]);
            check(chunks[0].sequence == 0 && chunks[0].pcm.length == 6400
                    && chunks[1].sequence == 1 && chunks[1].pcm.length == 25600,
                    "Queued 200 ms frames were not sent as one ordered batch");
            onlyTone(chunks[1].pcm, 111);
            check(f.errors.isEmpty() && AudioRecord.created.get() == 1, "Delayed upload disturbed warm capture");
        }
    }
    private static void effectDiagnosticsReportActualStateAndDoNotBlockCapture() throws Exception {
        try {
            try (Fixture f = new Fixture()) {
                AcousticEchoCanceler.enableStatus = -5; NoiseSuppressor.ignoreEnable = true;
                f.voice.start(f.client); f.await(() -> !f.backend.chunks.isEmpty());
                check(diagnostic("AEC").contains("setEnabledStatus=-5 enabled=false"), "Failed enable status was concealed");
                check(diagnostic("NS").contains("setEnabledStatus=0 enabled=false"), "Successful setter was mistaken for enabled hardware");
                check(f.errors.isEmpty(), "Disabled effects blocked capture");
            }
            AcousticEchoCanceler.reset(); NoiseSuppressor.reset();
            try (Fixture f = new Fixture()) {
                AcousticEchoCanceler.nullOnCreate = true; NoiseSuppressor.failCreate = true;
                f.voice.start(f.client); f.await(() -> !f.backend.chunks.isEmpty());
                check(diagnostic("AEC").contains("available=true created=false setEnabledStatus=not_available enabled=unknown"),
                        "Null effect creation was not distinguished from hardware availability");
                check(diagnostic("NS").contains("created=false") && diagnostic("NS").contains("error=create:IllegalStateException"),
                        "Effect creation failure was not diagnosed");
                check(f.errors.isEmpty(), "Unavailable effect instance blocked capture");
            }
            AcousticEchoCanceler.reset(); NoiseSuppressor.reset();
            try (Fixture f = new Fixture()) {
                AcousticEchoCanceler.failSet = true; NoiseSuppressor.failGet = true;
                f.voice.start(f.client); f.await(() -> !f.backend.chunks.isEmpty());
                check(diagnostic("AEC").contains("setEnabledStatus=not_available enabled=false error=set:IllegalStateException"),
                        "Setter failure prevented reading the actual effect state");
                check(diagnostic("NS").contains("setEnabledStatus=0 enabled=unknown error=get:IllegalStateException"),
                        "Getter failure reported an assumed enabled state");
                check(f.errors.isEmpty(), "Diagnostic failure blocked audio transport");
            }
        } finally { AcousticEchoCanceler.reset(); NoiseSuppressor.reset(); }
    }
    private static String diagnostic(String name) {
        return Log.entries.stream().filter(line -> line.startsWith("DriverAudio: effect=" + name + " "))
                .findFirst().orElseThrow(() -> new AssertionError("Missing " + name + " diagnostic"));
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
            check(diagnostic("AEC").contains("available=false created=false")
                    && diagnostic("NS").contains("available=false created=false"), "Unsupported hardware was not diagnosed");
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
    private static void initiallySilencedCaptureWaitsAndRecovers() throws Exception {
        try (Fixture f = new Fixture()) {
            AudioRecord.silenced = true;
            f.voice.startReply(f.client, "blocked-at-start");
            f.await(() -> f.states.contains("microphone_blocked"));
            check(f.voice.isMicrophoneBlocked() && !f.voice.isMicrophoneReady()
                    && f.voice.isReplyFor("blocked-at-start"), "Blocked input lost logical reply ownership");
            check(f.backend.starts.get() == 0 && f.backend.chunks.isEmpty(), "Blocked input started HTTP");
            f.voice.startReply(f.client, "new-while-blocked");
            f.await(() -> f.states.stream().filter("microphone_blocked"::equals).count() == 2);
            int before = AudioRecord.reads.get();
            f.await(() -> AudioRecord.reads.get() >= before + 15);
            check(f.backend.starts.get() == 0, "Repeated starts stole blocked microphone");
            AudioRecord.tone = 777; AudioRecord.silenced = false;
            f.await(() -> !f.backend.chunks.isEmpty());
            check(f.states.contains("microphone_recovered") && f.voice.isMicrophoneReady(), "Recovery was not reported");
            check(f.backend.starts.get() == 1 && AudioRecord.created.get() == 1 && AudioRecord.starts.get() == 1,
                    "Recovery reopened recorder or reused obsolete reply");
            ApiClient.Chunk chunk = f.backend.chunks.peek();
            check("new-while-blocked".equals(chunk.offer), "Previous blocked offer resumed");
            onlyTone(chunk.pcm, 777);
        }
    }
    private static void silencingRevokesInFlightAudioAndResponses() throws Exception {
        try (Fixture f = new Fixture()) {
            f.backend.holdUpload = true; f.backend.command = "stale-command";
            f.voice.start(f.client); f.await(() -> !f.backend.chunks.isEmpty());
            AudioRecord.silenced = true;
            f.await(() -> f.states.contains("microphone_blocked"));
            check(f.voice.isRunning() && !f.voice.isMicrophoneReady(), "Blocked wake was not kept waiting");
            int uploads = f.backend.chunks.size();
            f.backend.holdUpload = false;
            f.await(() -> f.backend.ended.get() == 1);
            check(f.commands.isEmpty() && f.errors.isEmpty() && f.backend.chunks.size() == uploads,
                    "Silenced session dispatched stale response/audio");
            f.backend.command = ""; AudioRecord.tone = 888;
            AudioRecord.backlogBlocks.set(10); AudioRecord.silenced = false;
            f.await(() -> f.backend.chunks.size() > uploads);
            check(f.backend.starts.get() == 2 && AudioRecord.created.get() == 1, "Recovery did not create only a fresh HTTP session");
            ApiClient.Chunk last = null; for (ApiClient.Chunk chunk : f.backend.chunks) last = chunk;
            check(last.sequence == 0, "Recovery reused old PCM sequence"); onlyTone(last.pcm, 888);
            check(f.commands.isEmpty() && f.errors.isEmpty(), "Silencing was treated as a permanent capture failure");
        }
    }
    private static void queuedCommandCannotCrossSilencing() throws Exception {
        try (Fixture f = new Fixture()) {
            f.backend.holdUpload = true; f.backend.command = "queued-command";
            f.voice.startReply(f.client, "queued"); f.await(() -> !f.backend.chunks.isEmpty());
            f.backend.holdUpload = false;
            long until = System.nanoTime() + 2000000000L;
            while (f.voice.isRunning() && System.nanoTime() < until) Thread.sleep(5);
            check(!f.voice.isRunning(), "Command was not queued for delivery");
            AudioRecord.silenced = true;
            f.handler.drain();
            f.await(f.voice::isMicrophoneBlocked);
            check(f.commands.isEmpty() && f.voice.isReplyFor("queued"), "Queued command crossed microphone interruption");
            f.backend.command = ""; AudioRecord.silenced = false;
            f.await(() -> f.backend.starts.get() == 2);
            check(f.commands.isEmpty(), "Revoked queued command was revived");
        }
    }
    private static void silenceAndRecoveryKeepOriginalReplyDeadline() throws Exception {
        try (Fixture f = new Fixture()) {
            AudioRecord.silenced = true;
            f.voice.startReply(f.client, "never-available");
            f.await(() -> f.states.contains("microphone_blocked"));
            SystemClock.advance(21000);
            f.await(() -> f.errors.size() == 1);
            check(f.errors.get(0) instanceof PcmTransport.ExpiredException && f.backend.starts.get() == 0,
                    "Initial silence extended the original offer window");
            AudioRecord.silenced = false;
            f.await(f.voice::isMicrophoneReady);
            check(!f.voice.isRunning() && f.backend.starts.get() == 0, "Expired blocked offer restarted on recovery");
        }
        try (Fixture f = new Fixture()) {
            f.backend.remaining = 3;
            f.voice.startReply(f.client, "short-server-window");
            f.await(() -> !f.backend.chunks.isEmpty());
            AudioRecord.silenced = true; f.await(f.voice::isMicrophoneBlocked);
            SystemClock.advance(1500);
            f.backend.remaining = 20; AudioRecord.silenced = false;
            f.await(() -> f.backend.starts.get() == 2);
            SystemClock.advance(2000);
            f.await(() -> f.errors.size() == 1);
            check(f.errors.get(0) instanceof PcmTransport.ExpiredException && f.commands.isEmpty(),
                    "Recovery extended the shorter server deadline");
            check(AudioRecord.created.get() == 1, "Deadline recovery reopened capture");
        }
    }
    private static void pausedCapturePolicyDoesNotRestartRecognition() throws Exception {
        try (Fixture f = new Fixture()) {
            f.voice.start(f.client); f.await(() -> !f.backend.chunks.isEmpty());
            f.voice.pauseRecognition(); f.handler.drain();
            int states = f.states.size(), sessions = f.backend.starts.get();
            AudioRecord.silenced = true; f.await(f.voice::isMicrophoneBlocked);
            AudioRecord.silenced = false; f.await(f.voice::isMicrophoneReady);
            check(f.states.size() == states && f.backend.starts.get() == sessions && !f.voice.isRunning(),
                    "Policy monitor overwrote paused UI or restarted recognition");
            AudioRecord.silenced = true; f.await(f.voice::isMicrophoneBlocked);
            f.voice.startReply(f.client, "blocked-before-stop");
            f.await(() -> f.states.contains("microphone_blocked"));
            f.voice.stop(); states = f.states.size(); AudioRecord.silenced = false;
            f.handler.drain();
            check(AudioRecord.live.get() == 0 && !f.voice.isRunning() && !f.voice.isMicrophoneBlocked()
                    && f.states.size() == states && f.backend.starts.get() == sessions,
                    "Stopped blocked recorder leaked or recovered its old owner");
        }
    }
    private static void oldAndroidAndQuietAudioRemainUsable() throws Exception {
        try (Fixture f = new Fixture()) {
            Build.VERSION.SDK_INT = 26; AudioRecord.silenced = true;
            f.voice.start(f.client); f.await(() -> !f.backend.chunks.isEmpty());
            check(f.voice.isMicrophoneReady() && !f.voice.isMicrophoneBlocked() && AudioRecord.configurationChecks.get() == 0,
                    "Old Android called an unsupported recording API");
        }
        try (Fixture f = new Fixture()) {
            AudioRecord.tone = 0; AudioRecord.configurationUnavailable = true;
            f.voice.start(f.client); f.await(() -> !f.backend.chunks.isEmpty());
            check(f.voice.isMicrophoneReady() && !f.voice.isMicrophoneBlocked() && f.errors.isEmpty(),
                    "Ordinary quiet PCM was incorrectly classified as policy silence");
        }
    }
    private static void onlyTone(byte[] pcm, int expected) {
        for (int i = 0; i < pcm.length; i += 2)
            check(((pcm[i] & 255) | ((pcm[i + 1] & 255) << 8)) == expected, "Previous channel audio leaked");
    }
    private static void check(boolean condition, String reason) { if (!condition) throw new AssertionError(reason); }
}
