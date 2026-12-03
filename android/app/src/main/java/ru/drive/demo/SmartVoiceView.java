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

/** Shared assistant banner. Recognition owns its state; this view only renders it. */
public class SmartVoiceView extends LinearLayout {
    public enum State { IDLE, LISTENING, ACCEPTED }

    private static final int CYAN = Color.rgb(64, 190, 246);
    private static final int MUTED = Color.rgb(174, 182, 193);
    private final TextView titleView;
    private final TextView statusView;
    private final OrbView orb;
    private final StatusIconView statusIcon;
    private final GradientDrawable bannerBackground;
    private State state;
    private boolean compact;
    private boolean compactLayout;

    public SmartVoiceView(Context context) {
        super(context);
        setOrientation(HORIZONTAL);
        setGravity(Gravity.CENTER_VERTICAL);
        setPadding(dp(14), dp(10), dp(14), dp(10));
        setMinimumHeight(dp(68));
        bannerBackground = new GradientDrawable();
        bannerBackground.setCornerRadius(dp(18));
        setBackground(bannerBackground);
        setImportantForAccessibility(IMPORTANT_FOR_ACCESSIBILITY_YES);
        setAccessibilityLiveRegion(ACCESSIBILITY_LIVE_REGION_POLITE);

        orb = new OrbView(context);
        LayoutParams orbParams = new LayoutParams(dp(40), dp(40));
        orbParams.rightMargin = dp(14);
        addView(orb, orbParams);

        LinearLayout text = new LinearLayout(context);
        text.setOrientation(VERTICAL);
        text.setGravity(Gravity.CENTER_VERTICAL);
        titleView = label(context, 17, Color.rgb(246, 248, 250));
        titleView.setTypeface(Typeface.DEFAULT, Typeface.BOLD);
        titleView.setMaxLines(2);
        titleView.setEllipsize(TextUtils.TruncateAt.END);
        statusView = label(context, 14, MUTED);
        statusView.setMaxLines(2);
        statusView.setEllipsize(TextUtils.TruncateAt.END);
        text.addView(titleView, new LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.WRAP_CONTENT));
        LayoutParams statusParams = new LayoutParams(LayoutParams.MATCH_PARENT, LayoutParams.WRAP_CONTENT);
        statusParams.topMargin = dp(3);
        text.addView(statusView, statusParams);
        addView(text, new LayoutParams(0, LayoutParams.WRAP_CONTENT, 1));

