package ru.drive.demo;

import android.Manifest;
import android.content.Context;
import android.content.pm.PackageManager;
import android.media.AudioFormat;
import android.media.AudioRecord;
import android.media.MediaRecorder;
import android.media.audiofx.AcousticEchoCanceler;
import android.media.audiofx.NoiseSuppressor;
import android.os.Handler;
import android.os.SystemClock;
import org.json.JSONObject;
import java.io.IOException;
import java.net.ProtocolException;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.atomic.AtomicBoolean;

/** Foreground microphone transport. Wake phrase and transcription are processed by the paired server. */
final class VoiceController {
    interface Listener {
        void onState(String state, String heard, boolean wakeDetected);
        void onCommand(String command);
        void onError(Exception error);
    }

    private static final int SAMPLE_RATE = 16000;
    private static final int FRAME_SAMPLES = 8000; // 500 ms, 16000 bytes PCM16 little endian.
    private static final int READ_SAMPLES = 320; // 20 ms: discard only the boundary block when changing channels.
    private final Context context;
    private final Handler handler;
    private final Listener listener;
    private final ExecutorService workers = Executors.newCachedThreadPool();
    private volatile Run active;
    private volatile Input microphone;
    private volatile boolean closed;

    private static final class Run {
        final ApiClient client;
        final String smartOfferId;
        final PcmTransport transport = new PcmTransport(SystemClock::elapsedRealtime);
        final AtomicBoolean failed = new AtomicBoolean();
        volatile boolean cancelled;
        long healthySince;
        boolean reportedHealthy;
        Run(ApiClient client, String smartOfferId) {
            this.client = client.fork();
            this.smartOfferId = smartOfferId;
        }

        synchronized void cancel() {
            cancelled = true;
            client.close();
            transport.cancel();
        }
    }

    /** Hardware capture outlives individual wake/reply HTTP sessions, but never the foreground owner. */
    private static final class Input {
        final CountDownLatch started = new CountDownLatch(1);
        volatile boolean cancelled, ready;
        volatile Exception failure;
        AudioRecord recorder;
        AcousticEchoCanceler echoCanceler;
        NoiseSuppressor noiseSuppressor;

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
        return input != null && input.ready && !input.cancelled;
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
        Run run = new Run(client, offerId);
        active = run;
        listener.onState("connecting", "", false);
        Input input = microphone;
        if (input == null || input.cancelled) {
            input = new Input();
            microphone = input;
            final Input opened = input;
            workers.submit(() -> capture(opened));
        }
        final Input currentInput = input;
        workers.submit(() -> stream(run, currentInput));
    }

