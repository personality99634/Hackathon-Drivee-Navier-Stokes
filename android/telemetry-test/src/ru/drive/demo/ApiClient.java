package ru.drive.demo;

import org.json.JSONArray;
import org.json.JSONObject;
import java.util.ArrayList;

final class ApiClient {
    interface Delivery { void accept(JSONArray events) throws Exception; }
    final ArrayList<JSONArray> attempts = new ArrayList<>();
    final ArrayList<JSONArray> delivered = new ArrayList<>();
    Delivery onSend;
    void telemetry(JSONObject batch) throws Exception {
        JSONArray events = batch.getJSONArray("events");
        attempts.add(events);
        if (onSend != null) onSend.accept(events);
        delivered.add(events);
    }
}
