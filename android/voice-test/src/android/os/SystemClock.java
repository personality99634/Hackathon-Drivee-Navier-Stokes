package android.os;
public final class SystemClock {
    private static volatile long offset;
    public static long elapsedRealtime() { return System.nanoTime() / 1000000 + offset; }
    public static void advance(long ms) { offset += ms; }
    public static void reset() { offset = 0; }
}
