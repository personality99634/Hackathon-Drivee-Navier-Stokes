package android.util;
import java.util.concurrent.ConcurrentLinkedQueue;
public final class Log {
    public static final ConcurrentLinkedQueue<String> entries = new ConcurrentLinkedQueue<>();
    public static int i(String tag, String message) { entries.add(tag + ": " + message); return 0; }
}
