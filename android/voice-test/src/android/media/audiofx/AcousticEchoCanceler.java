package android.media.audiofx;
import java.util.concurrent.atomic.AtomicInteger;
public final class AcousticEchoCanceler extends AudioEffect {
    public static volatile boolean available = true;
    public static volatile boolean nullOnCreate, failCreate, failSet, failGet, ignoreEnable;
    public static volatile int enableStatus;
    public static final AtomicInteger live = new AtomicInteger();
    private boolean released;
    public static boolean isAvailable() { return available; }
    public static AcousticEchoCanceler create(int session) {
        if (failCreate) throw new IllegalStateException("Effect creation failed");
        if (nullOnCreate) return null;
        live.incrementAndGet(); return new AcousticEchoCanceler();
    }
    public int setEnabled(boolean value) {
        if (failSet) throw new IllegalStateException("Effect enable failed");
        if (enableStatus == 0 && !ignoreEnable) enabled = value;
        return enableStatus;
    }
    public boolean getEnabled() {
        if (failGet) throw new IllegalStateException("Effect query failed");
        return enabled;
    }
    public synchronized void release() { if (!released) { released = true; live.decrementAndGet(); } }
    public static void reset() {
        available = true; nullOnCreate = failCreate = failSet = failGet = ignoreEnable = false; enableStatus = 0;
    }
}
