package ru.drive.demo;

/** Monotonic client clock mapped to server UTC; phone wall-clock settings are irrelevant. */
final class ServerClock {
    private double offset = Double.NaN, uncertainty = Double.POSITIVE_INFINITY;
    private long calibratedAt;
    volatile boolean recorded;

    synchronized void observe(double epochMillis, long sentAt, long receivedAt) {
        if (!Double.isFinite(epochMillis) || epochMillis < 1000000000000.0 || receivedAt < sentAt) return;
        double error = (receivedAt - sentAt) / 2.0;
        // Prefer a narrow interval, refreshing even that estimate every minute.
        if (Double.isFinite(offset) && receivedAt - calibratedAt < 60000 && error > uncertainty) return;
        offset = epochMillis - (sentAt + (receivedAt - sentAt) / 2.0);
        uncertainty = error; calibratedAt = receivedAt;
    }
    synchronized double epochAt(long elapsedMillis) { return Double.isFinite(offset) ? elapsedMillis + offset : Double.NaN; }
    synchronized double uncertaintyMillis() { return uncertainty; }
}
