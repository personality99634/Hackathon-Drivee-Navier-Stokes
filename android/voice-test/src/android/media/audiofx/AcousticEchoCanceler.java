package android.media.audiofx;
import java.util.concurrent.atomic.AtomicInteger;
public final class AcousticEchoCanceler {
    public static volatile boolean available = true;
    public static final AtomicInteger live = new AtomicInteger();
    private boolean released;
    public static boolean isAvailable() { return available; }
    public static AcousticEchoCanceler create(int session) { live.incrementAndGet(); return new AcousticEchoCanceler(); }
    public int setEnabled(boolean enabled) { return 0; }
    public synchronized void release() { if (!released) { released = true; live.decrementAndGet(); } }
}
