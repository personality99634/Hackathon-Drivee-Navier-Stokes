package ru.drive.demo;

/** Binds one spoken command to the screen on which it began, not a later feed. */
final class VoiceUiGuard {
    static final long MAX_AGE_MS = 30000;
    final String run, screen, selected, current, queued;
    final int generation, revision;
    final long capturedAt;
    private boolean consumed;

    VoiceUiGuard(String run, String screen, String selected, String current, String queued,
                 int generation, int revision, long capturedAt) {
        this.run = run; this.screen = screen; this.selected = selected; this.current = current;
        this.queued = queued; this.generation = generation; this.revision = revision;
        this.capturedAt = capturedAt;
    }

    boolean matches(String run, String screen, String selected, String current, String queued,
                    int generation, int revision, long now) {
        return !consumed && now >= capturedAt && now - capturedAt <= MAX_AGE_MS
                && this.run.equals(run) && this.screen.equals(screen)
                && this.selected.equals(selected) && this.current.equals(current)
                && this.queued.equals(queued) && this.generation == generation && this.revision == revision;
    }

    boolean consume() {
        if (consumed) return false;
        consumed = true;
        return true;
    }

    String adviceTarget(boolean explicit, String resolved) {
        // An explicit selector must never fall back to another selected trip.
        return explicit ? (resolved == null ? "" : resolved) : selected.isEmpty() ? current : selected;
    }
}
