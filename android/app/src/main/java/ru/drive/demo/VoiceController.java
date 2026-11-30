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
import java.util.concurrent.ArrayBlockingQueue;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.TimeUnit;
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

    private static final class Frame {
        final byte[] pcm;
        final long capturedAt;
        Frame(byte[] pcm) { this.pcm = pcm; this.capturedAt = SystemClock.elapsedRealtime(); }
    }
    private static final class Run {
        final ApiClient client;
        final ArrayBlockingQueue<Frame> frames = new ArrayBlockingQueue<>(3);
        final AtomicBoolean failed = new AtomicBoolean();
        volatile boolean cancelled;
        AudioRecord recorder;
        Run(ApiClient client) { this.client = client.fork(); }

        synchronized void cancel() {
            cancelled = true;
            client.cancelAll();
            frames.clear();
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
        stop();
        Run run = new Run(client);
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
        try {
            if (run.cancelled) return;
            if (context.checkSelfPermission(Manifest.permission.RECORD_AUDIO) != PackageManager.PERMISSION_GRANTED)
                throw new SecurityException("Нужен доступ к микрофону в настройках приложения");
            JSONObject created = run.client.startVoice();
            sessionId = created.getString("session_id");
            if (run.cancelled) return;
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
            state(run, "waiting_wake", "", false);
            workers.submit(() -> capture(run, recorder));
            int sequence = 0;
            while (!run.cancelled) {
                Frame frame = run.frames.poll(1000, TimeUnit.MILLISECONDS);
                if (frame == null) continue;
                if (SystemClock.elapsedRealtime() - frame.capturedAt > 1800)
                    throw new IOException("Сеть не успевает передавать голос. Подойдите ближе к Wi-Fi и повторите.");
                JSONObject result = run.client.voiceChunk(sessionId, sequence, frame.pcm);
                sequence++;
                if (run.cancelled) return;
                String command = result.isNull("command") ? "" : result.optString("command", "").trim();
                if (!command.isEmpty()) {
                    // Release the microphone before notifying the UI: it will request and play a spoken answer.
                    run.cancel();
                    handler.post(() -> {
                        if (active != run) return;
                        active = null;
                        listener.onCommand(command);
                    });
                    return;
                }
                String state = "timeout".equals(result.optString("reason")) ? "timeout" : result.optString("state", "waiting_wake");
                state(run, state, result.optString("heard", ""), result.optBoolean("wake_detected"));
            }
        } catch (Exception error) {
            if (!run.cancelled) fail(run, error);
        } finally {
            run.cancel();
            if (sessionId != null) {
                try { run.client.fork().endVoice(sessionId); } catch (Exception ignored) { }
            }
        }
    }

    private void capture(Run run, AudioRecord recorder) {
        try {
            while (!run.cancelled) {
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
                if (!run.frames.offer(new Frame(pcm)))
                    throw new IOException("Сеть не успевает передавать голос. Подойдите ближе к Wi-Fi и повторите.");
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
