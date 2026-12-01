package ru.drive.demo;

import android.Manifest;
import android.content.Context;
import android.content.pm.PackageManager;
import android.media.AudioFormat;
import android.media.AudioRecord;
import android.media.MediaRecorder;
import android.os.Handler;
import android.os.SystemClock;
import org.json.JSONObject;
import java.io.IOException;
import java.net.ProtocolException;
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
    private final Context context;
    private final Handler handler;
    private final Listener listener;
    private final ExecutorService workers = Executors.newCachedThreadPool();
    private volatile Run active;
    private volatile boolean closed;

    private static final class Run {
        final ApiClient client;
        final String smartOfferId;
        final PcmTransport transport = new PcmTransport(SystemClock::elapsedRealtime);
        final AtomicBoolean failed = new AtomicBoolean();
        volatile boolean cancelled;
        long healthySince;
        boolean reportedHealthy;
        AudioRecord recorder;
        Run(ApiClient client, String smartOfferId) {
            this.client = client.fork();
            this.smartOfferId = smartOfferId;
        }

        synchronized void cancel() {
            cancelled = true;
            client.close();
            transport.cancel();
            if (recorder != null) {
                try { recorder.stop(); } catch (Exception ignored) { }
                try { recorder.release(); } catch (Exception ignored) { }
                recorder = null;
            }
        }
    }

    VoiceController(Context context, Handler handler, Listener listener) {
        this.context = context.getApplicationContext();
        this.handler = handler;
        this.listener = listener;
    }

    boolean isRunning() { Run run = active; return run != null && !run.cancelled; }

    void start(ApiClient client) {
        if (closed || isRunning()) return;
        begin(client, null);
    }

    /** A temporary reply channel, authorized by the server for one live offer only.
     * The activity calls this after spoken notification playback has completed.
     */
    void startReply(ApiClient client, String offerId) {
        if (closed) return;
        if (offerId == null || offerId.isEmpty()) throw new IllegalArgumentException("Нет смарт-уведомления");
        begin(client, offerId);
    }

    private void begin(ApiClient client, String offerId) {
        stop();
        Run run = new Run(client, offerId);
        active = run;
        listener.onState("connecting", "", false);
        workers.submit(() -> stream(run));
    }

    /** Stops capture synchronously, before the Activity can leave the foreground or play speech. */
    void stop() {
        Run previous = active;
        active = null;
        if (previous != null) previous.cancel();
    }

    void close() { closed = true; stop(); workers.shutdownNow(); }

    private void stream(Run run) {
        String sessionId = null;
        Runnable replyTimeout = null;
        try {
            if (run.cancelled) return;
            if (context.checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED)
                throw new SecurityException("Нужен доступ к микрофону в настройках приложения");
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
            int minimum = AudioRecord.getMinBufferSize(SAMPLE_RATE, AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT);
            if (minimum <= 0) throw new IOException("Микрофон не поддерживает запись 16 кГц");
            final AudioRecord recorder;
            synchronized (run) {
                if (run.cancelled) return;
                recorder = new AudioRecord(MediaRecorder.AudioSource.VOICE_RECOGNITION, SAMPLE_RATE,
                        AudioFormat.CHANNEL_IN_MONO, AudioFormat.ENCODING_PCM_16BIT, Math.max(minimum * 2, FRAME_SAMPLES * 4));
                run.recorder = recorder;
                if (recorder.getState() != AudioRecord.STATE_INITIALIZED) throw new IOException("Не удалось открыть микрофон");
                recorder.startRecording();
                if (recorder.getRecordingState() != AudioRecord.RECORDSTATE_RECORDING)
                    throw new IOException("Микрофон занят другим приложением");
            }
            state(run, created.optString("state", "waiting_wake"), "", false);
            workers.submit(() -> capture(run, recorder));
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
                    // Release the microphone before notifying the UI: it will request and play a spoken answer.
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
                try { run.client.fork().endVoice(sessionId); } catch (Exception ignored) { }
            }
        }
    }

    private void capture(Run run, AudioRecord recorder) {
        try {
            while (!run.cancelled) {
                long capturedAt = SystemClock.elapsedRealtime();
                short[] samples = new short[FRAME_SAMPLES];
                int filled = 0;
                while (filled < samples.length && !run.cancelled) {
                    int count = recorder.read(samples, filled, samples.length - filled, AudioRecord.READ_BLOCKING);
                    if (count <= 0) throw new IOException("Запись микрофона прервалась (" + count + ")");
                    filled += count;
                }
                if (run.cancelled) return;
                byte[] pcm = new byte[filled * 2];
                for (int i = 0; i < filled; i++) {
                    pcm[i * 2] = (byte)(samples[i] & 0xff);
                    pcm[i * 2 + 1] = (byte)((samples[i] >>> 8) & 0xff);
                }
                run.transport.enqueue(pcm, capturedAt);
            }
        } catch (Exception error) {
            if (!run.cancelled) fail(run, error);
        }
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
