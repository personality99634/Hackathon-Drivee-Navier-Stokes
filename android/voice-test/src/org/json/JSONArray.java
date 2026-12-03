package org.json;
import java.util.ArrayList;
public final class JSONArray {
    private final ArrayList<JSONObject> values = new ArrayList<>();
    public JSONArray put(JSONObject value) { values.add(value); return this; }
    public int length() { return values.size(); }
    public JSONObject optJSONObject(int index) { return index >= 0 && index < values.size() ? values.get(index) : null; }
}
