package android.media.audiofx;
import java.util.concurrent.atomic.AtomicInteger;
public final class NoiseSuppressor {
    public static volatile boolean available = true;
    public static final AtomicInteger live = new AtomicInteger();
    private boolean released;
    public static boolean isAvailable() { return available; }
    public static NoiseSuppressor create(int session) { live.incrementAndGet(); return new NoiseSuppressor(); }
    public int setEnabled(boolean enabled) { return 0; }
    public synchronized void release() { if (!released) { released = true; live.decrementAndGet(); } }
}
