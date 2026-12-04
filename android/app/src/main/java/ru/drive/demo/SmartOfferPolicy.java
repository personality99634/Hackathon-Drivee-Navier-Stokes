package ru.drive.demo;

/** Presentation rules shared by trip popups and feed badges. */
final class SmartOfferPolicy {
    /** Profitability controls the badge; eligibility comes from the live server context. */
    static boolean profitable(Object value) { return Boolean.TRUE.equals(value); }

    static boolean canShow(TripScreenState trip, boolean tripVisible, boolean feedVisible, String sessionStatus,
                           String sessionOrderId, String cardStatus, String cardOrderId, boolean reserved,
                           String contextKind, String offerCurrentId, String originZone, String expectedOrigin) {
        String active = clean(sessionOrderId);
        String contextCurrent = clean(offerCurrentId), origin = clean(originZone);
        if (trip.isPending() || reserved || origin.isEmpty() || !origin.equals(clean(expectedOrigin))) return false;
        if ("feed".equals(contextKind)) return feedVisible && !trip.isLocked()
                && "available".equals(sessionStatus) && active.isEmpty() && clean(cardOrderId).isEmpty() && contextCurrent.isEmpty();
        return "trip".equals(contextKind) && tripVisible && trip.isLocked()
                && "on_trip".equals(sessionStatus) && "accepted".equals(cardStatus)
                && !active.isEmpty() && active.equals(clean(cardOrderId)) && active.equals(contextCurrent);
    }

    static String[] badges(String status, boolean profitable, boolean smart) {
        String primary = "queued".equals(status) ? "Следующий"
                : "accepted".equals(status) ? "В поездке" : profitable ? "Выгодный" : "";
        if (primary.isEmpty()) return smart ? new String[]{"Смарт"} : new String[0];
        return smart ? new String[]{primary, "Смарт"} : new String[]{primary};
    }

    private static String clean(String value) {
        return value == null || "null".equals(value.trim()) ? "" : value.trim();
    }
}
