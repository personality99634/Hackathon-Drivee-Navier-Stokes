package android.media;
import java.util.Arrays;
import java.util.concurrent.atomic.AtomicInteger;
public final class AudioRecord {
    public static final int STATE_INITIALIZED = 1, RECORDSTATE_RECORDING = 3, READ_BLOCKING = 0, READ_NON_BLOCKING = 1;
    public static final AtomicInteger created = new AtomicInteger(), released = new AtomicInteger(),
            live = new AtomicInteger(), reads = new AtomicInteger(), starts = new AtomicInteger();
    public static volatile short tone = 111;
    public static volatile int readError;
    public static volatile int requestedBufferBytes;
    public static volatile int maxBlockingReads = Integer.MAX_VALUE;
    public static volatile boolean failStart;
    public static volatile boolean silenced, configurationUnavailable;
    public static final AtomicInteger configurationChecks = new AtomicInteger();
    public static volatile boolean holdRead, readBlocked;
    public static final AtomicInteger backlogBlocks = new AtomicInteger(), drains = new AtomicInteger();
    private volatile boolean recording, disposed;
    private final int session = created.incrementAndGet();
    private final int sampleRate, channelCount;
    public AudioRecord(int source, int rate, int channels, int format, int size) {
        if (source != MediaRecorder.AudioSource.VOICE_COMMUNICATION) throw new AssertionError("Duplex source");
        if (rate != 16000 || channels != AudioFormat.CHANNEL_IN_MONO || format != AudioFormat.ENCODING_PCM_16BIT)
            throw new AssertionError("PCM format changed");
        sampleRate = rate; channelCount = 1; requestedBufferBytes = size;
        live.incrementAndGet();
    }
    public static int getMinBufferSize(int rate, int channels, int format) { return 640; }
    public int getState() { return STATE_INITIALIZED; }
    public int getAudioSessionId() { return session; }
    public int getSampleRate() { return sampleRate; }
    public int getChannelCount() { return channelCount; }
    public int getBufferSizeInFrames() { return requestedBufferBytes / 2; }
    public int getRecordingState() { return recording ? RECORDSTATE_RECORDING : 1; }
    public AudioRecordingConfiguration getActiveRecordingConfiguration() {
        if (android.os.Build.VERSION.SDK_INT < 29) throw new AssertionError("API 29 call on older Android");
        configurationChecks.incrementAndGet();
        return configurationUnavailable ? null : new AudioRecordingConfiguration(silenced);
    }
    public void startRecording() {
        starts.incrementAndGet();
        if (failStart) throw new IllegalStateException("Mic unavailable");
        recording = true;
    }
    public int read(short[] samples, int offset, int count, int mode) {
        if (mode == READ_BLOCKING) {
            try {
                while ((holdRead || reads.get() >= maxBlockingReads) && recording) { readBlocked = true; Thread.sleep(5); }
                readBlocked = false; Thread.sleep(20);
            } catch (InterruptedException error) { Thread.currentThread().interrupt(); return -3; }
        }
        if (!recording || disposed) return -3;
        if (readError != 0) return readError;
        boolean old = backlogBlocks.getAndUpdate(value -> Math.max(0, value - 1)) > 0;
        if (mode == READ_NON_BLOCKING && !old) return 0;
        if (mode == READ_NON_BLOCKING) drains.incrementAndGet();
        Arrays.fill(samples, offset, offset + count, silenced && android.os.Build.VERSION.SDK_INT >= 29 ? 0 : old ? (short)111 : tone);
        reads.incrementAndGet();
        return count;
    }
    public void stop() { recording = false; }
    public synchronized void release() {
        if (!disposed) { disposed = true; recording = false; released.incrementAndGet(); live.decrementAndGet(); }
    }
    public static void reset() {
        if (live.get() != 0) throw new AssertionError("Leaked recorder");
        created.set(0); released.set(0); starts.set(0); reads.set(0);
        readError = 0; failStart = false; tone = 111; holdRead = false; readBlocked = false;
        requestedBufferBytes = 0; maxBlockingReads = Integer.MAX_VALUE;
        silenced = false; configurationUnavailable = false; configurationChecks.set(0);
        backlogBlocks.set(0); drains.set(0);
    }
}
