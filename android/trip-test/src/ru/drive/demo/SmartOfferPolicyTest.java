package ru.drive.demo;

import java.util.Arrays;

/** Live server context decides popup eligibility; a smart label never invents profitability. */
public final class SmartOfferPolicyTest {
    private static void check(boolean value, String message) { if (!value) throw new AssertionError(message); }
    private static boolean allowed(TripScreenState trip, boolean visible, String status, String id, String cardStatus, String card, boolean queued) {
        return SmartOfferPolicy.canShow(trip, visible, false, status, id, cardStatus, card, queued,
                "trip", id, "26", "26");
    }
    public static void main(String[] args) {
        TripScreenState trip = new TripScreenState();
        check(!allowed(trip, false, "free", "", "", "", false), "Idle feed opened a smart popup");
        trip.beginMutation();
        check(!allowed(trip, true, "on_trip", "001", "accepted", "001", false), "Unconfirmed acceptance opened a popup");
        check(trip.applySnapshot("on_trip", "001", "001"), "Acceptance fixture");
        check(!allowed(trip, false, "on_trip", "001", "accepted", "001", false), "Accepted order before trip render opened a popup");
        check(allowed(trip, true, "on_trip", "001", "accepted", "001", false), "Active rendered trip lost smart notifications");
        check(!allowed(trip, true, "on_trip", "001", "accepted", "001", true), "Queued next order allowed another offer");
        check(!allowed(trip, true, "on_trip", "001", "accepted", "1", false), "Different/zero-stripped order matched active trip");
        check(!allowed(trip, true, "free", "001", "accepted", "001", false), "Session did not confirm an active trip");
        check(!allowed(trip, true, "on_trip", "001", "open", "001", false), "Unaccepted card allowed a trip popup");
        check(!allowed(trip, true, "on_trip", null, "accepted", "001", false), "Missing active identity accepted");
        check(!allowed(trip, true, "on_trip", "null", "accepted", "null", false), "Null-like active identity accepted");
        trip.beginMutation();
        check(!allowed(trip, true, "on_trip", "001", "accepted", "001", false), "Pending completion retained popup authority");
        check(trip.applySnapshot("free", "", ""), "Completion fixture");
        check(!allowed(trip, true, "free", "", "", "", false), "Completed trip retained popup while old view was still attached");
        check(trip.applySnapshot("on_trip", "002", "002"), "Promoted trip fixture");
        check(allowed(trip, true, "on_trip", "002", "accepted", "002", false), "Promoted queued trip did not restore smart availability");
        trip.reset();
        check(!allowed(trip, true, "on_trip", "002", "accepted", "002", false), "Old view revived popup after run reset");

        check(Arrays.equals(SmartOfferPolicy.badges("open", false, true), new String[]{"Смарт"}), "Unprofitable smart order was marked profitable");
        check(Arrays.equals(SmartOfferPolicy.badges("open", true, true), new String[]{"Выгодный", "Смарт"}), "Profitable smart order lost an independent label");
        check(Arrays.equals(SmartOfferPolicy.badges("open", true, false), new String[]{"Выгодный"}), "Normal profitable feed card changed");
        check(SmartOfferPolicy.badges("open", false, false).length==0, "Ordinary order gained a fake badge");
        check(Arrays.equals(SmartOfferPolicy.badges("accepted", false, true), new String[]{"В поездке", "Смарт"}), "Accepted smart order status lost");
        check(Arrays.equals(SmartOfferPolicy.badges("queued", true, true), new String[]{"Следующий", "Смарт"}), "Queued smart order status lost");
        check(SmartOfferPolicy.profitable(Boolean.TRUE), "Explicit model profitability badge rejected");
        for (Object unknown : new Object[]{null, Boolean.FALSE, "true", "false", "profitable", 1, 0, new Object()}) {
            check(!SmartOfferPolicy.profitable(unknown), "Missing/unknown/non-boolean profitability added a profitable badge");
            check(Arrays.equals(SmartOfferPolicy.badges("open", SmartOfferPolicy.profitable(unknown), true), new String[]{"Смарт"}),
                    "Smart-notification marker was used as profitability evidence");
        }
        trip.applySnapshot("available", "", "");
        check(SmartOfferPolicy.canShow(trip, false, true, "available", "", "", "", false,
                "feed", null, "26", "26"), "Live nearby feed notification rejected");
        check(!SmartOfferPolicy.canShow(trip, false, false, "available", "", "", "", false,
                "feed", null, "26", "26"), "Hidden Orders screen/income/drawer accepted popup");
        for (String inactive : new String[]{"break", "offline", "", "on_trip"})
            check(!SmartOfferPolicy.canShow(trip, false, true, inactive, "", "", "", false,
                    "feed", null, "26", "26"), "Non-available driver received a feed popup");
        check(!SmartOfferPolicy.canShow(trip, false, true, "available", "", "", "", false,
                "feed", "003", "26", "26"), "Stale trip binding was accepted as a feed context");
        check(!SmartOfferPolicy.canShow(trip, false, true, "available", "", "", "", false,
                "feed", null, "26", "27"), "Feed notification survived a driver zone change");
        check(!SmartOfferPolicy.canShow(trip, false, true, "available", "", "", "", false,
                "feed", null, "", ""), "Unknown origin authorized a nearby notification");
        check(!SmartOfferPolicy.canShow(trip, false, true, "available", "", "", "", false,
                "", null, "26", "26"), "Missing context kind guessed feed semantics");
        check(!SmartOfferPolicy.canShow(trip, false, true, "available", "", "", "", true,
                "feed", null, "26", "26"), "Reserved order allowed a feed notification");
        trip.beginMutation();
        check(!SmartOfferPolicy.canShow(trip, false, true, "available", "", "", "", false,
                "feed", null, "26", "26"), "Pending acceptance retained feed popup authority");
        trip.applySnapshot("on_trip", "003", "003");
        check(!SmartOfferPolicy.canShow(trip, true, false, "on_trip", "003", "accepted", "003", false,
                "feed", null, "26", "26"), "Feed context was silently rebound after starting a trip");
        check(!SmartOfferPolicy.canShow(trip, true, false, "on_trip", "003", "accepted", "003", false,
                "trip", "002", "26", "26"), "Old trip context was silently rebound after promotion");
        check(SmartOfferPolicy.canShow(trip, true, false, "on_trip", "003", "accepted", "003", false,
                "trip", "003", "26", "26"), "New trip's nearby context rejected");
        check(!SmartOfferPolicy.canShow(trip, true, false, "on_trip", "003", "accepted", "003", false,
                "trip", "003", "26", "27"), "Trip notification used a different dropoff origin");
        // Model labels are independent: eligibility accepts the server-authorized
        // nearby context even when its card has no profitability badge.
        check(SmartOfferPolicy.badges("open", false, true)[0].equals("Смарт")
                && allowed(trip, true, "on_trip", "003", "accepted", "003", false),
                "Unprofitable nearby notification was hidden");
        System.out.println("PASS SmartOfferPolicy: nearby feed/trip contexts, screen and origin identity, pending/queue guards, acceptance/completion/promotion, independent profitability");
    }
}
