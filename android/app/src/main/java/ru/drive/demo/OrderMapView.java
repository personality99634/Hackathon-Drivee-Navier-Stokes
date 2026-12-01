package ru.drive.demo;

import android.content.Context;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.DashPathEffect;
import android.graphics.Paint;
import android.graphics.Path;
import android.graphics.RectF;
import android.graphics.Typeface;
import android.os.Bundle;
import android.view.MotionEvent;
import android.view.View;
import android.view.ViewConfiguration;
import android.view.accessibility.AccessibilityNodeInfo;
import org.json.JSONArray;
import org.json.JSONObject;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/** Relative CSV city scheme. Markers are known districts, never passenger or driver GPS. */
public final class OrderMapView extends View {
    private static final int BACKGROUND = Color.rgb(19,30,44), GRID = Color.rgb(28,43,61);
    private static final int TEXT = Color.rgb(238,243,250), MUTED = Color.rgb(157,173,195);
    private static final int DRIVER = Color.rgb(255,200,121), PICKUP = Color.rgb(40,182,237);
    private static final int DROP = Color.rgb(173,226,94), OUTLINE = Color.rgb(102,130,157);
    private static final int FIT_ACTION = 0x01000001;
    private final Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private final Map<String, OrderMapGeometry.Point> points = new LinkedHashMap<>();
    private final Map<String, List<Role>> roles = new LinkedHashMap<>();
    private final RectF minus = new RectF(), plus = new RectF(), fit = new RectF();
    private final float density, touchSlop;
    private String driverZone = "", fromZone = "", toZone = "", missing = "", dataSignature;
    private float zoom = 1, panX, panY, downX, downY, pinchDistance, pinchX, pinchY;
    private int pressedControl;
    private boolean pinching;

    private static final class Role {
        final String label;
        final int color;
        Role(String label, int color) { this.label = label; this.color = color; }
    }

    public OrderMapView(Context context) {
        super(context);
        density = getResources().getDisplayMetrics().density;
        touchSlop = ViewConfiguration.get(context).getScaledTouchSlop();
        setMinimumHeight(dp(240));
        setFocusable(true);
        setImportantForAccessibility(IMPORTANT_FOR_ACCESSIBILITY_YES);
        setData(null, "", "", "");
    }

    /** Layout is the public map response: zones:[{zone,x_km,y_km}]. */
    public void setData(JSONObject layout, String driverZone, String fromZone, String toZone) {
        JSONArray zones = layout == null ? null : layout.optJSONArray("zones");
        String signature = String.valueOf(zones) + "\n" + clean(driverZone) + "\n"
                + clean(fromZone) + "\n" + clean(toZone);
        // Polling must not move the city underneath a user who is exploring it.
        if (signature.equals(dataSignature)) return;
        dataSignature = signature;
        this.driverZone = clean(driverZone);
        this.fromZone = clean(fromZone);
        this.toZone = clean(toZone);
        points.clear();
        roles.clear();
        if (zones != null) for (int i = 0; i < zones.length(); i++) {
            JSONObject item = zones.optJSONObject(i);
            if (item == null) continue;
            String zone = clean(item.optString("zone", ""));
            double x = item.optDouble("x_km", Double.NaN), y = item.optDouble("y_km", Double.NaN);
            if (!zone.isEmpty() && Double.isFinite(x) && Double.isFinite(y))
                points.put(zone, new OrderMapGeometry.Point(zone, x, y));
        }
        addRole(this.driverZone, "Вы", DRIVER);
        addRole(this.fromZone, "А", PICKUP);
        addRole(this.toZone, "Б", DROP);
        List<String> absent = new ArrayList<>();
        if (!points.containsKey(this.driverZone)) absent.add("Вы");
        if (!points.containsKey(this.fromZone)) absent.add("А");
        if (!points.containsKey(this.toZone)) absent.add("Б");
        missing = absent.isEmpty() ? "" : "Нет координат: " + join(absent, ", ");
        String description = "Схема города по CSV. Вы — " + zoneDescription(this.driverZone)
                + ". А, подача — " + zoneDescription(this.fromZone)
                + ". Б, высадка — " + zoneDescription(this.toZone)
                + ". Голубой пунктир: Вы — А. Зелёная линия: А — Б. "
                + "Линии условные, улиц и GPS нет.";
        if (!missing.isEmpty()) description += " " + missing + ".";
        setContentDescription(description);
        zoom = 1; panX = 0; panY = 0;
        invalidate();
    }