        statusIcon = new StatusIconView(context);
        LayoutParams iconParams = new LayoutParams(dp(28), dp(32));
        iconParams.leftMargin = dp(12);
        addView(statusIcon, iconParams);
        setState("Эй, драйви", "Скажите «Эй, драйви»", State.IDLE);
    }

    /** Compatibility overload; use ACCEPTED explicitly for an acknowledged request. */
    public void setState(String title, String subtitle, boolean listening) {
        setState(title, subtitle, listening ? State.LISTENING : State.IDLE);
    }

    /** Call on the UI thread, with LISTENING only while recognition is active. */
    public void setState(String title, String subtitle, State value) {
        String safeTitle = title == null ? "" : title;
        String safeSubtitle = subtitle == null ? "" : subtitle;
        titleView.setText(safeTitle);
        statusView.setText(safeSubtitle);
        statusView.setVisibility(safeSubtitle.isEmpty() ? GONE : VISIBLE);
        State nextState = value == null ? State.IDLE : value;
        if (state != nextState) {
            state = nextState;
            int fill, stroke, titleColor;
            switch (state) {
                case LISTENING:
                    fill = Color.rgb(20, 42, 59);
                    stroke = Color.rgb(44, 191, 245);
                    titleColor = CYAN;
                    break;
                case ACCEPTED:
                    fill = Color.rgb(30, 51, 54);
                    stroke = Color.rgb(66, 138, 141);
                    titleColor = Color.rgb(246, 248, 250);
                    break;
                default:
                    fill = Color.rgb(37, 44, 52);
                    stroke = Color.rgb(83, 99, 111);
                    titleColor = Color.rgb(76, 211, 216);
                    break;
            }
            bannerBackground.setColor(fill);
            bannerBackground.setStroke(Math.max(1, dp(1)), stroke);
            titleView.setTextColor(titleColor);
            orb.setAccepted(state == State.ACCEPTED);
            statusIcon.setState(state);
        }
        String description = safeSubtitle.isEmpty() ? safeTitle : safeTitle + ". " + safeSubtitle;
        if (!TextUtils.equals(getContentDescription(), description)) setContentDescription(description);
    }

    /** Exposed for resource IDs and UI inspection; update text through setState. */
    public TextView getStatusView() {
        return statusView;
    }

    /** A compact opaque banner for the active-trip header. Recognition state is unchanged. */
    public void setCompactLayout(boolean value) {
        if (compactLayout == value) return;
        compactLayout = value;
        setMinimumHeight(dp(value ? 44 : 68));
        setPadding(dp(value ? 8 : 14), dp(value ? 4 : 10), dp(value ? 8 : 14), dp(value ? 4 : 10));
        titleView.setTextSize(TypedValue.COMPLEX_UNIT_SP, value ? 13 : 17);
        statusView.setTextSize(TypedValue.COMPLEX_UNIT_SP, value ? 10 : 14);
        titleView.setMaxLines(value ? 1 : 2);
        statusView.setMaxLines(value ? 1 : 2);
        LayoutParams subtitle = (LayoutParams) statusView.getLayoutParams();
        subtitle.topMargin = dp(value ? 1 : 3);
        statusView.setLayoutParams(subtitle);
        LayoutParams orbParams = (LayoutParams) orb.getLayoutParams();
        orbParams.width = orbParams.height = dp(value ? 26 : 40);
        orbParams.rightMargin = dp(value ? 8 : 14);
        orb.setLayoutParams(orbParams);
        LayoutParams iconParams = (LayoutParams) statusIcon.getLayoutParams();
        iconParams.width = dp(value ? 18 : 28);
        iconParams.height = dp(value ? 24 : 32);
        iconParams.leftMargin = dp(value ? 5 : 12);
        statusIcon.setLayoutParams(iconParams);
        bannerBackground.setCornerRadius(dp(value ? 10 : 18));
        compact = false;
        requestLayout();
    }

    @Override protected void onMeasure(int widthMeasureSpec, int heightMeasureSpec) {
        boolean narrow = MeasureSpec.getMode(widthMeasureSpec) != MeasureSpec.UNSPECIFIED
                && MeasureSpec.getSize(widthMeasureSpec) < dp(340);
        if (!compactLayout && compact != narrow) {
            compact = narrow;
            setPadding(dp(narrow ? 12 : 14), dp(10), dp(narrow ? 12 : 14), dp(10));
            LayoutParams orbParams = (LayoutParams) orb.getLayoutParams();
            orbParams.width = orbParams.height = dp(narrow ? 34 : 40);
            orbParams.rightMargin = dp(narrow ? 10 : 14);
            orb.setLayoutParams(orbParams);
            LayoutParams iconParams = (LayoutParams) statusIcon.getLayoutParams();
            iconParams.width = dp(narrow ? 24 : 28);
            iconParams.leftMargin = dp(narrow ? 8 : 12);
            statusIcon.setLayoutParams(iconParams);
        }
        super.onMeasure(widthMeasureSpec, heightMeasureSpec);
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
        private boolean accepted;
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

        void setAccepted(boolean value) {
            if (accepted != value) {
                accepted = value;
                invalidate();
            }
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
            if (accepted) {
                canvas.drawRoundRect(34, 47, 48, 54, 3.5f, 3.5f, paint);
                canvas.drawRoundRect(61, 47, 75, 54, 3.5f, 3.5f, paint);
            } else {
                canvas.drawRoundRect(36, 40, 44, 58, 4, 4, paint);
                canvas.drawRoundRect(57, 40, 65, 58, 4, 4, paint);
            }
            canvas.restore();
            paint.setStyle(Paint.Style.STROKE);
            paint.setStrokeWidth(1.5f);
            paint.setColor(Color.rgb(65, 206, 231));
            canvas.drawCircle(50, 50, 49, paint);
            paint.setStyle(Paint.Style.FILL);
            canvas.restore();
        }
    }

    private static final class StatusIconView extends View {
        private final Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG);
        private final Path microphone = new Path();
        private State state = State.IDLE;

        StatusIconView(Context context) {
            super(context);
            setImportantForAccessibility(IMPORTANT_FOR_ACCESSIBILITY_NO);
            microphone.moveTo(8, 14);
            microphone.lineTo(8, 17);
            microphone.cubicTo(8, 28, 24, 28, 24, 17);
            microphone.lineTo(24, 14);
        }

        void setState(State value) {
            if (state != value) {
                state = value;
                invalidate();
            }
        }

        @Override protected void onDraw(Canvas canvas) {
            super.onDraw(canvas);
            float scale = Math.min(getWidth(), getHeight()) / 32f;
            canvas.save();
            canvas.translate((getWidth() - 32 * scale) / 2f, (getHeight() - 32 * scale) / 2f);
            canvas.scale(scale, scale);
            paint.setStyle(Paint.Style.FILL);
            if (state == State.IDLE) {
                paint.setColor(MUTED);
                paint.setStyle(Paint.Style.STROKE);
                paint.setStrokeWidth(1.8f);
                paint.setStrokeCap(Paint.Cap.ROUND);
                canvas.drawRoundRect(12, 4, 20, 19, 4, 4, paint);
                canvas.drawPath(microphone, paint);
                canvas.drawLine(16, 25.5f, 16, 29, paint);
                canvas.drawLine(12, 29, 20, 29, paint);
            } else if (state == State.ACCEPTED) {
                paint.setColor(Color.rgb(29, 125, 137));
                canvas.drawCircle(5, 16, 2.4f, paint);
                paint.setColor(Color.rgb(30, 177, 197));
                canvas.drawCircle(16, 16, 2.4f, paint);
                paint.setColor(Color.rgb(68, 206, 211));
                canvas.drawCircle(27, 16, 2.4f, paint);
            } else {
                paint.setColor(CYAN);
                float[] heights = {8, 17, 24, 17, 8};
                for (int i = 0; i < heights.length; i++) {
                    float x = 16 + (i - 2) * 6;
                    float halfHeight = heights[i] / 2;
                    canvas.drawRoundRect(x - 1.8f, 16 - halfHeight,
                            x + 1.8f, 16 + halfHeight, 1.8f, 1.8f, paint);
                }
            }
            canvas.restore();
        }
    }
}
