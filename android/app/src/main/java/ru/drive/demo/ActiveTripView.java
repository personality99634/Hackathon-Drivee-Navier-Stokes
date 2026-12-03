package ru.drive.demo;

import android.content.Context;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.Paint;
import android.graphics.Path;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.text.SpannableString;
import android.text.Spanned;
import android.text.TextUtils;
import android.text.style.ForegroundColorSpan;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.View;
import android.widget.FrameLayout;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;
import org.json.JSONObject;
import java.text.NumberFormat;
import java.util.Locale;

/** Full-screen current trip. The activity owns navigation, requests and voice recognition. */
public final class ActiveTripView extends LinearLayout {
    public interface Listener {
        void onComplete();
        void onSkip();
        void onNextOrder();
        void onRetry();
        void onMapRetry();
        void onAssistant();
        void onConnectionSettings();
    }

    private static final int BG = Color.rgb(56, 61, 73);
    private static final int SURFACE = Color.rgb(70, 80, 94);
    private static final int TEXT = Color.rgb(245, 247, 250);
    private static final int MUTED = Color.rgb(174, 182, 193);
    private static final int GREEN = Color.rgb(156, 235, 39);
    private static final int FARE = Color.rgb(180, 236, 89);
    private static final int CYAN = Color.rgb(64, 190, 246);
    private static final int INK = Color.rgb(34, 45, 54);
    private final OrderMapView map;
    private final TextView heading, nextOrder, skip, complete, connection, passenger, ageView, price;
    private final TextView from, to, description, mapMessage;
    private final LinearLayout mapStatus, connectionBar;
    private final LimitedScrollView summary;
    private JSONObject order = new JSONObject(), session = new JSONObject(), layout;

    public ActiveTripView(Context context, SmartVoiceView banner, Listener listener) {
        super(context);
        setId(R.id.active_trip_screen);
        setOrientation(VERTICAL);
        setBackgroundColor(BG);

        LinearLayout header = row();
        header.setPadding(dp(14), dp(5), dp(10), dp(5));
        heading = label("Поездка", 14, MUTED, false);
        header.addView(heading, new LayoutParams(dp(88), LayoutParams.WRAP_CONTENT));
        banner.setCompactLayout(true);
        banner.setOnClickListener(v -> listener.onAssistant());
        header.addView(banner, new LayoutParams(0, LayoutParams.WRAP_CONTENT, 1));
        header.setMinimumHeight(dp(56));
        addView(header, new LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.WRAP_CONTENT));

