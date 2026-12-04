package ru.drive.demo;

/** Host checks for stale and duplicate UI plans, independent of microphone hardware. */
public final class VoiceUiGuardTest {
    private static int checks;
    private static void check(boolean value, String message) { checks++; if (!value) throw new AssertionError(message); }
    private static VoiceUiGuard original() { return new VoiceUiGuard("run-a", "details", "101", "", "", 4, 8, 1000); }
    public static void main(String[] args) {
        VoiceUiGuard plan = original();
        check(plan.matches("run-a", "details", "101", "", "", 4, 8, 1100), "original context rejected");
        check(!plan.matches("run-b", "details", "101", "", "", 4, 8, 1100), "same CSV id in another run accepted");
        check(!plan.matches("run-a", "orders", "101", "", "", 4, 8, 1100), "closed details accepted");
        check(!plan.matches("run-a", "details", "102", "", "", 4, 8, 1100), "target silently replaced");
        check(!plan.matches("run-a", "details", "101", "222", "", 4, 8, 1100), "new active trip ignored");
        check(!plan.matches("run-a", "details", "101", "", "222", 4, 8, 1100), "new reservation ignored");
        check(!plan.matches("run-a", "details", "101", "", "", 5, 8, 1100), "old activity callback accepted");
        check(!plan.matches("run-a", "details", "101", "", "", 4, 9, 1100), "manual mutation ignored");
        check(!plan.matches("run-a", "details", "101", "", "", 4, 8, 999), "clock reversal accepted");
        check(plan.matches("run-a", "details", "101", "", "", 4, 8, 31000), "deadline boundary rejected");
        check(!plan.matches("run-a", "details", "101", "", "", 4, 8, 31001), "expired plan accepted");
        check(plan.consume(), "first consumption failed");
        check(!plan.consume(), "duplicate callback can execute twice");
        check(!plan.matches("run-a", "details", "101", "", "", 4, 8, 1100), "consumed plan remains applicable");
        VoiceUiGuard trip = new VoiceUiGuard("run-a", "trip", "", "300", "301", 4, 8, 1000);
        check(trip.matches("run-a", "trip", "", "300", "301", 4, 8, 1001), "active trip rejected");
        check(!trip.matches("run-a", "trip", "", "301", "", 4, 8, 1001), "completion redirected to next trip");
        check(original().adviceTarget(true, "102").equals("102"), "explicit second order replaced by selected card");
        check(original().adviceTarget(true, "").isEmpty(), "missing explicit target fell back to selected card");
        check(original().adviceTarget(true, null).isEmpty(), "unknown explicit target fell back to selected card");
        check(trip.adviceTarget(true, "301").equals("301"), "queued advice redirected to active trip");
        check(original().adviceTarget(false, "").equals("101"), "implicit selected-card advice lost context");
        check(trip.adviceTarget(false, "").equals("300"), "implicit trip advice lost context");
        System.out.println("Voice UI guards: " + checks + " passed");
    }
}
