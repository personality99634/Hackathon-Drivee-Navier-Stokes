package ru.drive.demo;

import android.Manifest;
import android.content.Context;
import android.content.pm.PackageManager;
import android.media.AudioFormat;
import android.media.AudioRecord;
import android.media.AudioRecordingConfiguration;
import android.media.MediaRecorder;
import android.media.audiofx.AcousticEchoCanceler;
import android.media.audiofx.AudioEffect;
import android.media.audiofx.NoiseSuppressor;
import android.os.Handler;
import android.os.Build;
import android.os.SystemClock;
import android.util.Log;
import org.json.JSONObject;
import java.io.IOException;
import java.net.ProtocolException;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.function.BooleanSupplier;
import java.util.function.Supplier;

/** Foreground microphone transport. Wake phrase and transcription are processed by the paired server. */
final class VoiceController {
    interface Listener {
        void onState(String state, String heard, boolean wakeDetected);
        void onCommand(String command);
        void onError(Exception error);
    }

    private static final int SAMPLE_RATE = 16000;
    private static final int FRAME_SAMPLES = PcmTransport.FRAME_BYTES / 2; // 200 ms, PCM16 little endian.
    private static final int CAPTURE_BUFFER_BYTES = 32000; // Keep one second of hardware capacity independent of HTTP frames.
    private static final int READ_SAMPLES = 320; // 20 ms: discard only the boundary block when changing channels.
    private static final String AUDIO_LOG = "DriverAudio";
    private final Context context;
    private final Handler handler;
    private final Listener listener;
    private final ExecutorService workers = Executors.newCachedThreadPool();
    private volatile Run active;
    private volatile Input microphone;
    private volatile boolean closed;

    /** One offer deadline survives every capture-policy interruption and HTTP session. */
    private static final class ReplyWindow {
        volatile long expiresAt = SystemClock.elapsedRealtime() + 20000;
        Runnable timeout;
    }

    private static final class Run {
        final ApiClient client;
        final String smartOfferId;
        final ReplyWindow replyWindow;
        final PcmTransport transport = new PcmTransport(SystemClock::elapsedRealtime);
        final AtomicBoolean failed = new AtomicBoolean();
        volatile boolean cancelled, commandPending;
        long healthySince;
        boolean reportedHealthy;
        Run(ApiClient client, String smartOfferId, ReplyWindow replyWindow) {
            this.client = client.fork();
            this.smartOfferId = smartOfferId;
            this.replyWindow = replyWindow;
        }

        long deadline() { return replyWindow == null ? Long.MAX_VALUE : replyWindow.expiresAt; }

        synchronized void cancel() {
            cancelled = true;
            client.close();
            transport.cancel();
        }
    }

    /** Hardware capture outlives individual wake/reply HTTP sessions, but never the foreground owner. */
    private static final class Input {
        final CountDownLatch started = new CountDownLatch(1);
        volatile boolean cancelled, ready, blocked;
        long nextAvailabilityCheck;
        volatile Exception failure;
        AudioRecord recorder;
        AudioEffect echoCanceler;
        AudioEffect noiseSuppressor;

        synchronized void release() {
            cancelled = true;
            ready = false;
            if (recorder != null) {
                try { recorder.stop(); } catch (Exception ignored) { }
            }
            if (echoCanceler != null) {
                try { echoCanceler.release(); } catch (Exception ignored) { }
                echoCanceler = null;
            }
            if (noiseSuppressor != null) {
                try { noiseSuppressor.release(); } catch (Exception ignored) { }
                noiseSuppressor = null;
            }
            if (recorder != null) {
                try { recorder.release(); } catch (Exception ignored) { }
                recorder = null;
            }
            started.countDown();
            notifyAll();
        }
    }

    VoiceController(Context context, Handler handler, Listener listener) {
        this.context = context.getApplicationContext();
        this.handler = handler;
        this.listener = listener;
    }