        connectionBar = row();
        connectionBar.setBackgroundColor(Color.rgb(82, 52, 59));
        connectionBar.setPadding(dp(14), dp(6), dp(10), dp(6));
        connection = label("", 12, TEXT, false);
        connection.setId(R.id.active_trip_connection);
        connection.setPadding(0, 0, dp(8), 0);
        connection.setMaxLines(3);
        connection.setEllipsize(TextUtils.TruncateAt.END);
        connection.setOnClickListener(v -> listener.onRetry());
        connectionBar.addView(connection, new LayoutParams(0, LayoutParams.WRAP_CONTENT, 1));
        TextView connectionSettings = action("Подключение", SURFACE, TEXT, v -> listener.onConnectionSettings());
        connectionSettings.setId(R.id.active_trip_connection_settings);
        connectionSettings.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12);
        connectionSettings.setContentDescription("Настройки подключения к серверу");
        connectionSettings.setMinHeight(dp(40));
        connectionBar.addView(connectionSettings, new LayoutParams(dp(108), LayoutParams.WRAP_CONTENT));
        connectionBar.setVisibility(GONE);
        addView(connectionBar, new LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.WRAP_CONTENT));

        FrameLayout mapArea = new FrameLayout(context);
        map = new OrderMapView(context);
        map.setId(R.id.active_trip_map);
        map.setMinimumHeight(0);
        mapArea.addView(map, new FrameLayout.LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.MATCH_PARENT));
        nextOrder = action("Следующий заказ", GREEN, INK, v -> listener.onNextOrder());
        nextOrder.setId(R.id.smart_queued_order);
        nextOrder.setVisibility(GONE);
        FrameLayout.LayoutParams nextParams = new FrameLayout.LayoutParams(LayoutParams.MATCH_PARENT, dp(42), Gravity.TOP);
        nextParams.setMargins(dp(14), dp(10), dp(14), 0);
        mapArea.addView(nextOrder, nextParams);
        skip = action("Скип", Color.rgb(31, 73, 89), Color.rgb(178, 225, 247), v -> listener.onSkip());
        skip.setId(R.id.trip_skip);
        skip.setContentDescription("Перевести время до смарт-уведомления или завершения заказа");
        FrameLayout.LayoutParams skipParams = new FrameLayout.LayoutParams(dp(120), dp(40), Gravity.TOP | Gravity.END);
        skipParams.topMargin = dp(12); skipParams.rightMargin = dp(12);
        mapArea.addView(skip, skipParams);

        LinearLayout navigator = row();
        navigator.setGravity(Gravity.CENTER);
        navigator.setPadding(dp(12), 0, dp(14), 0);
        navigator.setBackground(background(TEXT, 24));
        navigator.setContentDescription("Навигатор. Показать всю схему районов");
        navigator.addView(new Symbol(context, "navigation", INK), new LayoutParams(dp(22), dp(22)));
        TextView navLabel = label("Навигатор", 14, INK, true);
        LayoutParams navText = new LayoutParams(LayoutParams.WRAP_CONTENT, LayoutParams.WRAP_CONTENT);
        navText.leftMargin = dp(6); navigator.addView(navLabel, navText);
        navigator.setOnClickListener(v -> {
            map.fitCity();
            demo("Показана схема районов по CSV. GPS-навигация не подключена.");
        });
        FrameLayout.LayoutParams navParams = new FrameLayout.LayoutParams(LayoutParams.WRAP_CONTENT, dp(42), Gravity.BOTTOM | Gravity.START);
        navParams.leftMargin = dp(14); navParams.bottomMargin = dp(28);
        mapArea.addView(navigator, navParams);
        View shield = iconButton("shield", SURFACE, TEXT, "Безопасность", "Раздел безопасности — демонстрационная кнопка.");
        FrameLayout.LayoutParams shieldParams = new FrameLayout.LayoutParams(dp(42), dp(42), Gravity.BOTTOM | Gravity.END);
        shieldParams.rightMargin = dp(14); shieldParams.bottomMargin = dp(28);
        mapArea.addView(shield, shieldParams);

        mapStatus = column();
        mapStatus.setPadding(dp(14), dp(10), dp(14), dp(10));
        mapStatus.setGravity(Gravity.CENTER);
        mapStatus.setBackground(background(BG, 12));
        mapMessage = label("", 13, TEXT, false); mapMessage.setGravity(Gravity.CENTER);
        mapStatus.addView(mapMessage, new LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.WRAP_CONTENT));
        TextView mapRetry = action("Повторить загрузку карты", SURFACE, TEXT, v -> listener.onMapRetry());
        LayoutParams mapRetryParams = new LayoutParams(LayoutParams.MATCH_PARENT, dp(40));
        mapRetryParams.topMargin = dp(8); mapStatus.addView(mapRetry, mapRetryParams);
        FrameLayout.LayoutParams statusParams = new FrameLayout.LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.WRAP_CONTENT, Gravity.CENTER);
        statusParams.leftMargin = statusParams.rightMargin = dp(30);
        mapArea.addView(mapStatus, statusParams);
        mapStatus.setVisibility(GONE);
        addView(mapArea, new LayoutParams(LayoutParams.MATCH_PARENT, 0, 1));

        LinearLayout footer = column(); footer.setBackgroundColor(BG);
        View handle = new View(context); handle.setBackground(background(Color.rgb(126, 137, 149), 2));
        LayoutParams handleParams = new LayoutParams(dp(48), dp(3));
        handleParams.gravity = Gravity.CENTER_HORIZONTAL; handleParams.topMargin = dp(7); handleParams.bottomMargin = dp(7);
        footer.addView(handle, handleParams);
        summary = new LimitedScrollView(context); summary.setId(R.id.active_trip_summary);
        summary.setFillViewport(false); summary.setOverScrollMode(OVER_SCROLL_IF_CONTENT_SCROLLS);
        LinearLayout details = column(); details.setPadding(dp(10), dp(2), dp(14), dp(4));
        LinearLayout information = row(); information.setGravity(Gravity.TOP);
        LinearLayout person = column(); person.setGravity(Gravity.CENTER_HORIZONTAL);
        person.addView(new PassengerAvatar(context), new LayoutParams(dp(50), dp(50)));
        passenger = label("", 11, TEXT, false); passenger.setId(R.id.active_trip_passenger);
        passenger.setGravity(Gravity.CENTER); passenger.setPadding(0, dp(5), 0, dp(3));
        person.addView(passenger, new LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.WRAP_CONTENT));
        TextView stars = label("★★★★★", 12, Color.rgb(255, 215, 83), false);
        stars.setGravity(Gravity.CENTER); stars.setContentDescription("Демонстрационный рейтинг: 5 из 5");
        person.addView(stars, new LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.WRAP_CONTENT));
        ageView = label("", 11, MUTED, false); ageView.setGravity(Gravity.CENTER); ageView.setPadding(0, dp(3), 0, 0);
        person.addView(ageView, new LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.WRAP_CONTENT));
        information.addView(person, new LayoutParams(dp(70), LayoutParams.WRAP_CONTENT));
        LinearLayout route = column(); route.setPadding(dp(7), 0, dp(6), 0);
        from = routeLine(route, "А", CYAN, true);
        to = routeLine(route, "Б", GREEN, false);
        price = label("", 26, FARE, true); price.setId(R.id.active_trip_price);
        price.setPadding(0, dp(6), 0, 0); price.setMaxLines(1);
        price.setAutoSizeTextTypeUniformWithConfiguration(14, 26, 1, TypedValue.COMPLEX_UNIT_SP);
        route.addView(price, new LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.WRAP_CONTENT));
        information.addView(route, new LayoutParams(0, LayoutParams.WRAP_CONTENT, 1));
        LinearLayout contacts = column();
        contacts.addView(iconButton("phone", SURFACE, TEXT, "Позвонить пассажиру", "В CSV нет номера телефона пассажира. Звонок недоступен."), new LayoutParams(dp(40), dp(40)));
        LayoutParams chatParams = new LayoutParams(dp(40), dp(40)); chatParams.topMargin = dp(8);
        contacts.addView(iconButton("chat", GREEN, INK, "Написать пассажиру", "Чат с пассажиром не подключён в демонстрации."), chatParams);
        information.addView(contacts, new LayoutParams(dp(40), LayoutParams.WRAP_CONTENT));
        details.addView(information, new LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.WRAP_CONTENT));
        description = label("", 14, TEXT, false); description.setPadding(dp(4), dp(8), dp(2), dp(2));
        description.setLineSpacing(dp(2), 1);
        details.addView(description, new LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.WRAP_CONTENT));
        summary.addView(details, new ScrollView.LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.WRAP_CONTENT));
        footer.addView(summary, new LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.WRAP_CONTENT));
        complete = action("Завершить поездку", GREEN, INK, v -> listener.onComplete());
        complete.setId(R.id.active_trip_complete); complete.setTextSize(17); complete.setTypeface(Typeface.DEFAULT, Typeface.BOLD);
        LayoutParams completeParams = new LayoutParams(LayoutParams.MATCH_PARENT, dp(48));
        completeParams.setMargins(dp(14), dp(8), dp(14), dp(12)); footer.addView(complete, completeParams);
        addView(footer, new LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.WRAP_CONTENT));
    }

    /** Refreshes labels in place so map position and summary scrolling survive polling. */
    public void update(JSONObject order, JSONObject session, boolean hasNext, boolean canAct,
                       boolean busy, String error, String age) {
        this.order = order == null ? new JSONObject() : order;
        this.session = session == null ? new JSONObject() : session;
        setText(heading, clean(this.order, "order_id").isEmpty() ? "Подключение"
                : "recorded_shift".equals(clean(this.session, "mode")) ? "Демо-поездка" : "В поездке");
        boolean hasPassenger = !clean(this.order, "passenger_id").isEmpty();
        String identity = hasPassenger ? clean(this.order, "passenger_id") : clean(this.order, "source_order_id");
        if (identity.isEmpty()) identity = clean(this.order, "order_id");
        if (identity.isEmpty()) identity = "—";
        setText(passenger, "№ " + identity);
        passenger.setContentDescription((hasPassenger ? "Номер пассажира " : "Номер заказа из CSV ") + identity);
        String safeAge = age == null || age.trim().isEmpty() ? "—" : age;
        setText(ageView, safeAge); ageView.setContentDescription("Возраст заказа по времени симуляции: " + safeAge);
        setText(from, address(this.order, "from")); setText(to, address(this.order, "to"));
        from.setContentDescription("Точка А: " + from.getText()); to.setContentDescription("Точка Б: " + to.getText());
        String fare = money(this.order.optDouble("offered_price", Double.NaN));
        if (!TextUtils.equals(price.getText(), fare)) {
            SpannableString styled = new SpannableString(fare);
            int ruble = fare.indexOf('₽');
            if (ruble >= 0) styled.setSpan(new ForegroundColorSpan(Color.WHITE), ruble, ruble + 1, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE);
            price.setText(styled);
        }
        price.setContentDescription("Принятая цена " + fare);
        String note = clean(this.order, "description");
        if (note.isEmpty()) note = clean(this.order, "comment");
        setText(description, note); description.setVisibility(note.isEmpty() ? GONE : VISIBLE);
        nextOrder.setVisibility(hasNext ? VISIBLE : GONE);
        nextOrder.setEnabled(hasNext);
        FrameLayout.LayoutParams skipParams = (FrameLayout.LayoutParams) skip.getLayoutParams();
        int nextTop = dp(hasNext ? 60 : 12);
        if (skipParams.topMargin != nextTop) { skipParams.topMargin = nextTop; skip.setLayoutParams(skipParams); }
        skip.setEnabled(canAct && !busy); complete.setEnabled(canAct && !busy);
        skip.setVisibility(!"recorded_shift".equals(clean(this.session, "mode"))
                && "csv_timeline".equals(clean(this.order, "source_kind")) ? VISIBLE : GONE);
        skip.setAlpha(skip.isEnabled() ? 1 : .55f); complete.setAlpha(complete.isEnabled() ? 1 : .55f);
        setText(complete, busy ? "Обновляем поездку…" : "Завершить поездку");
        String problem = error == null ? "" : error.trim();
        setText(connection, problem.isEmpty() ? "" : problem + " Нажмите, чтобы повторить.");
        connectionBar.setVisibility(problem.isEmpty() ? GONE : VISIBLE);
        refreshMap();
    }

    public void updateMap(JSONObject layout, String error) {
        this.layout = layout;
        refreshMap();
        String problem = error == null ? "" : error.trim();
        setText(mapMessage, problem);
        mapStatus.setVisibility(problem.isEmpty() ? GONE : VISIBLE);
    }

    public OrderMapView getMapView() { return map; }

    private void refreshMap() {
        map.setData(layout, clean(session, "zone"), clean(order, "from_zone"), clean(order, "to_zone"));
    }

    @Override protected void onMeasure(int widthMeasureSpec, int heightMeasureSpec) {
        int height = MeasureSpec.getSize(heightMeasureSpec);
        if (summary != null && MeasureSpec.getMode(heightMeasureSpec) != MeasureSpec.UNSPECIFIED) {
            // Footer controls never scroll away. Long addresses/comments use their own scroll area.
            summary.limit = Math.max(dp(72), Math.min(dp(236), (int) (Math.max(0, height - dp(140)) * .42f)));
        }
        super.onMeasure(widthMeasureSpec, heightMeasureSpec);
    }

    private TextView routeLine(LinearLayout parent, String letter, int color, boolean bold) {
        LinearLayout line = row(); line.setGravity(Gravity.TOP); line.setPadding(0, dp(3), 0, dp(6));
        TextView point = label(letter, 12, INK, true); point.setGravity(Gravity.CENTER); point.setBackground(background(color, 11));
        line.addView(point, new LayoutParams(dp(20), dp(20)));
        TextView address = label("", 15, TEXT, bold); address.setPadding(dp(7), 0, 0, 0); address.setLineSpacing(dp(2), 1);
        line.addView(address, new LayoutParams(0, LayoutParams.WRAP_CONTENT, 1));
        parent.addView(line, new LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.WRAP_CONTENT));
        return address;
    }

    private View iconButton(String symbol, int color, int foreground, String title, String message) {
        FrameLayout button = new FrameLayout(getContext()); button.setBackground(background(color, 24));
        button.setContentDescription(title);
        button.addView(new Symbol(getContext(), symbol, foreground), new FrameLayout.LayoutParams(dp(24), dp(24), Gravity.CENTER));
        button.setOnClickListener(v -> demo(message)); return button;
    }

    private TextView action(String text, int color, int foreground, OnClickListener listener) {
        TextView view = label(text, 14, foreground, false); view.setGravity(Gravity.CENTER);
        view.setPadding(dp(8), dp(3), dp(8), dp(3)); view.setBackground(background(color, 13));
        view.setOnClickListener(listener); view.setFocusable(true);
        return view;
    }

    private TextView label(String value, int sp, int color, boolean bold) {
        TextView label = new TextView(getContext()); label.setText(value); label.setTextColor(color);
        label.setTextSize(TypedValue.COMPLEX_UNIT_SP, sp); label.setIncludeFontPadding(false);
        label.setTypeface(Typeface.DEFAULT, bold ? Typeface.BOLD : Typeface.NORMAL); return label;
    }
    private LinearLayout row() { LinearLayout row = new LinearLayout(getContext()); row.setOrientation(HORIZONTAL); row.setGravity(Gravity.CENTER_VERTICAL); return row; }
    private LinearLayout column() { LinearLayout column = new LinearLayout(getContext()); column.setOrientation(VERTICAL); return column; }
    private GradientDrawable background(int color, int radius) { GradientDrawable shape = new GradientDrawable(); shape.setColor(color); shape.setCornerRadius(dp(radius)); return shape; }
    private int dp(float value) { return Math.round(value * getResources().getDisplayMetrics().density); }
    private void demo(String message) { Toast.makeText(getContext(), message, Toast.LENGTH_SHORT).show(); }
    private static void setText(TextView view, String text) { if (!TextUtils.equals(view.getText(), text)) view.setText(text); }
    private static String clean(JSONObject object, String key) { if (object == null || object.isNull(key)) return ""; String value = object.optString(key, "").trim(); return "null".equals(value) ? "" : value; }
    private static String address(JSONObject object, String side) {
        String label = clean(object, side + "_label");
        if (!label.isEmpty()) return label;
        String zone = clean(object, side + "_zone");
        return zone.isEmpty() ? "Район не указан" : "Район " + zone + " (Якутск)";
    }
    private static String money(double value) {
        if (!Double.isFinite(value)) return "— ₽";
        NumberFormat number = NumberFormat.getNumberInstance(new Locale("ru", "RU"));
        number.setMaximumFractionDigits(2); return number.format(value) + " ₽";
    }

    private final class LimitedScrollView extends ScrollView {
        int limit = dp(236);
        LimitedScrollView(Context context) { super(context); }
        @Override protected void onMeasure(int widthSpec, int heightSpec) {
            int mode = MeasureSpec.getMode(heightSpec);
            int max = mode == MeasureSpec.UNSPECIFIED ? limit : Math.min(limit, MeasureSpec.getSize(heightSpec));
            super.onMeasure(widthSpec, MeasureSpec.makeMeasureSpec(max, MeasureSpec.AT_MOST));
        }
    }

    private static final class PassengerAvatar extends View {
        private final Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG);
        PassengerAvatar(Context context) { super(context); setImportantForAccessibility(IMPORTANT_FOR_ACCESSIBILITY_NO); }
        @Override protected void onDraw(Canvas canvas) {
            float cx = getWidth() / 2f, cy = getHeight() / 2f, radius = Math.min(cx, cy);
            paint.setColor(Color.rgb(133, 151, 166)); canvas.drawCircle(cx, cy, radius, paint);
            canvas.save(); Path clip = new Path(); clip.addCircle(cx, cy, radius, Path.Direction.CW); canvas.clipPath(clip);
            paint.setColor(Color.rgb(211, 222, 230));
            canvas.drawCircle(cx, cy - radius * .25f, radius * .30f, paint);
            canvas.drawOval(cx - radius * .66f, cy + radius * .12f, cx + radius * .66f, cy + radius * 1.24f, paint);
            canvas.restore();
        }
    }

    private static final class Symbol extends View {
        private final Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG);
        private final String kind;
        Symbol(Context context, String kind, int color) { super(context); this.kind = kind; paint.setColor(color); paint.setStyle(Paint.Style.STROKE); paint.setStrokeWidth(1.7f); paint.setStrokeCap(Paint.Cap.ROUND); paint.setStrokeJoin(Paint.Join.ROUND); setImportantForAccessibility(IMPORTANT_FOR_ACCESSIBILITY_NO); }
        @Override protected void onDraw(Canvas canvas) {
            canvas.save(); canvas.scale(getWidth() / 24f, getHeight() / 24f);
            if ("phone".equals(kind)) {
                path(canvas, 6, 2, 2, 5, 3, 10, 7, 16, 13, 21, 18, 22, 22, 18, 16, 13, 13, 16, 9, 12, 7, 8, 10, 6, 6, 2);
            } else if ("chat".equals(kind)) {
                path(canvas, 3, 3, 21, 3, 21, 17, 11, 17, 6, 22, 6, 17, 3, 17, 3, 3);
                canvas.drawLine(7, 7, 17, 7, paint); canvas.drawLine(7, 11, 15, 11, paint);
            } else if ("shield".equals(kind)) {
                path(canvas, 12, 2, 21, 5, 19, 16, 12, 22, 5, 16, 3, 5, 12, 2);
                path(canvas, 7, 11, 11, 15, 17, 8);
            } else {
                path(canvas, 2, 10, 22, 2, 14, 22, 11, 13, 2, 10);
                canvas.drawLine(11, 13, 22, 2, paint);
            }
            canvas.restore();
        }
        private void path(Canvas canvas, float... coordinates) {
            Path path = new Path(); path.moveTo(coordinates[0], coordinates[1]);
            for (int i = 2; i < coordinates.length; i += 2) path.lineTo(coordinates[i], coordinates[i + 1]);
            canvas.drawPath(path, paint);
        }
    }
}
