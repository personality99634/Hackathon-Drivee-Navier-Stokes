package ru.drive.demo;

/** A short reply must refer to the narration of the visible offer, never an older feed item. */
final class RecordedReplyBinding {
    static boolean matches(String spokenId, boolean popupVisible, String popupUtteranceId) {
        String id = ConnectionIdentity.clean(spokenId);
        return !id.isEmpty() && (!popupVisible || id.equals(ConnectionIdentity.clean(popupUtteranceId)));
    }

    static boolean canReply(String spokenId, double deadline, double now, boolean popupVisible, String popupUtteranceId) {
        return Double.isFinite(deadline) && Double.isFinite(now) && deadline > now
                && matches(spokenId, popupVisible, popupUtteranceId);
    }
}
