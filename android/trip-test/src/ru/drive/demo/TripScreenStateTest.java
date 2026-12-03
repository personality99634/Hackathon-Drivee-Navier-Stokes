package ru.drive.demo;

/** Exercises the production state guard without Android or a live server. */
public final class TripScreenStateTest {
    private static int scenarios;

    public static void main(String[] args) {
        normalAcceptanceAndCompletion();
        queuedPromotionStaysLocked();
        networkFailureAfterAcceptance();
        networkFailureAfterCompletion();
        completionBetweenSessionAndOrders();
        promotionBetweenSessionAndOrders();
        lateAcceptedCard();
        incompleteTripSnapshot();
        restoredActiveTrip();
        runReset();
        nullIdentifiersAndUnavailableStatuses();
        mutationRejectedByAuthoritativeSnapshot();
        atomicAcceptanceDoesNotWaitForPolling();
        atomicSnapshotRejectsWrongRun();
        System.out.println("PASS TripScreenState: " + scenarios
                + " scenarios (accept/complete, queue promotion, network uncertainty,"
                + " read races, restart, reset)");
    }

    private static void normalAcceptanceAndCompletion() {
        TripScreenState state = new TripScreenState();
        check(state.applySnapshot("available", null, null), "initial idle snapshot");
        expect(state, false, false, "idle");
        state.beginMutation();
        expect(state, true, true, "accept request locks before its response");
        check(state.applySnapshot("on_trip", "100", "100"), "accepted snapshot");
        expect(state, true, false, "accepted trip");
        state.beginMutation();
        expect(state, true, true, "finish request remains locked");
        check(state.applySnapshot("available", null, null), "completed snapshot");
        expect(state, false, false, "only confirmed completion releases feed");
        scenarios++;
    }

    private static void queuedPromotionStaysLocked() {
        TripScreenState state = active();
        state.beginMutation();
        check(state.applySnapshot("on_trip", "101", "101"), "promoted queue snapshot");
        expect(state, true, false, "completion can start the next order");
        state.beginMutation();
        check(state.applySnapshot("available", "", ""), "second completion");
        expect(state, false, false, "second trip finished without another reservation");
        scenarios++;
    }

    private static void networkFailureAfterAcceptance() {
        TripScreenState state = new TripScreenState();
        state.beginMutation();
        // A timeout supplies no snapshot: the server may have accepted the trip.
        expect(state, true, true, "accept timeout cannot release the feed");
        check(state.applySnapshot("on_trip", "100", "100"), "reconnect accepted state");
        expect(state, true, false, "reconnect recovers accepted order");
        scenarios++;
    }

    private static void networkFailureAfterCompletion() {
        TripScreenState state = active();
        state.beginMutation();
        // Do not assume a lost completion response means the driver is available.
        expect(state, true, true, "finish timeout remains pending");
        check(state.applySnapshot("on_trip", "101", "101"), "server promoted queued order");
        expect(state, true, false, "lost response followed by queue promotion");
        // A later polling failure also supplies no snapshot.
        expect(state, true, false, "ordinary network failure preserves trip");
        scenarios++;
    }

    private static void completionBetweenSessionAndOrders() {
        TripScreenState state = active();
        check(!state.applySnapshot("on_trip", "100", null), "orders read after auto-completion");
        expect(state, true, true, "same-run inconsistent completion remains locked");
        check(state.applySnapshot("available", null, null), "subsequent coherent completion");
        expect(state, false, false, "confirmed auto-completion releases feed");
        scenarios++;
    }

    private static void promotionBetweenSessionAndOrders() {
        TripScreenState state = active();
        check(!state.applySnapshot("on_trip", "100", "101"), "session and card span promotion");
        expect(state, true, true, "different active IDs never release feed");
        check(!state.applySnapshot("on_trip", "101", "100"), "late old card");
        expect(state, true, true, "reverse ordering also remains pending");
        check(state.applySnapshot("on_trip", "101", "101"), "consistent promoted order");
        expect(state, true, false, "promotion settles without unlocking");
        scenarios++;
    }