    /** Short status for an optional text label outside the map. */
    public String getMapStatus() { return points.isEmpty() ? "Карта недоступна" : missing; }

    private String zoneDescription(String zone) {
        return zone.isEmpty() ? "район неизвестен" : "район " + zone;
    }
    private static String clean(String value) {
        return value == null || value.equals("null") ? "" : value.trim();
    }
    private static String join(List<String> strings, String separator) {
        StringBuilder text = new StringBuilder();
        for (String value : strings) { if (text.length() > 0) text.append(separator); text.append(value); }
        return text.toString();
    }
    private void addRole(String zone, String label, int color) {
        if (!points.containsKey(zone)) return;
        List<Role> group = roles.get(zone);
        if (group == null) { group = new ArrayList<>(); roles.put(zone, group); }
        group.add(new Role(label, color));
    }
    private int dp(float value) { return Math.round(value * density); }
    private void style(int color, float width, Paint.Style style) {
        paint.setColor(color); paint.setStrokeWidth(dp(width)); paint.setStyle(style);
        paint.setPathEffect(null); paint.setTypeface(Typeface.DEFAULT);
    }
    private void text(Canvas canvas, String text, float x, float y, float sp, int color, Paint.Align align) {
        style(color, 1, Paint.Style.FILL); paint.setTextAlign(align);
        paint.setTextSize(sp * getResources().getDisplayMetrics().scaledDensity);
        canvas.drawText(text, x, y, paint);
    }

    @Override protected void onDraw(Canvas canvas) {
        super.onDraw(canvas);
        canvas.drawColor(BACKGROUND);
        float w = getWidth(), h = getHeight(), plotHeight = h - dp(48);
        if (points.isEmpty()) {
            text(canvas, "Карта недоступна", w / 2, h / 2 - dp(5), 15, TEXT, Paint.Align.CENTER);
            text(canvas, "Нужна схема районов с сервера", w / 2, h / 2 + dp(18), 12, MUTED, Paint.Align.CENTER);
            minus.setEmpty(); plus.setEmpty(); fit.setEmpty();
            return;
        }
        OrderMapGeometry.Projection base = OrderMapGeometry.fit(points.values(), w, plotHeight, dp(35));
        OrderMapGeometry.Projection projection = new OrderMapGeometry.Projection(base.centreX, base.centreY,
                base.scale * zoom, base.screenX + panX, base.screenY + panY);
        canvas.save(); canvas.clipRect(0, 0, w, plotHeight);
        double spacing = projection.scale * 5;
        if (spacing >= dp(8)) {
            style(GRID, 0.6f, Paint.Style.STROKE);
            double startX = positiveRemainder(projection.x(0), spacing);
            double startY = positiveRemainder(projection.y(0), spacing);
            for (double x = startX; x < w; x += spacing) canvas.drawLine((float)x, 0, (float)x, plotHeight, paint);
            for (double y = startY; y < plotHeight; y += spacing) canvas.drawLine(0, (float)y, w, (float)y, paint);
        }
        drawLink(canvas, projection, driverZone, fromZone, PICKUP, true);
        drawLink(canvas, projection, fromZone, toZone, DROP, false);
        float radius = dp(8);
        for (OrderMapGeometry.Point point : points.values()) {
            float x = (float)projection.x(point.x), y = (float)projection.y(point.y);
            if (x < -radius || y < -radius || x > w + radius || y > plotHeight + radius) continue;
            style(Color.rgb(38,57,76), 1, Paint.Style.FILL); canvas.drawCircle(x,y,radius,paint);
            style(OUTLINE, 0.6f, Paint.Style.STROKE); canvas.drawCircle(x,y,radius,paint);
            text(canvas, point.zone, x, y + dp(3), 9, TEXT, Paint.Align.CENTER);
        }
        List<RectF> placed = new ArrayList<>();
        for (Map.Entry<String, List<Role>> entry : roles.entrySet()) {
            OrderMapGeometry.Point point = points.get(entry.getKey());
            float x = (float)projection.x(point.x), y = (float)projection.y(point.y);
            List<Role> group = entry.getValue();
            if (x < 0 || y < 0 || x > w || y > plotHeight) continue;
            for (int i=0; i<group.size(); i++) {
                style(group.get(i).color, 2, Paint.Style.STROKE);
                canvas.drawCircle(x,y,dp(11+i*3),paint);
            }
            float totalWidth = 0;
            for (Role role : group) totalWidth += dp(role.label.equals("Вы") ? 36 : 24);
            RectF label = placeLabel(x,y,totalWidth,dp(23),w,plotHeight,placed);
            placed.add(label);
            style(MUTED, 1, Paint.Style.STROKE);
            float leadX = Math.max(label.left,Math.min(x,label.right));
            float leadY = y > label.bottom ? label.bottom : label.top;
            float leadLength = (float)Math.hypot(leadX-x,leadY-y);
            if (leadLength > dp(18)) canvas.drawLine(x+(leadX-x)*dp(18)/leadLength,
                    y+(leadY-y)*dp(18)/leadLength, leadX,leadY,paint);
            float left = label.left;
            for (Role role : group) {
                float width = dp(role.label.equals("Вы") ? 36 : 24);
                RectF badge = new RectF(left,label.top,left+width,label.bottom);
                style(role.color, 1, Paint.Style.FILL); canvas.drawRoundRect(badge,dp(5),dp(5),paint);
                text(canvas,role.label,badge.centerX(),badge.centerY()+dp(4),12,BACKGROUND,Paint.Align.CENTER);
                left += width;
            }
        }
        canvas.restore();
        // The control strip is outside the plot: it cannot obscure any marker.
        style(Color.rgb(25,38,53),1,Paint.Style.FILL); canvas.drawRect(0,plotHeight,w,h,paint);
        float size=dp(42), top=h-dp(45);
        minus.set(w-dp(132),top,w-dp(90),top+size);
        plus.set(w-dp(88),top,w-dp(46),top+size);
        fit.set(w-dp(44),top,w-dp(2),top+size);
        control(canvas,minus,"−",zoom>1); control(canvas,plus,"+",zoom<4); control(canvas,fit,"↺",true);
        text(canvas, missing.isEmpty() ? "Сетка 5 км · схема" : "Не все метки найдены", dp(9),plotHeight+dp(18),
                10,missing.isEmpty()?MUTED:DRIVER,Paint.Align.LEFT);
        text(canvas,"Сдвиг: 2 пальца",dp(9),plotHeight+dp(35),10,MUTED,Paint.Align.LEFT);
    }