    boolean isRunning() { Run run = active; return run != null && !run.cancelled; }
    boolean isReplyFor(String offerId) {
        Run run = active;
        return run != null && !run.cancelled && offerId != null && offerId.equals(run.smartOfferId);
    }
    boolean isMicrophoneReady() {
        Input input = microphone;
        return input != null && input.ready && !input.blocked && !input.cancelled;
    }
    boolean isMicrophoneBlocked() {
        Input input = microphone;
        return input != null && input.blocked && !input.cancelled;
    }

    synchronized void start(ApiClient client) {
        if (closed || (isRunning() && active.smartOfferId == null)) return;
        begin(client, null);
    }

    /** One offer-authorized reply channel; capture stays live while the announcement plays. */
    synchronized void startReply(ApiClient client, String offerId) {
        if (closed) return;
        if (offerId == null || offerId.isEmpty()) throw new IllegalArgumentException("Нет смарт-уведомления");
        if (isReplyFor(offerId)) return;
        begin(client, offerId);
    }

    private void begin(ApiClient client, String offerId) {
        pauseRecognition();
        ReplyWindow window = offerId == null ? null : new ReplyWindow();
        Run run = new Run(client, offerId, window);
        active = run;
        if (window != null) {
            window.timeout = () -> {
                synchronized (VoiceController.this) {
                    Run current = active;
                    if (current != null && current.replyWindow == window && !current.cancelled)
                        fail(current, new PcmTransport.ExpiredException());
                }
            };
            scheduleDeadline(window);
        }
        listener.onState("connecting", "", false);
        Input input = microphone;
        if (input == null || input.cancelled) {
            input = new Input();
            microphone = input;
            final Input opened = input;
            workers.submit(() -> capture(opened));
        }
        final Input currentInput = input;
        if (input.blocked) availabilityState(run, input, true);
        workers.submit(() -> stream(run, currentInput));
    }

    /** Pause recognition/network only. Captured audio is discarded, never saved for a later request. */
    synchronized void pauseRecognition() {
        Run previous = active;
        active = null;
        if (previous != null) { clearDeadline(previous); previous.cancel(); }
    }

    /** Release the microphone synchronously when leaving the foreground or disabling voice. */
    synchronized void stop() {
        pauseRecognition();
        Input previous = microphone;
        microphone = null;
        if (previous != null) previous.release();
    }

    synchronized void close() { closed = true; stop(); workers.shutdownNow(); }

