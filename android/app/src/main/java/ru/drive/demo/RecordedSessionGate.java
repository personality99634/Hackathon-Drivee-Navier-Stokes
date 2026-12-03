package ru.drive.demo;

/** Local presentation lifetime. Finishing a recording must not mutate its trip ledger. */
final class RecordedSessionGate {
    private String run = "", finished = "";
    void select(String current) { run = current == null ? "" : current; }
    boolean finish(String current, String status) {
        if (run.isEmpty() || !run.equals(current) || !"finished".equals(status) || ended(current)) return false;
        finished = current; return true;
    }
    boolean ended(String current) { return current != null && !current.isEmpty() && current.equals(finished); }
    boolean accepts(String current) { return current != null && current.equals(run) && !ended(current); }
}
