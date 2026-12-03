package ru.drive.demo;

import java.util.ArrayList;
import java.util.HashSet;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Set;

/** One narration at a time; polling cannot replay an already consumed utterance. */
final class RecordedPlaybackQueue {
    static final class Item {
        final String id, orderId, text;
        final double expiresAt, replyDeadline;
        final boolean audioReady, opensReply;
        Item(String id, String orderId, String text, double expiresAt, double replyDeadline, boolean audioReady, boolean opensReply) {
            this.id = id; this.orderId = orderId; this.text = text; this.expiresAt = expiresAt;
            this.replyDeadline = replyDeadline; this.audioReady = audioReady; this.opensReply = opensReply;
        }
    }
    private final LinkedHashMap<String, Item> pending = new LinkedHashMap<>();
    private final Set<String> consumed = new HashSet<>();
    private String run = "", state = "";
    private Item active;
    private boolean started;
    private boolean offersAllowed = true;

    /** A reserved next trip closes automatic offers, without blocking explicit command answers. */
    synchronized boolean setOffersAllowed(boolean value) {
        offersAllowed = value;
        if (value) return false;
        pending.values().removeIf(item -> item.opensReply);
        if (active == null || !active.opensReply) return false;
        active = null; started = false;
        return true;
    }

    /** Return true when the owner must stop old audio immediately. */
    synchronized boolean update(String runId, String newState, List<Item> items) {
        boolean changed = !run.equals(runId);
        boolean stop = changed || !"running".equals(newState);
        if (changed) { consumed.clear(); active = null; started = false; }
        run = runId; state = newState; pending.clear();
        if (!"running".equals(state)) { active = null; started = false; return stop; }
        for (Item item : items) if (!item.id.isEmpty() && !consumed.contains(item.id) && (offersAllowed || !item.opensReply)) pending.put(item.id, item);
        if (active != null && !started && !pending.containsKey(active.id)) { active = null; stop = true; }
        return stop;
    }
    synchronized Item claim(double now) {
        if (active != null || !"running".equals(state) || !Double.isFinite(now)) return null;
        for (Item item : new ArrayList<>(pending.values())) {
            if (!Double.isFinite(item.expiresAt) || item.expiresAt <= now) { consumed.add(item.id); pending.remove(item.id); continue; }
            if (!item.audioReady) return null; // Preserve the server's serial ordering.
            active = item; started = false; return item;
        }
        return null;
    }
    synchronized boolean valid(String runId, Item item, double now) {
        return run.equals(runId) && "running".equals(state) && active == item
                && Double.isFinite(now) && item.expiresAt > now;
    }
    synchronized boolean started(String runId, Item item, double now) {
        if (!valid(runId, item, now) || started) return false;
        started = true; consumed.add(item.id); pending.remove(item.id); return true;
    }
    synchronized void finish(Item item) {
        if (active != item) return;
        consumed.add(item.id); pending.remove(item.id); active = null; started = false;
    }
    synchronized void suspend() {
        // A started utterance cannot be replayed after foreground loss. A download
        // that never played may be presented again if the server still permits it.
        active = null; started = false; pending.clear();
    }
    synchronized Item active() { return active; }
    synchronized String run() { return run; }
}
