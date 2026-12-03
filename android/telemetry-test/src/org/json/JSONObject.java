package org.json;

import java.util.HashMap;
import java.util.Map;

/** Only the in-memory JSON operations used by TripTrace; no parser or HTTP substitute. */
public final class JSONObject {
    private final Map<String, Object> values = new HashMap<>();
    public JSONObject put(String name, Object value) { values.put(name, value); return this; }
    public String optString(String name, String fallback) {
        Object value = values.get(name); return value == null ? fallback : String.valueOf(value);
    }
    public String getString(String name) { return optString(name, ""); }
    public boolean has(String name) { return values.containsKey(name); }
    public JSONArray getJSONArray(String name) { return (JSONArray) values.get(name); }
}