    /** Pause recognition/network only. Captured audio is discarded, never saved for a later request. */
    synchronized void pauseRecognition() {
        Run previous = active;
        active = null;
        if (previous != null) previous.cancel();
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
        Runnable replyTimeout = null;
        try {
            if (run.cancelled) return;
            input.started.await();
            if (run.cancelled || input.cancelled) return;
            if (input.failure != null) throw input.failure;
            if (!input.ready) throw new IOException("Не удалось открыть микрофон");
            // Early replies already enter the bounded PCM queue while HTTP creates its session.
            state(run, "buffering", "", false);
            long sessionRequestStarted = SystemClock.elapsedRealtime();
            JSONObject created = run.smartOfferId == null ? run.client.startVoice() : run.client.startVoice(run.smartOfferId);
            sessionId = created.getString("session_id");
            final String currentSession = sessionId;
            final long replyExpiresAt = run.smartOfferId == null ? Long.MAX_VALUE : sessionRequestStarted
                    + (long)(Math.max(0, Math.min(20, created.optDouble("remaining_seconds", 0))) * 1000);
            if (run.cancelled) return;
            if (SystemClock.elapsedRealtime() >= replyExpiresAt) throw new PcmTransport.ExpiredException();
            if (run.smartOfferId != null) {
                replyTimeout = () -> { if (active == run && !run.cancelled) fail(run, new PcmTransport.ExpiredException()); };
                handler.postDelayed(replyTimeout, Math.max(1, replyExpiresAt - SystemClock.elapsedRealtime()));
            }
            state(run, created.optString("state", "waiting_wake"), "", false);
            while (!run.cancelled) {
                if (SystemClock.elapsedRealtime() >= replyExpiresAt)
                    throw new PcmTransport.ExpiredException();
                PcmTransport.Batch batch = run.transport.awaitBatch(500);
                if (batch == null) continue;
                JSONObject result = run.transport.upload(batch, replyExpiresAt, (sequence, pcm, timeout) -> {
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
                if (run.cancelled) return;
                long acknowledgedAt = SystemClock.elapsedRealtime();
                if (run.healthySince == 0) run.healthySince = acknowledgedAt;
                if (!run.reportedHealthy && acknowledgedAt - run.healthySince >= 20000) {
                    run.reportedHealthy = true;
                    state(run, "transport_recovered", "", false);
                }
                String command = result.isNull("command") ? "" : result.optString("command", "").trim();
                if (!command.isEmpty()) {
                    // Finish this channel, keeping hardware capture warm for the next foreground action.
                    run.cancel();
                    handler.post(() -> {
                        if (active != run) return;
                        active = null;
                        if (SystemClock.elapsedRealtime() >= replyExpiresAt) listener.onError(new PcmTransport.ExpiredException());
                        else listener.onCommand(command);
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
            if (replyTimeout != null) handler.removeCallbacks(replyTimeout);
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
                        AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT, Math.max(minimum * 2, FRAME_SAMPLES * 4));
                input.recorder = recorder;
                if (recorder.getState() != AudioRecord.STATE_INITIALIZED) throw new IOException("Не удалось открыть микрофон");
                // Effects are device capabilities: unsupported or failed effects must not prevent capture.
                try {
                    if (AcousticEchoCanceler.isAvailable()) {
                        input.echoCanceler = AcousticEchoCanceler.create(recorder.getAudioSessionId());
                        if (input.echoCanceler != null) input.echoCanceler.setEnabled(true);
                    }
                } catch (RuntimeException ignored) { }
                try {
                    if (NoiseSuppressor.isAvailable()) {
                        input.noiseSuppressor = NoiseSuppressor.create(recorder.getAudioSessionId());
                        if (input.noiseSuppressor != null) input.noiseSuppressor.setEnabled(true);
                    }
                } catch (RuntimeException ignored) { }
                initialOwner = active;
                drainLimit = Math.max(READ_SAMPLES, recorder.getBufferSizeInFrames());
                recorder.startRecording();
                if (recorder.getRecordingState() != AudioRecord.RECORDSTATE_RECORDING)
                    throw new IOException("Микрофон занят другим приложением");
                input.ready = true;
                input.started.countDown();
            }
            short[] samples = new short[READ_SAMPLES];
            byte[] pcm = new byte[FRAME_SAMPLES * 2];
            Run frameOwner = initialOwner;
            int filled = 0;
            long capturedAt = 0;
            while (!input.cancelled) {
                Run owner = active;
                if (owner != null && owner.cancelled) owner = null;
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
                // Audio crossing a session change belongs to neither request. Paused audio is discarded.
                if (owner == null || owner.cancelled || owner != active) {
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

    private synchronized void failCapture(Input input, Exception error) {
        if (microphone != input || input.cancelled) return;
        microphone = null;
        input.release();
        Run run = active;
        if (run != null) fail(run, error);
    }

    private void state(Run run, String state, String heard, boolean wakeDetected) {
        handler.post(() -> { if (active == run && !run.cancelled) listener.onState(state, heard, wakeDetected); });
    }

    private void fail(Run run, Exception error) {
        if (!run.failed.compareAndSet(false, true)) return;
        run.cancel();
        handler.post(() -> {
            if (active != run) return;
            active = null;
            listener.onError(error);
        });
    }
}