    private static void lateAcceptedCard() {
        TripScreenState state = new TripScreenState();
        check(!state.applySnapshot("available", null, "100"), "accepted card contradicts idle session");
        expect(state, true, true, "accepted hint locks a previously unlocked screen");
        check(!state.applySnapshot("available", "100", "100"), "active identifiers contradict status");
        expect(state, true, true, "matching IDs alone do not prove coherence");
        check(state.applySnapshot("on_trip", "100", "100"), "eventual coherent acceptance");
        expect(state, true, false, "consistent status clears uncertainty");
        scenarios++;
    }

    private static void incompleteTripSnapshot() {
        TripScreenState state = new TripScreenState();
        check(!state.applySnapshot("on_trip", null, null), "on_trip without any ID");
        expect(state, true, true, "status alone locks until details arrive");
        check(!state.applySnapshot("on_trip", "100", null), "active trip without card");
        expect(state, true, true, "missing details cannot show feed");
        check(!state.applySnapshot("on_trip", null, "100"), "card without session ID");
        expect(state, true, true, "missing session ID remains pending");
        scenarios++;
    }

    private static void restoredActiveTrip() {
        TripScreenState state = new TripScreenState();
        check(state.applySnapshot("on_trip", "100", "100"), "fresh process recovers trip");
        expect(state, true, false, "restart needs no preceding acceptance callback");
        scenarios++;
    }

    private static void runReset() {
        TripScreenState state = active();
        state.beginMutation();
        state.reset();
        expect(state, false, false, "explicit owner/run reset drops old lock");
        check(state.applySnapshot("available", null, null), "new simulation idle state");
        expect(state, false, false, "new simulation can show feed");
        check(state.applySnapshot("on_trip", "200", "200"), "new run accepted order");
        expect(state, true, false, "new run lock operates independently");
        scenarios++;
    }

    private static void nullIdentifiersAndUnavailableStatuses() {
        TripScreenState state = new TripScreenState();
        check(state.applySnapshot("available", "null", ""), "JSON null string normalization");
        expect(state, false, false, "empty identifiers agree");
        check(state.applySnapshot("break", " ", null), "break is not an active trip");
        expect(state, false, false, "break has no trip lock");
        check(state.applySnapshot("offline", null, " null "), "offline with normalized null");
        check(state.applySnapshot("on_trip", " 100 ", "100"), "identifier whitespace normalization");
        expect(state, true, false, "trimmed matching IDs");
        check(!state.applySnapshot("offline", "100", "100"), "offline contradicts active IDs");
        expect(state, true, true, "contradiction preserves prior lock");
        scenarios++;
    }

    private static void mutationRejectedByAuthoritativeSnapshot() {
        TripScreenState state = new TripScreenState();
        state.beginMutation();
        check(state.applySnapshot("available", null, null), "server confirms no accepted trip");
        expect(state, false, false, "failed acceptance can safely return to feed");
        scenarios++;
    }

    private static TripScreenState active() {
        TripScreenState state = new TripScreenState();
        check(state.applySnapshot("on_trip", "100", "100"), "fixture active trip");
        return state;
    }

    private static void atomicAcceptanceDoesNotWaitForPolling() {
        TripScreenState state = new TripScreenState();
        state.beginMutation();
        check(state.applyAtomicSnapshot("run1", "run1", "run1", "on_trip", "100", "100"), "accept response has its own coherent card");
        expect(state, true, false, "buttons ready before any feed or income response");
        state.beginMutation();
        check(state.applyAtomicSnapshot("run1", "run1", "run1", "on_trip", "101", "101"), "completion immediately promotes queued trip");
        expect(state, true, false, "next trip remains locked and ready");
        scenarios++;
    }

    private static void atomicSnapshotRejectsWrongRun() {
        TripScreenState state = active();
        check(!state.applyAtomicSnapshot("run2", "run1", "run1", "available", "", ""), "late old-run response rejected");
        expect(state, true, false, "old run cannot release active trip");
        check(!state.applyAtomicSnapshot("run2", "run2", "run1", "available", "", ""), "mixed run rejected");
        check(!state.applyAtomicSnapshot("", "", "", "available", "", ""), "missing ownership rejected");
        expect(state, true, false, "invalid ownership cannot change state");
        scenarios++;
    }

    private static void expect(TripScreenState state, boolean locked, boolean pending, String reason) {
        check(state.isLocked() == locked, reason + ": lock");
        check(state.isPending() == pending, reason + ": pending");
    }

    private static void check(boolean value, String reason) {
        if (!value) throw new AssertionError(reason);
    }
}
