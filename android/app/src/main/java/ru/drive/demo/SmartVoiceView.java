package ru.drive.demo;

import android.content.Context;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.LinearGradient;
import android.graphics.Paint;
import android.graphics.Path;
import android.graphics.Shader;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.text.TextUtils;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.View;
import android.widget.LinearLayout;
import android.widget.TextView;

/** Compact voice status for the smart offer sheet. Recognition owns its state. */
public final class SmartVoiceView extends LinearLayout {
    private static final int CYAN = Color.rgb(64, 190, 246);
    private static final int MUTED = Color.rgb(174, 182, 193);
    private final TextView titleView;
    private final TextView statusView;
    private final OrbView orb;
    private final WaveView wave;

    public SmartVoiceView(Context context) {
        super(context);
        setOrientation(HORIZONTAL);
        setGravity(Gravity.CENTER_VERTICAL);
        setPadding(dp(10), dp(7), dp(10), dp(7));
        setMinimumHeight(dp(52));
        GradientDrawable background = new GradientDrawable();
        background.setColor(Color.rgb(38, 52, 45));
        background.setCornerRadius(dp(14));
        background.setStroke(Math.max(1, dp(1)), CYAN);
        setBackground(background);
        setImportantForAccessibility(IMPORTANT_FOR_ACCESSIBILITY_YES);
        setAccessibilityLiveRegion(ACCESSIBILITY_LIVE_REGION_POLITE);

        orb = new OrbView(context);
        LayoutParams orbParams = new LayoutParams(dp(34), dp(34));
        orbParams.rightMargin = dp(10);
        addView(orb, orbParams);

        LinearLayout text = new LinearLayout(context);
        text.setOrientation(VERTICAL);
        text.setGravity(Gravity.CENTER_VERTICAL);
        titleView = label(context, 14, Color.rgb(246, 248, 250));
        titleView.setTypeface(Typeface.DEFAULT, Typeface.BOLD);
        titleView.setMaxLines(1);
        titleView.setEllipsize(TextUtils.TruncateAt.END);
        statusView = label(context, 11, MUTED);
        statusView.setMaxLines(2);
        statusView.setEllipsize(TextUtils.TruncateAt.END);
        text.addView(titleView, new LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.WRAP_CONTENT));
        text.addView(statusView, new LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.WRAP_CONTENT));
        addView(text, new LayoutParams(0, LayoutParams.WRAP_CONTENT, 1));

        wave = new WaveView(context);
        LayoutParams waveParams = new LayoutParams(dp(26), dp(32));
        waveParams.leftMargin = dp(8);
        addView(wave, waveParams);
        setState("Голосовой помощник", "Ожидание", false);
    }

    /** Call on the UI thread, with listening=true only while recognition is active. */
    public void setState(String title, String subtitle, boolean listening) {
        String safeTitle = title == null ? "" : title;
        String safeSubtitle = subtitle == null ? "" : subtitle;
        titleView.setText(safeTitle);
        statusView.setText(safeSubtitle);
        statusView.setVisibility(safeSubtitle.isEmpty() ? GONE : VISIBLE);
        orb.setAlpha(listening ? 1f : .65f);
        wave.setListening(listening);
        String description = safeSubtitle.isEmpty() ? safeTitle : safeTitle + ". " + safeSubtitle;
        if (!TextUtils.equals(getContentDescription(), description)) setContentDescription(description);
    }

    /** Exposed for resource IDs and UI inspection; update text through setState. */
    public TextView getStatusView() {
        return statusView;
    }

    private TextView label(Context context, int sizeSp, int color) {
        TextView view = new TextView(context);
        view.setTextSize(TypedValue.COMPLEX_UNIT_SP, sizeSp);
        view.setTextColor(color);
        view.setIncludeFontPadding(false);
        view.setImportantForAccessibility(IMPORTANT_FOR_ACCESSIBILITY_NO);
        return view;
    }

    private int dp(float value) {
        return Math.round(value * getResources().getDisplayMetrics().density);
    }

    private static final class OrbView extends View {
        private final Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG);
        private final Path clip = new Path();
        private final Path upperRibbon = new Path();
        private final Path lowerRibbon = new Path();
        private final Shader base = new LinearGradient(8, 8, 88, 98,
                new int[]{Color.rgb(79, 220, 237), Color.rgb(1, 180, 202), Color.rgb(0, 115, 151)},
                null, Shader.TileMode.CLAMP);
        private final Shader ribbon = new LinearGradient(10, 5, 85, 95,
                new int[]{Color.rgb(91, 225, 233), Color.rgb(0, 155, 187), Color.rgb(46, 206, 221)},
                null, Shader.TileMode.CLAMP);

        OrbView(Context context) {
            super(context);
            setImportantForAccessibility(IMPORTANT_FOR_ACCESSIBILITY_NO);
            clip.addCircle(50, 50, 49, Path.Direction.CW);
            upperRibbon.moveTo(6, 62);
            upperRibbon.cubicTo(32, 59, 15, 2, 54, -3);
            upperRibbon.cubicTo(86, -6, 97, 19, 70, 38);
            upperRibbon.cubicTo(49, 53, 33, 65, 36, 88);
            upperRibbon.cubicTo(24, 81, 13, 74, 6, 62);
            upperRibbon.close();
            lowerRibbon.moveTo(59, 105);
            lowerRibbon.cubicTo(41, 90, 43, 76, 62, 57);
            lowerRibbon.cubicTo(80, 40, 92, 40, 97, 19);
            lowerRibbon.lineTo(112, 52);
            lowerRibbon.cubicTo(96, 59, 76, 75, 79, 103);
            lowerRibbon.close();
        }

        @Override protected void onDraw(Canvas canvas) {
            super.onDraw(canvas);
            float scale = Math.min(getWidth(), getHeight()) / 100f;
            canvas.save();
            canvas.translate((getWidth() - 100 * scale) / 2f, (getHeight() - 100 * scale) / 2f);
            canvas.scale(scale, scale);
            canvas.save();
            canvas.clipPath(clip);
            paint.setStyle(Paint.Style.FILL);
            paint.setShader(base);
            canvas.drawCircle(50, 50, 49, paint);
            paint.setShader(ribbon);
            canvas.drawPath(upperRibbon, paint);
            canvas.drawPath(lowerRibbon, paint);
            paint.setShader(null);
            paint.setColor(Color.WHITE);
            canvas.drawRoundRect(36, 40, 44, 58, 4, 4, paint);
            canvas.drawRoundRect(57, 40, 65, 58, 4, 4, paint);
            canvas.restore();
            paint.setStyle(Paint.Style.STROKE);
            paint.setStrokeWidth(1.5f);
            paint.setColor(Color.rgb(65, 206, 231));
            canvas.drawCircle(50, 50, 49, paint);
            paint.setStyle(Paint.Style.FILL);
            canvas.restore();
        }
    }

    private static final class WaveView extends View {
        private final Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG);
        private boolean listening;

        WaveView(Context context) {
            super(context);
            setImportantForAccessibility(IMPORTANT_FOR_ACCESSIBILITY_NO);
        }

        void setListening(boolean value) {
            if (listening != value) {
                listening = value;
                invalidate();
            }
        }

        @Override protected void onDraw(Canvas canvas) {
            super.onDraw(canvas);
            float unit = Math.min(getWidth() / 26f, getHeight() / 32f);
            float centerX = getWidth() / 2f, centerY = getHeight() / 2f;
            paint.setColor(listening ? CYAN : MUTED);
            if (!listening) {
                for (int i = -1; i <= 1; i++) canvas.drawCircle(centerX + i * unit * 7, centerY, unit * 1.6f, paint);
                return;
            }
            float[] heights = {8, 16, 23, 16, 8};
            for (int i = 0; i < heights.length; i++) {
                float x = centerX + (i - 2) * unit * 5;
                float halfHeight = heights[i] * unit / 2;
                canvas.drawRoundRect(x - unit * 1.5f, centerY - halfHeight,
                        x + unit * 1.5f, centerY + halfHeight, unit * 1.5f, unit * 1.5f, paint);
            }
        }
    }
}