    private static double positiveRemainder(double number, double divisor) {
        return (number % divisor + divisor) % divisor;
    }
    private void control(Canvas canvas,RectF rect,String label,boolean enabled) {
        style(Color.rgb(44,59,76),1,Paint.Style.FILL); canvas.drawRoundRect(rect,dp(8),dp(8),paint);
        text(canvas,label,rect.centerX(),rect.centerY()+dp(8),24,enabled?TEXT:OUTLINE,Paint.Align.CENTER);
    }
    private RectF placeLabel(float x,float y,float width,float height,float w,float h,List<RectF> used) {
        float gap=dp(20);
        float[][] candidates={{x-width/2,y-gap-height},{x-width/2,y+gap},
                {x+gap,y-height/2},{x-gap-width,y-height/2}};
        RectF best=null;
        for(float[] candidate:candidates) {
            float left=Math.max(dp(4),Math.min(w-width-dp(4),candidate[0]));
            float top=Math.max(dp(4),Math.min(h-height-dp(4),candidate[1]));
            RectF box=new RectF(left,top,left+width,top+height);
            boolean overlaps=false;
            for(RectF other:used) if(RectF.intersects(box,other)) overlaps=true;
            if(best==null) best=box;
            if(!overlaps) return box;
        }
        return best;
    }
    private void drawLink(Canvas canvas, OrderMapGeometry.Projection projection, String a, String b,
                          int color, boolean dashed) {
        OrderMapGeometry.Point start=points.get(a), end=points.get(b);
        // Identical districts share one marker; do not invent a road or separation.
        if(start==null||end==null||a.equals(b)) return;
        float x=(float)projection.x(start.x), y=(float)projection.y(start.y);
        float x2=(float)projection.x(end.x), y2=(float)projection.y(end.y);
        float length=(float)Math.hypot(x2-x,y2-y);
        if(length<dp(2)) return;
        style(color,2,Paint.Style.STROKE);
        if(dashed) paint.setPathEffect(new DashPathEffect(new float[]{dp(6),dp(5)},0));
        canvas.drawLine(x,y,x2,y2,paint);
        paint.setPathEffect(null);
        // An arrow at 60% keeps endpoint badges and district numbers clear.
        float ux=(x2-x)/length,uy=(y2-y)/length,ax=x+(x2-x)*.6f,ay=y+(y2-y)*.6f;
        Path arrow=new Path(); arrow.moveTo(ax-ux*dp(7)-uy*dp(4),ay-uy*dp(7)+ux*dp(4));
        arrow.lineTo(ax,ay); arrow.lineTo(ax-ux*dp(7)+uy*dp(4),ay-uy*dp(7)-ux*dp(4));
        canvas.drawPath(arrow,paint);
    }

