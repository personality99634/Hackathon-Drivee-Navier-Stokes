package ru.drive.demo;

/**
 * Keeps trip navigation locked until separate session/card reads agree.
 *
 * The owner checks driver/run identity and calls applySnapshot only with a
 * successfully fetched pair. Network errors deliberately leave this state
 * untouched, including when a mutation may already have reached the server.
 */
public final class TripScreenState {
    private boolean locked;
    private boolean pending;

    public void beginMutation() {
        locked = true;
        pending = true;
    }

    /** Returns false when session and order card may span a replay transition. */
    public boolean applySnapshot(String status, String activeOrderId, String acceptedCardId) {
        String active = normalized(activeOrderId);
        String card = normalized(acceptedCardId);
        boolean onTrip = "on_trip".equals(normalized(status));
        boolean hasActive = !active.isEmpty();
        boolean coherent = onTrip == hasActive && active.equals(card);
        if (!coherent) {
            locked = locked || onTrip || hasActive || !card.isEmpty();
            pending = true;
            return false;
        }
        locked = hasActive;
        pending = false;
        return true;
    }

    public boolean isLocked() {
        return locked;
    }

    public boolean isPending() {
        return pending;
    }

    /** Clears all trip knowledge when the owning driver/run is explicitly reset. */
    public void reset() {
        locked = false;
        pending = false;
    }

    private static String normalized(String value) {
        if (value == null) return "";
        String trimmed = value.trim();
        return "null".equals(trimmed) ? "" : trimmed;
    }
}
