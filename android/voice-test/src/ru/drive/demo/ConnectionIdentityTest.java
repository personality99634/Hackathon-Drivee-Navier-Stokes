package ru.drive.demo;

public final class ConnectionIdentityTest {
    private static void equal(String expected, String actual) {
        if (!expected.equals(actual)) throw new AssertionError("Expected '"+expected+"', got '"+actual+"'");
    }
    public static void main(String[] args) {
        equal("csv-42", ConnectionIdentity.canonical("csv-42", "csv-42", "", "23357"));
        equal("csv-42", ConnectionIdentity.canonical("csv-42", "", "999", "23357"));
        equal("csv-42", ConnectionIdentity.canonical("", "csv-42", "", "23357"));
        equal("999", ConnectionIdentity.canonical("", "", "999", "23357"));
        equal("23357", ConnectionIdentity.canonical("null", null, " ", "23357"));
        equal("", ConnectionIdentity.inputDefault("", true, "csv-42"));
        equal("23357", ConnectionIdentity.inputDefault("", false, "23357"));
        equal("999", ConnectionIdentity.inputDefault("999", true, "csv-42"));
        equal("999", ConnectionIdentity.rememberInput("", "999"));
        equal("888", ConnectionIdentity.rememberInput(" 888 ", "999"));
        equal("", ConnectionIdentity.inputDefault("", false, ""));
        System.out.println("PASS ConnectionIdentity: 11 cases; canonical CSV identity, empty input, manual city preference and legacy migration");
    }
}
