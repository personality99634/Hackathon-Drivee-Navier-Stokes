package android.content;
public class Context {
    public volatile int permission;
    public Context getApplicationContext() { return this; }
    public int checkSelfPermission(String value) { return permission; }
}
