package ru.drive.demo;

/** Server identity and the driver's optional city-mode input have different owners. */
final class ConnectionIdentity {
    static String clean(String value) {
        return value == null || "null".equals(value.trim()) ? "" : value.trim();
    }
    static String canonical(String returned, String sessionDriver, String entered, String previous) {
        for (String value : new String[]{returned, sessionDriver, entered, previous})
            if (!clean(value).isEmpty()) return clean(value);
        return "";
    }
    static String inputDefault(String remembered, boolean previouslyRecorded, String previousDriver) {
        if (!clean(remembered).isEmpty()) return clean(remembered);
        return previouslyRecorded ? "" : clean(previousDriver);
    }
    static String rememberInput(String entered, String remembered) {
        return clean(entered).isEmpty() ? clean(remembered) : clean(entered);
    }
}
