package ru.drive.demo;

public final class RecordedReplyBindingTest {
    public static void main(String[] args) {
        assert RecordedReplyBinding.acknowledgedDeadline(130000, 108000) == 108000;
        assert RecordedReplyBinding.acknowledgedDeadline(105000, 108000) == 105000;
        assert RecordedReplyBinding.acknowledgedDeadline(130000, 130000) == 130000;
        assert RecordedReplyBinding.acknowledgedDeadline(130000, Double.NaN) == 0;
        assert RecordedReplyBinding.acknowledgedDeadline(Double.NaN, 108000) == 0;
        assert RecordedReplyBinding.acknowledgedDeadline(130000, Double.POSITIVE_INFINITY) == 0;
        assert RecordedReplyBinding.acknowledgedDeadline(130000, -1) == 0;
        assert RecordedReplyBinding.canReply("feed-a", 130, 100, false, null);
        assert !RecordedReplyBinding.canReply("feed-a", 130, 100, true, null);
        assert !RecordedReplyBinding.canReply("feed-a", 130, 100, true, "null");
        assert !RecordedReplyBinding.canReply("feed-a", 130, 100, true, "notice-b");
        assert RecordedReplyBinding.canReply("notice-b", 130, 100, true, "notice-b");
        assert !RecordedReplyBinding.canReply("notice-b", 130, 130, true, "notice-b");
        assert !RecordedReplyBinding.canReply("notice-b", 130, 131, true, "notice-b");
        assert !RecordedReplyBinding.canReply("", 130, 100, false, "");
        assert !RecordedReplyBinding.canReply("null", 130, 100, true, "null");
        assert !RecordedReplyBinding.canReply("notice-b", Double.NaN, 100, true, "notice-b");
        assert !RecordedReplyBinding.canReply("notice-b", 130, Double.NaN, true, "notice-b");
        assert !RecordedReplyBinding.matches("run1:notice-b", true, "run2:notice-b");

        // A visible silent CSV notification has an explicit server-owned context;
        // a narration ID remains a fallback solely for old-server/playback paths.
        assert RecordedReplyBinding.contextId("notification:n1", null).equals("notification:n1");
        assert RecordedReplyBinding.contextId("notification:n1", "spoken-u1").equals("notification:n1");
        assert RecordedReplyBinding.contextId(null, "spoken-u1").equals("spoken-u1");
        assert RecordedReplyBinding.contextId("null", "spoken-u1").equals("spoken-u1");
        assert RecordedReplyBinding.contextId(null, "null").isEmpty();
        assert RecordedReplyBinding.canReply("notification:n1", 130, 100, true, "notification:n1");
        assert !RecordedReplyBinding.canReply("spoken-u1", 130, 100, true, "notification:n1");
        assert !RecordedReplyBinding.canReply("notification:n1", 130, 100, true, "notification:n2");
        assert !RecordedReplyBinding.canReply("feed-a", 130, 100, true, "notification:n1");

        assert RecordedReplyBinding.popupDeadline("run", "run", 130000, 100000, 20000) == 120000;
        assert RecordedReplyBinding.popupDeadline("run", "run", 110000, 100000, 20000) == 110000;
        assert RecordedReplyBinding.popupDeadline("run", "run", 150000, 100000, 60000) == 130000;
        assert RecordedReplyBinding.popupDeadline("run", "run", 130000, 100000, 0) == 0;
        assert RecordedReplyBinding.popupDeadline("run", "run", 100000, 100000, 20000) == 0;
        assert RecordedReplyBinding.popupDeadline("run", "other", 130000, 100000, 20000) == 0;
        assert RecordedReplyBinding.popupDeadline("", "", 130000, 100000, 20000) == 0;
        assert RecordedReplyBinding.popupDeadline("null", "null", 130000, 100000, 20000) == 0;
        assert RecordedReplyBinding.popupDeadline("run", "run", Double.NaN, 100000, 20000) == 0;
        assert RecordedReplyBinding.popupDeadline("run", "run", 130000, Double.NaN, 20000) == 0;
        assert RecordedReplyBinding.popupDeadline("run", "run", 130000, 100000, Double.POSITIVE_INFINITY) == 0;

        // Opening a silent reply channel is not a request already being spoken.
        assert RecordedReplyBinding.passiveListening(true, "listening", "", "");
        assert !RecordedReplyBinding.passiveListening(true, "listening", "бери", "");
        assert !RecordedReplyBinding.passiveListening(true, "listening", "", "бери");
        assert !RecordedReplyBinding.passiveListening(true, "processing", "", "");
        assert !RecordedReplyBinding.passiveListening(true, "checking_wake", "", "");
        assert !RecordedReplyBinding.passiveListening(false, "listening", "", "");
        assert !RecordedReplyBinding.passiveListening(true, "waiting_wake", "", "");
        System.out.println("PASS RecordedReplyBinding: 46 cases; finish receipt deadline, silent notice context, actual narration fallback, expiry/run guards, passive reply channel");
    }
}