    public void fitCity() { zoom=1; panX=0; panY=0; invalidate(); }
    public void zoomIn() { changeZoom(1.25f); }
    public void zoomOut() { changeZoom(.8f); }
    private void changeZoom(float factor) {
        float next=Math.max(1,Math.min(4,zoom*factor));
        float ratio=next/zoom; panX*=ratio; panY*=ratio; zoom=next;
        if(zoom==1) { panX=0; panY=0; }
        invalidate();
    }
    private int hit(float x,float y) { return minus.contains(x,y)?1:plus.contains(x,y)?2:fit.contains(x,y)?3:0; }
    @Override public boolean onTouchEvent(MotionEvent event) {
        if(points.isEmpty()) return false;
        int action=event.getActionMasked();
        if(action==MotionEvent.ACTION_DOWN) {
            downX=event.getX(); downY=event.getY(); pressedControl=hit(downX,downY);
            // The parent may intercept ordinary one-finger scrolling over the map.
            return true;
        }
        if(action==MotionEvent.ACTION_POINTER_DOWN&&event.getPointerCount()==2) {
            pinching=true; pressedControl=0;
            pinchDistance=distance(event); pinchX=midX(event); pinchY=midY(event);
            getParent().requestDisallowInterceptTouchEvent(true); return true;
        }
        if(action==MotionEvent.ACTION_MOVE) {
            if(pinching&&event.getPointerCount()>=2) {
                float nextDistance=distance(event),x=midX(event),y=midY(event);
                if(pinchDistance>0) changeZoom(nextDistance/pinchDistance);
                panX+=x-pinchX; panY+=y-pinchY;
                pinchDistance=nextDistance; pinchX=x; pinchY=y; invalidate();
            } else if(Math.hypot(event.getX()-downX,event.getY()-downY)>touchSlop) pressedControl=0;
            return true;
        }
        if(action==MotionEvent.ACTION_POINTER_UP) {
            pinching=false; getParent().requestDisallowInterceptTouchEvent(false); return true;
        }
        if(action==MotionEvent.ACTION_UP) {
            if(!pinching&&pressedControl!=0&&pressedControl==hit(event.getX(),event.getY())) {
                int control=pressedControl; performClick();
                if(control==1) zoomOut(); else if(control==2) zoomIn(); else fitCity();
            }
            pressedControl=0; pinching=false; getParent().requestDisallowInterceptTouchEvent(false); return true;
        }
        if(action==MotionEvent.ACTION_CANCEL) { pressedControl=0; pinching=false; return true; }
        return super.onTouchEvent(event);
    }
    private static float distance(MotionEvent event) {
        return (float)Math.hypot(event.getX(1)-event.getX(0),event.getY(1)-event.getY(0));
    }
    private static float midX(MotionEvent event) { return (event.getX(0)+event.getX(1))/2; }
    private static float midY(MotionEvent event) { return (event.getY(0)+event.getY(1))/2; }
    @Override public boolean performClick() { super.performClick(); return true; }
    @Override public void onInitializeAccessibilityNodeInfo(AccessibilityNodeInfo info) {
        super.onInitializeAccessibilityNodeInfo(info);
        if(points.isEmpty()) return;
        info.addAction(new AccessibilityNodeInfo.AccessibilityAction(AccessibilityNodeInfo.ACTION_SCROLL_FORWARD,"Увеличить карту"));
        info.addAction(new AccessibilityNodeInfo.AccessibilityAction(AccessibilityNodeInfo.ACTION_SCROLL_BACKWARD,"Уменьшить карту"));
        info.addAction(new AccessibilityNodeInfo.AccessibilityAction(FIT_ACTION,"Показать весь город"));
    }
    @Override public boolean performAccessibilityAction(int action,Bundle args) {
        if(action==AccessibilityNodeInfo.ACTION_SCROLL_FORWARD) { zoomIn(); return true; }
        if(action==AccessibilityNodeInfo.ACTION_SCROLL_BACKWARD) { zoomOut(); return true; }
        if(action==FIT_ACTION) { fitCity(); return true; }
        return super.performAccessibilityAction(action,args);
    }
}
