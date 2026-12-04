package ru.drive.demo;

import java.util.ArrayList;
import java.util.HashSet;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Set;

/** One narration at a time; polling cannot replay an already consumed utterance. */
final class RecordedPlaybackQueue {
    static final class Item {
        final String id, orderId, text, source;
        final double expiresAt, replyDeadline;
        final boolean audioReady, opensReply;
        Item(String id, String orderId, String text, double expiresAt, double replyDeadline, boolean audioReady, boolean opensReply) {
            this(id, orderId, text, expiresAt, replyDeadline, audioReady, opensReply, "");
        }
        Item(String id, String orderId, String text, double expiresAt, double replyDeadline, boolean audioReady, boolean opensReply, String source) {
            this.id = id; this.orderId = orderId; this.text = text; this.expiresAt = expiresAt;
            this.replyDeadline = replyDeadline; this.audioReady = audioReady; this.opensReply = opensReply; this.source = source;
        }
    }
    private final LinkedHashMap<String, Item> pending = new LinkedHashMap<>();
    private final Set<String> consumed = new HashSet<>();
    private String run = "", state = "";
    private Item active;
    private boolean started;
    private boolean offersAllowed = true;
    private boolean notificationsAllowed = true;
    private boolean feedAllowed = true;
    private String notificationUtterance;

    /** Bind automatic audio to the actual visible nearby notification, not any queued notice. */
    synchronized boolean setNotificationUtterance(String identity) {
        notificationUtterance = identity == null ? "" : identity;
        pending.values().removeIf(item -> "notification".equals(item.source) && !item.id.equals(notificationUtterance));
        if (active == null || !"notification".equals(active.source) || active.id.equals(notificationUtterance)) return false;
        active = null; started = false;
        return true;
    }

    /** Feed markers are visual only; replies to explicit commands still play. */
    synchronized boolean setFeedAllowed(boolean value) {
        feedAllowed = value;
        if (value) return false;
        pending.values().removeIf(item -> "feed".equals(item.source));
        if (active == null || !"feed".equals(active.source)) return false;
        active = null; started = false;
        return true;
    }

    synchronized boolean allows(Item item) {
        return (offersAllowed || !item.opensReply) && (notificationsAllowed || !"notification".equals(item.source))
                && (!"notification".equals(item.source) || notificationUtterance == null || item.id.equals(notificationUtterance))
                && (feedAllowed || !"feed".equals(item.source));
    }

    /** A notification belongs to its trip popup; feed and explicit replies are independent. */
    synchronized boolean setNotificationsAllowed(boolean value) {
        notificationsAllowed = value;
        if (value) return false;
        pending.values().removeIf(item -> "notification".equals(item.source));
        if (active == null || !"notification".equals(active.source)) return false;
        active = null; started = false;
        return true;
    }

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
        for (Item item : items) if (!item.id.isEmpty() && !consumed.contains(item.id)
                && allows(item)) pending.put(item.id, item);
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
