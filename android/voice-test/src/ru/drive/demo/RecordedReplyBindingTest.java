package ru.drive.demo;

public final class RecordedReplyBindingTest {
    public static void main(String[] args) {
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
        System.out.println("PASS RecordedReplyBinding: 12 cases; silent/different popup, exact narration, expiry and run ownership");
    }
}
