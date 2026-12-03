package android.media;
public final class AudioRecordingConfiguration {
    private final boolean silenced;
    AudioRecordingConfiguration(boolean silenced) { this.silenced = silenced; }
    public boolean isClientSilenced() { return silenced; }
}
