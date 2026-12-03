package ru.drive.demo;

public final class RecordedSessionGateTest {
    public static void main(String[] args) {
        RecordedSessionGate gate = new RecordedSessionGate();
        assert !gate.finish("", "finished");
        gate.select("run-a");
        assert gate.accepts("run-a");
        assert !gate.finish("run-a", "running");
        assert !gate.finish("run-old", "finished");
        assert gate.finish("run-a", "finished");
        assert !gate.finish("run-a", "finished");
        assert gate.ended("run-a") && !gate.accepts("run-a");
        gate.select("run-a");
        assert !gate.accepts("run-a"); // A late running/trip snapshot cannot revive the overlay.
        gate.select("run-b");
        assert gate.accepts("run-b") && !gate.accepts("run-a");
        assert !gate.finish("run-a", "finished");
        assert gate.finish("run-b", "finished");
        assert !gate.accepts("run-b");
        System.out.println("PASS RecordedSessionGate: 12 cases; one terminal transition, stale callbacks, retained connection and new run");
    }
}
