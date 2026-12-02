package android.os;
import java.util.concurrent.ConcurrentLinkedQueue;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.ScheduledExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.ScheduledFuture;
import java.util.concurrent.TimeUnit;
public final class Handler {
    private final ConcurrentLinkedQueue<Runnable> posted = new ConcurrentLinkedQueue<>();
    private final ConcurrentHashMap<Runnable, ScheduledFuture<?>> delayed = new ConcurrentHashMap<>();
    private final ScheduledExecutorService timer = Executors.newSingleThreadScheduledExecutor(r -> {
        Thread thread = new Thread(r); thread.setDaemon(true); return thread;
    });
    public boolean post(Runnable action) { posted.add(action); return true; }
    public boolean postDelayed(Runnable action, long ms) {
        delayed.put(action, timer.schedule(() -> posted.add(action), ms, TimeUnit.MILLISECONDS)); return true;
    }
    public void removeCallbacks(Runnable action) {
        ScheduledFuture<?> future = delayed.remove(action);
        if (future != null) future.cancel(false);
        posted.remove(action);
    }
    public void drain() { Runnable action; while ((action = posted.poll()) != null) action.run(); }
}
