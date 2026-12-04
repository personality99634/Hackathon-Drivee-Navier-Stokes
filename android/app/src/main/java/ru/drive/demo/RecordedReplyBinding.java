package ru.drive.demo;

/** A short reply belongs to the visible offer or an actually narrated feed item. */
final class RecordedReplyBinding {
    /** The receipt's absolute deadline must not be restarted when HTTP arrives. */
    static double acknowledgedDeadline(double expiresAt, double replyDeadline) {
        if (!Double.isFinite(expiresAt) || !Double.isFinite(replyDeadline) || replyDeadline <= 0) return 0;
        return Math.max(0, Math.min(expiresAt, replyDeadline));
    }

    static String contextId(String notificationContextId, String utteranceId) {
        String context = ConnectionIdentity.clean(notificationContextId);
        return context.isEmpty() ? ConnectionIdentity.clean(utteranceId) : context;
    }

    static boolean matches(String replyId, boolean popupVisible, String popupContextId) {
        String id = ConnectionIdentity.clean(replyId);
        return !id.isEmpty() && (!popupVisible || id.equals(ConnectionIdentity.clean(popupContextId)));
    }

    static boolean canReply(String replyId, double deadline, double now, boolean popupVisible, String popupContextId) {
        return Double.isFinite(deadline) && Double.isFinite(now) && deadline > now
                && matches(replyId, popupVisible, popupContextId);
    }

    static boolean passiveListening(boolean replyChannel, String state, String heard, String previousHeard) {
        return replyChannel && "listening".equals(state)
                && (heard == null || heard.trim().isEmpty())
                && (previousHeard == null || previousHeard.trim().isEmpty());
    }

    /** A poll can shorten the visible window, never reopen or extend its local TTL. */
    static double popupDeadline(String runId, String popupRunId, double expiresAt, double now, double remainingMs) {
        String run = ConnectionIdentity.clean(runId);
        if (run.isEmpty() || !run.equals(ConnectionIdentity.clean(popupRunId))
                || !Double.isFinite(expiresAt) || !Double.isFinite(now) || !Double.isFinite(remainingMs)
                || expiresAt <= now || remainingMs <= 0) return 0;
        return Math.min(expiresAt, now + Math.min(30000, remainingMs));
    }
}
