package android.media;
import java.util.concurrent.atomic.AtomicInteger;
public final class MediaPlayer {
    public interface OnCompletionListener { void onCompletion(MediaPlayer player); }
    public interface OnErrorListener { boolean onError(MediaPlayer player, int what, int extra); }
    public static final AtomicInteger starts = new AtomicInteger(), prepared = new AtomicInteger(), releases = new AtomicInteger();
    public static volatile MediaPlayer last;
    public static volatile boolean failStart;
    private OnCompletionListener completion;
    public MediaPlayer() { last = this; }
    public void setAudioAttributes(AudioAttributes value) { }
    public void setDataSource(String path) { }
    public void prepare() { prepared.incrementAndGet(); }
    public void setOnCompletionListener(OnCompletionListener listener) { completion = listener; }
    public void setOnErrorListener(OnErrorListener listener) { }
    public void start() { if (failStart) throw new IllegalStateException("Playback failed"); starts.incrementAndGet(); }
    public void release() { releases.incrementAndGet(); }
    public void complete() { if (completion != null) completion.onCompletion(this); }
    public static void reset() { starts.set(0); prepared.set(0); releases.set(0); last = null; failStart = false; }
}