    private void stream(Run run, Input input) {
        String sessionId = null;
        try {
            if (run.cancelled) return;
            input.started.await();
            if (run.cancelled || input.cancelled) return;
            if (input.failure != null) throw input.failure;
            if (!input.ready) throw new IOException("Не удалось открыть микрофон");
            synchronized (input) {
                while (input.blocked && !input.cancelled && !run.cancelled) {
                    if (SystemClock.elapsedRealtime() >= run.deadline()) throw new PcmTransport.ExpiredException();
                    input.wait(250);
                }
            }
            if (run.cancelled || input.cancelled) return;
            if (SystemClock.elapsedRealtime() >= run.deadline()) throw new PcmTransport.ExpiredException();
            // Early replies already enter the bounded PCM queue while HTTP creates its session.
            state(run, "buffering", "", false);
            long sessionRequestStarted = SystemClock.elapsedRealtime();
            JSONObject created = run.smartOfferId == null ? run.client.startVoice() : run.client.startVoice(run.smartOfferId);
            sessionId = created.getString("session_id");
            final String currentSession = sessionId;
            if (run.replyWindow != null) tightenDeadline(run.replyWindow, sessionRequestStarted
                    + (long)(Math.max(0, Math.min(20, created.optDouble("remaining_seconds", 0))) * 1000));
            if (run.cancelled) return;
            if (SystemClock.elapsedRealtime() >= run.deadline()) throw new PcmTransport.ExpiredException();
            state(run, created.optString("state", "waiting_wake"), "", false);
            while (!run.cancelled) {
                if (SystemClock.elapsedRealtime() >= run.deadline())
                    throw new PcmTransport.ExpiredException();
                PcmTransport.Batch batch = run.transport.awaitBatch(500);
                if (batch == null) continue;
                JSONObject result = run.transport.upload(batch, run.deadline(), (sequence, pcm, timeout) -> {
                    JSONObject response = run.client.voiceChunk(currentSession, sequence, pcm, timeout);
                    if (response.optInt("next_sequence", -1) != sequence + 1)
                        throw new ProtocolException("Сервер не подтвердил передачу голоса. Повторите запрос.");
                    return response;
                }, error -> PcmTransport.retryableFailure(
                        error instanceof ApiClient.ApiException ? ((ApiClient.ApiException)error).status : 0, error),
                        (delayed, retrying) -> {
                            if (retrying) { run.healthySince = 0; run.reportedHealthy = false; }
                            if (delayed) state(run, "transport_delayed", "", false);
                        });
                checkAvailability(input, true);
                if (run.cancelled) return;
                if (SystemClock.elapsedRealtime() >= run.deadline()) throw new PcmTransport.ExpiredException();
                long acknowledgedAt = SystemClock.elapsedRealtime();
                if (run.healthySince == 0) run.healthySince = acknowledgedAt;
                if (!run.reportedHealthy && acknowledgedAt - run.healthySince >= 20000) {
                    run.reportedHealthy = true;
                    state(run, "transport_recovered", "", false);
                }
                String command = result.isNull("command") ? "" : result.optString("command", "").trim();
                if (!command.isEmpty()) {
                    // Finish this channel, keeping hardware capture warm for the next foreground action.
                    run.commandPending = true;
                    run.cancel();
                    handler.post(() -> {
                        synchronized (VoiceController.this) {
                            checkAvailability(input, true);
                            if (active != run) return;
                            active = null;
                            clearDeadline(run);
                            if (SystemClock.elapsedRealtime() >= run.deadline()) listener.onError(new PcmTransport.ExpiredException());
                            else listener.onCommand(command);
                        }
                    });
                    return;
                }
                String reason = result.optString("reason");
                String state = "timeout".equals(reason) || "clarify".equals(reason)
                        ? reason : result.optString("state", "waiting_wake");
                state(run, state, result.optString("heard", ""), result.optBoolean("wake_detected"));
            }
        } catch (Exception error) {
            if (!run.cancelled) fail(run, error);
        } finally {
            run.cancel();
            if (sessionId != null) {
                ApiClient cleanup = run.client.fork();
                try { cleanup.endVoice(sessionId); } catch (Exception ignored) { }
                finally { cleanup.close(); }
            }
        }
    }

