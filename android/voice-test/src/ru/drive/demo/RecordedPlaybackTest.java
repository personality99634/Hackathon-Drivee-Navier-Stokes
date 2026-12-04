package ru.drive.demo;
import java.util.Arrays;
import java.util.Collections;

public final class RecordedPlaybackTest {
    private static RecordedPlaybackQueue.Item item(String id, double expiry, boolean ready) {
        return new RecordedPlaybackQueue.Item(id, "42", "Район 1", expiry, expiry, ready, true);
    }
    private static void check(boolean value, String message) { if (!value) throw new AssertionError(message); }
    public static void main(String[] args) {
        ServerClock clock = new ServerClock();
        check(Double.isNaN(clock.epochAt(50)), "Uncalibrated time must not look authoritative");
        clock.observe(1800000000000.0, 100, 140);
        check(clock.epochAt(120) == 1800000000000.0 && clock.uncertaintyMillis() == 20, "RTT midpoint");
        check(clock.epochAt(90) == 1799999999970.0, "PCM captured before HTTP calibration");
        clock.observe(1800000009000.0, 200, 400);
        check(clock.epochAt(120) == 1800000000000.0, "Slow response must not degrade clock estimate");
        clock.observe(Double.NaN, 0, 0);
        check(clock.epochAt(120) == 1800000000000.0, "Invalid calibration");
        clock.observe(1800000061000.0, 61100, 61120);
        check(clock.epochAt(61110) == 1800000061000.0, "Clock refresh");

        RecordedPlaybackQueue queue = new RecordedPlaybackQueue();
        RecordedPlaybackQueue.Item a = item("a", 1000, true), b = item("b", 2000, true);
        queue.update("r1", "running", Arrays.asList(a, b));
        check(queue.claim(500) == a && queue.claim(500) == null, "Only one narration may own playback");
        check(queue.started("r1", a, 501) && !queue.started("r1", a, 502), "Start ack exactly once");
        queue.update("r1", "running", Collections.singletonList(b));
        check(queue.active() == a, "Started utterance missing from pending is still playing");
        queue.finish(a);
        queue.update("r1", "running", Arrays.asList(a, b));
        check(queue.claim(510) == b, "Repeated polls cannot replay acknowledged speech");
        queue.suspend();
        queue.update("r1", "running", Arrays.asList(a, b));
        check(queue.claim(600) == b, "Unstarted audio may retry after foreground return");
        check(queue.update("r2", "running", Collections.singletonList(a)), "Run switch must stop old audio");
        check(!queue.valid("r1", b, 600) && queue.claim(600) == a, "Old callback cannot start in new run");
        check(queue.update("r2", "finished", Collections.singletonList(b)) && queue.claim(600) == null, "Run end stops queue");
        queue.update("r3", "running", Arrays.asList(item("expired", 100, true), item("cold", 2000, false), b));
        check(queue.claim(600) == null, "Do not reorder around unsynthesized first utterance");
        queue.update("r3", "running", Arrays.asList(item("cold", 2000, true), b));
        RecordedPlaybackQueue.Item active = queue.claim(600);
        check(active != null && active.id.equals("cold"), "Readiness refresh");
        check(queue.update("r3", "running", Collections.singletonList(b)) && !queue.valid("r3", active, 600), "Withdrawn offer cannot start");
        check(queue.claim(Double.NaN) == null, "Unknown server clock cannot schedule speech");
        queue.update("reserved", "running", Collections.singletonList(a));
        check(queue.claim(500) == a, "Auto offer fixture");
        check(queue.setOffersAllowed(false) && !queue.valid("reserved", a, 501), "Accepting a next trip did not invalidate an unstarted auto offer");
        RecordedPlaybackQueue.Item answer = new RecordedPlaybackQueue.Item("answer", "42", "Ответ", 2000, 0, true, false);
        queue.update("reserved", "running", Arrays.asList(a, answer, b));
        check(queue.claim(510) == answer, "A stale auto offer blocked the explicit command answer while a next trip was queued");
        check(!queue.setOffersAllowed(false) && queue.active() == answer, "Queue suppression cancelled a user's explicit answer");
        queue.finish(answer);
        check(queue.claim(520) == null, "Stale poll restored automatic speech while a next trip was queued");
        queue.setOffersAllowed(true);
        queue.update("reserved", "running", Arrays.asList(a, b));
        check(queue.claim(1100) == b, "After promotion only still-live auto offers may resume");
        check(queue.started("reserved", b, 1101), "Started auto offer fixture");
        check(queue.setOffersAllowed(false), "Started auto offer must stop when the next trip is reserved");
        queue.setOffersAllowed(true); queue.update("reserved", "running", Collections.singletonList(b));
        check(queue.claim(1102) == null, "Interrupted already-started auto speech replayed after promotion");
        RecordedPlaybackQueue.Item feed = new RecordedPlaybackQueue.Item("feed", "11", "Совет", 3000, 3000, true, true, "feed");
        RecordedPlaybackQueue.Item notice = new RecordedPlaybackQueue.Item("notice", "12", "Смарт", 3000, 3000, true, true, "notification");
        RecordedPlaybackQueue.Item explicit = new RecordedPlaybackQueue.Item("explicit", "13", "Ваш ответ", 3000, 0, true, false, "reply");
        queue.setFeedAllowed(false); queue.setNotificationsAllowed(false);
        queue.update("feed-screen", "running", Arrays.asList(feed, notice, explicit));
        check(queue.claim(1500)==explicit, "Feed or hidden smart narration blocked an explicit answer");
        check(!queue.setNotificationsAllowed(false) && !queue.setFeedAllowed(false) && queue.active()==explicit,
                "Visual feed policy cancelled an explicit voice answer");
        queue.finish(explicit);
        check(queue.claim(1501)==null && !queue.allows(feed) && !queue.allows(notice), "Hidden auto narration retained reply authority");
        queue.setNotificationsAllowed(true);
        queue.update("feed-screen", "running", Arrays.asList(feed, notice));
        check(queue.claim(1502)==notice && queue.started("feed-screen", notice, 1503), "Trip popup did not permit its own notification");
        check(queue.setNotificationsAllowed(false) && !queue.allows(notice), "Trip exit did not stop active notification");
        queue.setNotificationsAllowed(true);
        queue.update("feed-screen", "running", Arrays.asList(feed, notice));
        check(queue.claim(1504)==null, "Trip entry replayed an already spoken notification or enabled automatic feed audio");
        RecordedPlaybackQueue.Item otherNotice = new RecordedPlaybackQueue.Item("other-notice", "14", "Другой смарт", 3000, 3000, true, true, "notification");
        queue.setNotificationUtterance("notice");
        queue.update("nearby-only", "running", Arrays.asList(otherNotice, notice, explicit));
        check(queue.claim(1600)==notice && !queue.allows(otherNotice), "Visible nearby popup authorized another notification's WAV");
        check(queue.setNotificationUtterance("") && !queue.allows(notice), "Context withdrawal did not revoke queued notification");
        queue.update("nearby-only", "running", Arrays.asList(otherNotice, notice, explicit));
        check(queue.claim(1601)==explicit, "Withdrawn smart blocked an explicit command reply");
        check(!queue.setNotificationUtterance("other-notice") && queue.active()==explicit, "Changing smart target cancelled an explicit answer");
        System.out.println("PASS RecordedPlayback: clock calibration/capture mapping, serial order, expiry, deduplication, lifecycle, run isolation and queued-trip offer suppression");
    }
}
