package android.media.audiofx;
public class AudioEffect {
    protected boolean enabled;
    public int setEnabled(boolean value) { enabled = value; return 0; }
    public boolean getEnabled() { return enabled; }
    public void release() { }
}