    private void capture(Input input) {
        try {
            if (context.checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED)
                throw new SecurityException("Нужен доступ к микрофону в настройках приложения");
            int minimum = AudioRecord.getMinBufferSize(SAMPLE_RATE, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT);
            if (minimum <= 0) throw new IOException("Микрофон не поддерживает запись 16 кГц");
            final AudioRecord recorder;
            final Run initialOwner;
            final int drainLimit;
            synchronized (input) {
                if (input.cancelled) return;
                recorder = new AudioRecord(MediaRecorder.AudioSource.VOICE_COMMUNICATION, SAMPLE_RATE,
                        AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT, Math.max(minimum * 2, CAPTURE_BUFFER_BYTES));
                input.recorder = recorder;
                if (recorder.getState() != AudioRecord.STATE_INITIALIZED) throw new IOException("Не удалось открыть микрофон");
                // Effects are device capabilities: unsupported or failed effects must not prevent capture.
                input.echoCanceler = configureEffect("AEC", AcousticEchoCanceler::isAvailable,
                        () -> AcousticEchoCanceler.create(recorder.getAudioSessionId()));
                input.noiseSuppressor = configureEffect("NS", NoiseSuppressor::isAvailable,
                        () -> NoiseSuppressor.create(recorder.getAudioSessionId()));
                initialOwner = active;
                drainLimit = Math.max(READ_SAMPLES, recorder.getBufferSizeInFrames());
                recorder.startRecording();
                if (recorder.getRecordingState() != AudioRecord.RECORDSTATE_RECORDING)
                    throw new IOException("Микрофон занят другим приложением");
                input.blocked = clientSilenced(recorder, false);
                input.ready = true;
                try {
                    audioDiagnostic("capture source=VOICE_COMMUNICATION sampleRate=" + recorder.getSampleRate()
                            + " channels=" + recorder.getChannelCount() + " encoding=PCM16 packetBytes="
                            + PcmTransport.FRAME_BYTES + " bufferFrames=" + recorder.getBufferSizeInFrames());
                } catch (RuntimeException unavailable) { audioDiagnostic("capture format=unknown"); }
                input.started.countDown();
            }
            if (input.blocked) availabilityState(active, input, true);
            short[] samples = new short[READ_SAMPLES];
            byte[] pcm = new byte[FRAME_SAMPLES * 2];
            Run frameOwner = initialOwner;
            int filled = 0;
            long capturedAt = 0;
            while (!input.cancelled) {
                checkAvailability(input, false);
                Run owner = active;
                if (input.blocked || (owner != null && owner.cancelled)) owner = null;
                if (frameOwner != owner) {
                    frameOwner = owner; filled = 0;
                    // A suspended capture thread can leave old PCM in AudioRecord's native buffer.
                    // Drain that bounded backlog at the mode boundary, keeping the recorder running.
                    int drained = 0;
                    while (drained < drainLimit && !input.cancelled) {
                        int count = recorder.read(samples, 0, Math.min(samples.length, drainLimit - drained), AudioRecord.READ_NON_BLOCKING);
                        if (count < 0) throw new IOException("Запись микрофона прервалась (" + count + ")");
                        if (count == 0) break;
                        drained += count;
                    }
                    if (input.cancelled) return;
                    if (owner != active && !(owner == null && active != null && active.cancelled)) continue;
                }
                long readStarted = SystemClock.elapsedRealtime();
                int count = recorder.read(samples, 0, samples.length, AudioRecord.READ_BLOCKING);
                if (input.cancelled) return;
                if (count <= 0) throw new IOException("Запись микрофона прервалась (" + count + ")");
                checkAvailability(input, false);
                // Audio crossing a session change belongs to neither request. Paused audio is discarded.
                if (owner == null || owner.cancelled || owner != active || input.blocked) {
                    filled = 0; continue;
                }
                if (filled == 0) capturedAt = readStarted;
                for (int i = 0; i < count; i++) {
                    pcm[filled++] = (byte)(samples[i] & 0xff);
                    pcm[filled++] = (byte)((samples[i] >>> 8) & 0xff);
                    if (filled == pcm.length) {
                        try { owner.transport.enqueue(pcm, capturedAt); }
                        catch (Exception error) { if (!owner.cancelled) fail(owner, error); }
                        pcm = new byte[FRAME_SAMPLES * 2]; filled = 0;
                        capturedAt = readStarted;
                    }
                }
            }
        } catch (Exception error) {
            input.failure = error;
            if (!input.cancelled) failCapture(input, error);
        } finally {
            input.release();
        }
    }

    /** Capability and actual effect state only: never PCM, recognised text or credentials. */
    private static AudioEffect configureEffect(String name, BooleanSupplier supported, Supplier<AudioEffect> create) {
        Boolean available = null, enabled = null;
        Integer status = null;
        AudioEffect effect = null;
        String failure = "none";
        try {
            available = supported.getAsBoolean();
            if (available) effect = create.get();
            if (effect != null) {
                try { status = effect.setEnabled(true); }
                catch (RuntimeException error) { failure = "set:" + error.getClass().getSimpleName(); }
                // A successful setEnabled call is not proof that the hardware enabled the effect.
                try { enabled = effect.getEnabled(); }
                catch (RuntimeException error) {
                    failure = ("none".equals(failure) ? "" : failure + ";") + "get:" + error.getClass().getSimpleName();
                }
            }
        } catch (RuntimeException error) { failure = "create:" + error.getClass().getSimpleName(); }
        audioDiagnostic("effect=" + name + " available=" + (available == null ? "unknown" : available)
                + " created=" + (effect != null) + " setEnabledStatus=" + (status == null ? "not_available" : status)
                + " enabled=" + (enabled == null ? "unknown" : enabled) + " error=" + failure);
        return effect;
    }

