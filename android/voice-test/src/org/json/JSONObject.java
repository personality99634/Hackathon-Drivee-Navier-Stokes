package org.json;
import java.util.HashMap;
public final class JSONObject {
    private final HashMap<String, Object> values = new HashMap<>();
    public JSONObject put(String name, Object value) { values.put(name, value); return this; }
    public String getString(String name) { return (String)values.get(name); }
    public String optString(String name) { return optString(name, ""); }
    public String optString(String name, String fallback) { Object value = values.get(name); return value == null ? fallback : value.toString(); }
    public int optInt(String name, int fallback) { Object value = values.get(name); return value == null ? fallback : ((Number)value).intValue(); }
    public double optDouble(String name, double fallback) { Object value = values.get(name); return value == null ? fallback : ((Number)value).doubleValue(); }
    public boolean optBoolean(String name) { return Boolean.TRUE.equals(values.get(name)); }
    public JSONObject optJSONObject(String name) { Object value = values.get(name); return value instanceof JSONObject ? (JSONObject)value : null; }
    public JSONArray optJSONArray(String name) { Object value = values.get(name); return value instanceof JSONArray ? (JSONArray)value : null; }
    public boolean isNull(String name) { return values.get(name) == null; }
    public boolean has(String name) { return values.containsKey(name); }
}