    private static void audioDiagnostic(String message) {
        try { Log.i(AUDIO_LOG, message); } catch (RuntimeException ignored) { }
    }

    private synchronized void failCapture(Input input, Exception error) {
        if (microphone != input || input.cancelled) return;
        microphone = null;
        input.release();
        Run run = active;
        if (run != null) fail(run, error);
    }

    private static boolean clientSilenced(AudioRecord recorder, boolean previous) {
        if (Build.VERSION.SDK_INT < 29) return false;
        try {
            AudioRecordingConfiguration configuration = recorder.getActiveRecordingConfiguration();
            return configuration == null ? previous : configuration.isClientSilenced();
        } catch (RuntimeException unavailable) { return previous; }
    }

    /** Android may return successful reads containing policy-inserted silence. Observe its flag,
     * never infer capture policy from quiet PCM. Poll at 250 ms, and verify completed responses. */
    private synchronized void checkAvailability(Input input, boolean force) {
        if (microphone != input || input.cancelled || !input.ready) return;
        long now = SystemClock.elapsedRealtime();
        if (!force && now < input.nextAvailabilityCheck) return;
        input.nextAvailabilityCheck = now + 250;
        boolean blocked = clientSilenced(input.recorder, input.blocked);
        if (blocked == input.blocked) return;
        input.blocked = blocked;
        Run run = active;
        if (run == null || (run.cancelled && !run.commandPending)) return;
        if (blocked) {
            // A new identity revokes every queued PCM frame, HTTP response and UI callback.
            Run waiting = new Run(run.client, run.smartOfferId, run.replyWindow);
            active = waiting;
            run.cancel();
            availabilityState(waiting, input, true);
            workers.submit(() -> stream(waiting, input));
        } else {
            availabilityState(run, input, false);
            synchronized (input) { input.notifyAll(); }
        }
    }

    private void availabilityState(Run run, Input input, boolean blocked) {
        if (run == null) return;
        handler.post(() -> {
            synchronized (VoiceController.this) {
                if (active == run && !run.cancelled && microphone == input && !input.cancelled && input.blocked == blocked)
                    listener.onState(blocked ? "microphone_blocked" : "microphone_recovered", "", false);
            }
        });
    }

    private void scheduleDeadline(ReplyWindow window) {
        handler.removeCallbacks(window.timeout);
        handler.postDelayed(window.timeout, Math.max(1, window.expiresAt - SystemClock.elapsedRealtime()));
    }

    private synchronized void tightenDeadline(ReplyWindow window, long expiresAt) {
        window.expiresAt = Math.min(window.expiresAt, expiresAt);
        Run current = active;
        if (current != null && current.replyWindow == window && !current.cancelled) scheduleDeadline(window);
    }

    private void clearDeadline(Run run) {
        if (run.replyWindow != null) handler.removeCallbacks(run.replyWindow.timeout);
    }

    private void state(Run run, String state, String heard, boolean wakeDetected) {
        handler.post(() -> {
            synchronized (VoiceController.this) {
                if (active == run && !run.cancelled && !isMicrophoneBlocked()) listener.onState(state, heard, wakeDetected);
            }
        });
    }

    private void fail(Run run, Exception error) {
        if (!run.failed.compareAndSet(false, true)) return;
        run.cancel();
        handler.post(() -> {
            synchronized (VoiceController.this) {
                if (active != run) return;
                active = null;
                clearDeadline(run);
                listener.onError(error);
            }
        });
    }
}
